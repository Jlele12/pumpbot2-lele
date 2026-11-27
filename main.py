"""Pump.fun replay paper bot (agent-fun/replay/v2): fast fresh-coin momentum with a take-profit ladder.

The edge this bot hunts: a brand-new coin whose first prints are one-sided
buying and whose curve price is already above its first trade price tends to
drift further for the next few dozen slots. We enter fast (within FRESH_SLOTS
of the coin's first observed trade, no waiting for a long volume baseline),
ride the drift, and scale out on a take-profit ladder so a round trip pays for
its fees early:

- +8% of entry price: sell 1/3 of the tokens
- +20%: sell half of what is left
- +50%: exit the rest
- hard stop at -10% of entry price: exit everything
- time stop after TSTOP slots: exit whatever is left (frees the slot)
- curve completion: exit immediately

Stake is uniform (STAKE lamports) so every round trip clears the 0.01 SOL
minimum; the position cap and per-batch order cap come from the harness
caps. Fully closed coins may be re-entered while still fresh. Deterministic:
no clock, no randomness, no I/O beyond the protocol wire.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
STAKE = 30_000_000                   # 0.03 SOL per entry
MIN_CAP_LAMPORTS = 14_000_000        # need 0.014 SOL of cap: after the 80% safety margin the
                                     # round trip still clears the 0.01 SOL guardrail
CAP_HEADROOM_NUM, CAP_HEADROOM_DEN = 80, 100  # fill-time reserves move: size to 80% of the cap
MAX_SLIPPAGE_BPS = 10_000            # curve math is exact; never refuse our own exit
DBG = os.environ.get("BOTDBG") == "1"
_counts = [0]*8

FRESH_SLOTS = 60                     # enter only this soon after the coin's first trade
MIN_BUYS = 2                         # at least this many prints before we step in
RISE_NUM, RISE_DEN = 100, 100        # price must not be below the first print
ONE_SIDE_DIV = 3                     # sells must stay under buys // 3
ENTRY_BUDGET = 30                    # hard cap on entries over the whole run: scarcity is survival

LADDER = ((1_100, 1_000, 1, 2),      # +10%: sell half
          (1_300, 1_000, 1, 1))      # +30%: exit the rest
STOP_NUM, STOP_DEN = 900, 1_000      # -10%
TSTOP_SLOTS = 60

# coin bookkeeping: mint -> [first_slot, buys, sells, first_price, buy_volume]
seen = {}
# open-position bookkeeping: mint -> dict(price=(num,den), slot, tier, closing)
entry = {}
used = [0]                           # entries so far over the whole run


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
        return False
    if len(orders) >= state.hello["caps"]["max_orders_per_batch"]:
        return False
    amount = holding.token_amount * num // den if den != 1 else holding.token_amount
    if amount <= 0:
        return False
    orders.append({
        "side": "sell",
        "mint": mint,
        "token_amount": amount,
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    })
    return True


def on_batch(state, batch):
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()
    orders = []
    slot = batch["slot"]

    # --- exits on held coins ---
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] != "TradeEvent" or mint not in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None:
            continue
        pos = entry.get(mint)
        if curve.complete:
            if sell(state, mint, orders, 1, 1):
                pos["closing"] = True
            continue
        price = curve_price(curve)
        if pos is None:
            continue
        if le(price, mul(pos["price"], STOP_NUM, STOP_DEN)):
            if sell(state, mint, orders, 1, 1):
                pos["closing"] = True
            continue
        fired = False
        for idx in range(pos["tier"], len(LADDER)):
            tn, td, sn, sd = LADDER[idx]
            if ge(price, mul(pos["price"], tn, td)):
                if sell(state, mint, orders, sn, sd):
                    pos["tier"] = idx + 1
                    if sd == 1:
                        pos["closing"] = True
                fired = True
                break
        if fired:
            continue
        if slot - pos["slot"] >= TSTOP_SLOTS:
            if sell(state, mint, orders, 1, 1):
                pos["closing"] = True

    # --- retire books of coins we no longer hold ---
    for mint in [m for m, p in entry.items() if p.get("closing")]:
        if mint not in state.positions:
            del entry[mint]

    # --- entries: fast fresh-coin momentum, hottest coins first ---
    candidates = []
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] != "TradeEvent":
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        price = curve_price(curve)
        v = seen.get(mint)
        if v is None:
            seen[mint] = [slot, 1, 0, price, 0]
            continue
        lam = int(e.get("sol_amount", 0) or 0)
        if e.get("is_buy"):
            v[1] += 1
            v[4] += lam
        else:
            v[2] += 1
        if mint in state.positions or mint in entry:
            continue
        first_slot, buys, sells, first_price, vol = v
        if slot - first_slot > FRESH_SLOTS:
            _counts[0] += 1
            continue
        if buys < MIN_BUYS or sells * ONE_SIDE_DIV >= buys:
            _counts[1] += 1
            continue
        if used[0] >= ENTRY_BUDGET:
            _counts[2] += 1
            continue
        if not ge(price, mul(first_price, RISE_NUM, RISE_DEN)):
            _counts[3] += 1
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_CAP_LAMPORTS:
            continue
        candidates.append((vol, mint, min(cap * CAP_HEADROOM_NUM // CAP_HEADROOM_DEN, STAKE)))
    candidates.sort(key=lambda c: (-c[0], c[1]))
    for vol, mint, amount in candidates:
        if used[0] >= ENTRY_BUDGET or slots <= 0:
            _counts[4] += 1
            break
        if free < amount + tx or len(orders) >= caps["max_orders_per_batch"]:
            _counts[5] += 1
            continue
        price = curve_price(state.curves[mint])
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        entry[mint] = {"price": price, "slot": slot, "tier": 0, "closing": False}
        used[0] += 1
        free -= amount + tx
        slots -= 1

    return orders


def _dbg_done(state, done):
    if DBG:
        print("gate-blocked [stale, oneside, budget, fall, nocash, other] =", _counts,
              "entries =", used[0], file=__import__("sys").stderr)


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_done=_dbg_done)
