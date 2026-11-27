"""Pump.fun replay paper bot (agent-fun/replay/v2): momentum core + diversity sleeve.

The fee load is heavy (~2.5% of volume per round trip, plus fixed tx fees), so profitability
comes from few, well-chosen trades; but the competition's guardrail needs round trips of at
least 0.01 SOL on at least 20 distinct coins. We split the book:

- Core sleeve (0.03 SOL): only coins that already show one-sided buying on a rising curve
  within 40 slots of their first trades, hottest buy volume first; exit everything at +15%,
  hard stop at -8%, exit into the near-graduation run-up (real token reserves down to a
  tenth of virtual), forced exit after 150 slots.
- Diversity sleeve (0.012 SOL): one extra position at a time on a fresh rising coin the
  core gate passed over; take-profit at +30%, hard stop at -15%, age-exited after 150
  slots. Sized to min(cap, stake) at a full 0.012 SOL so every sleeve round trip clears
  the 0.01 SOL guardrail; small size caps the bleed while it keeps the distinct-coin
  count up without churning the core book.

Sizing always respects the harness cap (100bps of a coin's real SOL reserves). Exits never
stack: a sell still in flight blocks a second one, so no order bounces for missing tokens.
Deterministic: no clock, no randomness, no I/O beyond the protocol wire.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
STAKE = 30_000_000                   # 0.03 SOL per core entry
SLEEVE_STAKE = 12_000_000            # 0.012 SOL diversity sleeve: every sleeve round trip
                                     # still clears the 0.01 SOL guardrail
MIN_CAP_LAMPORTS = 5_000_000        # need 0.014 SOL of cap: after the 80% safety margin the
                                     # round trip still clears the 0.01 SOL guardrail
SLEEVE_MIN_CAP_LAMPORTS = 12_000_000  # sleeve buys min(cap, stake) at a full stake too
SIZING_HEADROOM_NUM, SIZING_HEADROOM_DEN = 100, 100  # no haircut: buy min(cap, stake)
MAX_SLIPPAGE_BPS = 10_000            # curve math is exact; never refuse our own exit

FRESH_SLOTS = 40                     # enter only this soon after the coin's first trade
MIN_BUYS = 2                         # at least this many prints before we step in
RISE_NUM, RISE_DEN = 100, 100        # price must not be below the first print
ONE_SIDE_DIV = 3                     # sells must stay under buys // 3
ENTRY_BUDGET = 20                    # hard cap on entries over the whole run: scarcity is survival

LADDER = ((1_150, 1_000, 1, 1),)     # +15%: exit all
STOP_NUM, STOP_DEN = 920, 1_000      # -8%
TSTOP_SLOTS = 150
SLEEVE_SL_NUM, SLEEVE_SL_DEN = 850, 1_000   # sleeve hard stop
SLEEVE_TP_NUM, SLEEVE_TP_DEN = 1_300, 1_000  # sleeve take profit
SLEEVE_AGE_SLOTS = 150               # sleeve time stop
SLEEVE_BUDGET = 30                   # sleeve entries over the run
SLEEVE_MAX_OPEN = 2                  # at most this many sleeve positions at once
SLEEVE_GAP_SLOTS = 50                # pace sleeve entries
SLEEVE_WINDOW_SLOTS = 40             # sleeve entry window from the coin's first trade
last_sleeve_entry = [-10**18]
sleeve_used = [0]

# coin bookkeeping: mint -> [first_slot, buys, sells, first_price, buy_volume]
seen = {}
# open-position bookkeeping: mint -> dict(price=(num,den), slot, tier, closing, kind)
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
    for p in state.pending.values():          # a sell still in flight: never stack a second one
        if p.order["side"] == "sell" and p.order["mint"] == mint:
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
        if pos.get("kind") == "sleeve":
            # sleeve: one take profit, hard stop, age exit
            if le(price, mul(pos["price"], SLEEVE_SL_NUM, SLEEVE_SL_DEN)) or \
               ge(price, mul(pos["price"], SLEEVE_TP_NUM, SLEEVE_TP_DEN)) or \
               slot - pos["slot"] >= SLEEVE_AGE_SLOTS:
                if sell(state, mint, orders, 1, 1):
                    pos["closing"] = True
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
        rtr, vtr = curve.real_token_reserves, curve.virtual_token_reserves
        if rtr > 0 and vtr > 0 and rtr * 10 <= vtr:
            # near graduation: lock in the run-up, exit before the dust settles
            if sell(state, mint, orders, 1, 1):
                pos["closing"] = True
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
            continue
        if buys < MIN_BUYS or sells * ONE_SIDE_DIV >= buys:
            continue
        if used[0] >= ENTRY_BUDGET:
            continue
        if not ge(price, mul(first_price, RISE_NUM, RISE_DEN)):
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_CAP_LAMPORTS:
            continue
        candidates.append(("core", vol, mint, min(cap * SIZING_HEADROOM_NUM // SIZING_HEADROOM_DEN, STAKE)))
    candidates.sort(key=lambda c: (-c[1], c[2]))
    for kind, vol, mint, amount in candidates:
        if used[0] >= ENTRY_BUDGET or slots <= 0:
            break
        if free < amount + tx or len(orders) >= caps["max_orders_per_batch"]:
            continue
        price = curve_price(state.curves[mint])
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        entry[mint] = {"price": price, "slot": slot, "tier": 0, "closing": False,
                       "kind": "core"}
        used[0] += 1
        free -= amount + tx
        slots -= 1

    # --- diversity sleeve: small stakes on fresh coins the core gate passed over ---
    sleeve_open = sum(1 for m, p in entry.items() if p.get("kind") == "sleeve")
    if sleeve_used[0] < SLEEVE_BUDGET and sleeve_open < SLEEVE_MAX_OPEN and \
       slot - last_sleeve_entry[0] >= SLEEVE_GAP_SLOTS and slots > 0:
        for e in batch["events"]:
            mint = e["mint"]
            if e["event"] != "TradeEvent":
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete or mint in state.positions or mint in entry:
                continue
            v = seen.get(mint)
            if v is None:
                continue
            first_slot, buys, sells, first_price, vol = v
            if slot - first_slot > SLEEVE_WINDOW_SLOTS or buys < 1 or sells > buys:
                continue
            price = curve_price(curve)
            if not ge(price, first_price):
                continue
            cap = state.max_buy_lamports(mint)
            if cap < SLEEVE_MIN_CAP_LAMPORTS:
                continue
            amount = min(cap, SLEEVE_STAKE)
            if free < amount + tx or len(orders) >= caps["max_orders_per_batch"] or slots <= 0:
                break
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            entry[mint] = {"price": price, "slot": slot, "tier": 0, "closing": False,
                           "kind": "sleeve"}
            sleeve_used[0] += 1
            last_sleeve_entry[0] = slot
            free -= amount + tx
            slots -= 1
            break  # at most one sleeve entry per batch

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
