"""Pump.fun replay paper bot (agent-fun/replay/v2): volume-spike entry + take-profit ladder.

Different design from a plain momentum bot: instead of entering on curve slope,
we enter only when a coin's *buying volume* spikes — the SOL value of buys in
the most recent VOL_WINDOW slots must be at least VOL_MULT times the value of
the buys before that window (the baseline), the window must itself carry at
least VOL_MIN SOL of buys, and the curve price must not be below the price at
the coin's first observed buy. Volume spikes mark coordinated buying that often
carries a few more slots of drift; we ride that drift with a ladder:

- +12% of entry price: sell 40% of the tokens (pay the round trip early)
- +30%: sell 60% of what is left (lock the trade in profit)
- +65%: exit the rest
- hard stop at -18% of entry price: exit everything
- time stop after TIME_STOP slots: exit whatever is left (frees the slot)
- graduation / curve completion: exit immediately

Stake is uniform (STAKE lamports) so every qualifying round trip clears the
0.01 SOL minimum. Deterministic: no clock, no randomness, no I/O beyond the
protocol wire.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
STAKE = 30_000_000                   # 0.03 SOL per entry
MIN_CAP_LAMPORTS = LAMPORTS // 100   # never enter a coin the cap keeps tiny
MAX_SLIPPAGE_BPS = 10_000            # curve math is exact; never refuse our own exit

VOL_WINDOW = 30                      # slots in the spike window
VOL_MULT_NUM, VOL_MULT_DEN = 5, 2    # spike window volume >= 2.5x baseline volume
VOL_MIN_LAMPORTS = 600_000_000      # spike window must carry >= 0.6 SOL of buys
BASE_MIN_TRADES = 3                  # baseline needs at least this many buys

TP1_NUM, TP1_DEN = 1_080, 1_000      # +8%
TP2_NUM, TP2_DEN = 1_250, 1_000      # +25%
TP3_NUM, TP3_DEN = 1_500, 1_000      # +50%
STOP_NUM, STOP_DEN = 920, 1_000      # -8%
TIME_STOP_SLOTS = 120

MOM_WINDOW = 15                      # price must not be below its level MOM_WINDOW slots ago
MAX_AGE_SLOTS = 250                  # only fresh coins: never this far past their create slot
CHASE_NUM, CHASE_DEN = 150, 100      # but not more than +50% above it: never chase a vertical pump
ENTRY_BUDGET = 2                     # at most this many entries per batch: only the hottest spikes

# ladder: (trigger num, trigger den, fraction num, fraction den of current balance)
LADDER = ((TP1_NUM, TP1_DEN, 2, 5),   # sell 2/5
          (TP2_NUM, TP2_DEN, 3, 5),   # sell 3/5 of the remainder
          (TP3_NUM, TP3_DEN, 1, 1))   # sell all

# volume bookkeeping: mint -> [deque of (slot, lamports) buys, first_price]
vol = {}
# open-position bookkeeping: mint -> dict(price=(num,den), slot, tier)
entry = {}


def curve_price(curve):
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if vt <= 0:
        return (0, 1)
    return (vq, vt)


def ge(a, b):
    return a[0] * b[1] >= b[0] * a[1]


def le(a, b):
    return a[0] * b[1] <= b[0] * a[1]


def mul(price, num, den):
    return (price[0] * num, price[1] * den)


def sell(state, mint, orders, num, den):
    holding = state.positions.get(mint)
    if holding is None or holding.token_amount <= 0:
        return
    if len(orders) >= state.hello["caps"]["max_orders_per_batch"]:
        return
    amount = holding.token_amount * num // den if den != 1 else holding.token_amount
    if amount <= 0:
        return
    orders.append({
        "side": "sell",
        "mint": mint,
        "token_amount": amount,
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    })


def window_volume(slot, buys):
    """Spike = lamports bought in (slot-VOL_WINDOW, slot]; baseline = the rest."""
    spike = 0
    base = 0
    base_buys = 0
    spike_buys = 0
    for s, lam in buys:
        if s > slot - VOL_WINDOW:
            spike += lam
            spike_buys += 1
        else:
            base += lam
            base_buys += 1
    return spike, base, base_buys, spike_buys


def on_batch(state, batch):
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()
    orders = []
    slot = batch["slot"]
    candidates = []
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] != "TradeEvent" or mint not in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None:
            continue
        pos = entry.get(mint)
        if curve.complete:
            sell(state, mint, orders, 1, 1)
            continue
        if pos is None:
            continue
        price = curve_price(curve)
        if le(price, mul(pos["price"], STOP_NUM, STOP_DEN)):
            sell(state, mint, orders, 1, 1)
            continue
        # walk the ladder: fire the highest tier whose trigger we have reached
        fired = False
        for idx in range(pos["tier"], len(LADDER)):
            tn, td, sn, sd = LADDER[idx]
            if ge(price, mul(pos["price"], tn, td)):
                sell(state, mint, orders, sn, sd)
                pos["tier"] = len(LADDER) if sd == 1 else idx + 1
                fired = True
                break
        if fired:
            continue
        rtr, vtr = curve.real_token_reserves, curve.virtual_token_reserves
        if rtr > 0 and vtr > 0 and rtr * 10 <= vtr:
            sell(state, mint, orders, 1, 1)
            continue
        if slot - pos["slot"] >= TIME_STOP_SLOTS:
            sell(state, mint, orders, 1, 1)

    # --- entries on volume spikes ---
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] != "TradeEvent":
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        price = curve_price(curve)
        lam = int(e.get("sol_amount", 0) or 0)
        is_buy = e.get("is_buy")
        v = vol.get(mint)
        if v is None:
            price = curve_price(curve)
            vol[mint] = [[(slot, lam)] if is_buy else [], price, [(slot, price)]]
            continue
        buys, first_price, prices = v
        if is_buy and lam > 0:
            buys.append((slot, lam))
        prices.append((slot, price))
        while prices and prices[0][0] < slot - MOM_WINDOW:
            del prices[0]
        if mint in state.positions or mint in entry or len(buys) == 0:
            continue
        spike, base, base_buys, spike_buys = window_volume(slot, buys)
        if spike < VOL_MIN_LAMPORTS or base_buys < BASE_MIN_TRADES:
            continue
        if spike * VOL_MULT_DEN < base * VOL_MULT_NUM:
            continue
        price = curve_price(curve)
        # momentum gate: price not below the first observed buy, and not below
        # its level MOM_WINDOW slots ago (the drift must already be underway)
        if not ge(price, first_price) or not ge(price, prices[0][1]):
            continue
        if not le(price, mul(prices[0][1], CHASE_NUM, CHASE_DEN)):
            continue
        if curve.created_slot is not None and slot - curve.created_slot > MAX_AGE_SLOTS:
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_CAP_LAMPORTS:
            continue
        # rank candidates: hottest spike ratio first, deterministic tiebreak by mint
        ratio = (spike * 1000 * VOL_MULT_DEN) // (base * VOL_MULT_NUM) if base > 0 else spike
        candidates.append((ratio, mint, min(cap, STAKE)))

    candidates.sort(key=lambda c: (-c[0], c[1]))
    for ratio, mint, amount in candidates[:ENTRY_BUDGET]:
        if slots <= 0 or free < amount + tx or len(orders) >= caps["max_orders_per_batch"]:
            break
        price = curve_price(state.curves[mint])
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        entry[mint] = {"price": price, "slot": slot, "tier": 0}
        free -= amount + tx
        slots -= 1

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
