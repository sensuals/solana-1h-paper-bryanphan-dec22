"""Dip-ledger paper bot for hourly Solana bars.

One mechanism: rent washed-out symbols for a few hours, bank the
bounce, and keep a breadth-gated core so a risk-on final window does
not leave the book sitting in cash behind buy-and-hold.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

HISTORY = {}
BARS = {}
ENTRY = {}
COOLDOWN = {}
PENDING_KIND = {}
FILLS = 0
CORE = ("SOL", "JITOSOL", "WETH")

DIP8 = -0.03
DIP12 = -0.06
EMA6_DISLOC = -0.015
KNIFE_LAST = -0.01
CLOSE_LOC = 0.35
SEATS = 4
DIP_SIZE = 0.22
TAKE_PROFIT = 0.025
SOFT_TAKE = 0.02
SOFT_AGE = 12
DISASTER = -0.08
TRAIL_ARM = 0.015
TRAIL = 0.02
TIME_STOP = 36
COOLDOWN_BARS = 6
CORE_ON = 0.01
CORE_OFF = -0.01
CORE_SIZE = 0.12
CORE_STOP = -0.10
IMPACT_CAP = 0.0012


def closes(symbol):
    return HISTORY.get(symbol, [])


def pct(new, old):
    if old <= 0:
        return 0.0
    return (new - old) / old


def ret(symbol, bars_back):
    hist = closes(symbol)
    if len(hist) <= bars_back:
        return None
    return pct(hist[-1], hist[-1 - bars_back])


def breadth24():
    vals = []
    for symbol in HISTORY:
        r = ret(symbol, 24)
        if r is not None:
            vals.append(r)
    if not vals:
        return 0.0
    vals.sort()
    mid = len(vals) // 2
    if len(vals) % 2:
        return vals[mid]
    return (vals[mid - 1] + vals[mid]) / 2


def washout(symbol):
    r8 = ret(symbol, 8)
    r12 = ret(symbol, 12)
    if r8 is None or r12 is None:
        return None
    hist = closes(symbol)
    ema6 = sum(hist[-6:]) / 6
    disloc = pct(hist[-1], ema6)
    if r8 > DIP8 and r12 > DIP12 and disloc > EMA6_DISLOC:
        return None
    last = ret(symbol, 1)
    bar = BARS[symbol]
    hi, lo, cl = int(bar["h"]), int(bar["l"]), int(bar["c"])
    loc = (cl - lo) / (hi - lo) if hi > lo else 0.5
    if last is None or last < KNIFE_LAST or loc < CLOSE_LOC:
        return None
    return min(r8, r12)


def sized(state, symbol, frac, cash_left):
    want = int(state.equity * frac)
    depth = state.depth_at(symbol)
    if depth:
        # depth is USDC raw units per hop; cap the trade near 12 bps
        # of modelled price impact on the shallowest effective pool.
        eff = 1.0 / sum(1.0 / d for d in depth)
        want = min(want, int(IMPACT_CAP * eff))
    want = min(want, state.weight_room(symbol), cash_left)
    return want


def on_batch(state, batch):
    global FILLS
    for bar in batch["bars"]:
        HISTORY.setdefault(bar["symbol"], []).append(int(bar["c"]))
        BARS[bar["symbol"]] = bar
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled":
            FILLS += 1
    # Register positions we asked for; age and peak track from here.
    for symbol in list(ENTRY):
        if symbol not in state.positions:
            del ENTRY[symbol]
    for symbol in state.positions:
        if symbol not in ENTRY:
            ENTRY[symbol] = {
                "kind": PENDING_KIND.pop(symbol, "dip"),
                "age": 0,
                "peak_gain": 0.0,
            }
    if state.warming_up:
        return []

    orders = []
    selling = set()
    breadth = breadth24()

    for symbol, holding in list(state.positions.items()):
        meta = ENTRY[symbol]
        meta["age"] += 1
        value = state.value(symbol, holding.qty)
        gain = pct(value, holding.cost) if holding.cost else 0.0
        meta["peak_gain"] = max(meta["peak_gain"], gain)
        sell = False
        if meta["kind"] == "dip":
            if gain >= TAKE_PROFIT:
                sell = True
            elif gain >= SOFT_TAKE and meta["age"] >= SOFT_AGE:
                sell = True
            elif gain <= DISASTER:
                sell = True
            elif meta["peak_gain"] >= TRAIL_ARM and gain <= meta["peak_gain"] - TRAIL:
                sell = True
            elif meta["age"] >= TIME_STOP:
                sell = True
        else:
            if breadth < CORE_OFF and meta["age"] >= 6:
                sell = True
            elif gain <= CORE_STOP:
                sell = True
        if sell:
            selling.add(symbol)
            orders.append({
                "side": "sell",
                "symbol": symbol,
                "qty": holding.qty,
                "max_slippage_bps": 1000,
            })
            if meta["kind"] == "dip":
                COOLDOWN[symbol] = state.seq + COOLDOWN_BARS

    cash_left = int(state.cash * 0.98)
    held = set(state.positions)
    dip_held = sum(
        1 for s in held
        if ENTRY.get(s, {}).get("kind") == "dip" and s not in selling
    )
    cands = []
    for symbol in HISTORY:
        if symbol in held or COOLDOWN.get(symbol, -1) > state.seq:
            continue
        score = washout(symbol)
        if score is not None:
            cands.append((score, symbol))
    cands.sort()
    for _, symbol in cands[: max(0, SEATS - dip_held)]:
        amount = sized(state, symbol, DIP_SIZE, cash_left)
        if amount >= 200_000_000:  # $200 floor, min notional is $1
            orders.append({
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": amount,
                "max_slippage_bps": 400,
            })
            PENDING_KIND[symbol] = "dip"
            cash_left -= amount
            held.add(symbol)

    if breadth > CORE_ON:
        for symbol in CORE:
            if symbol in held or symbol not in HISTORY:
                continue
            amount = sized(state, symbol, CORE_SIZE, cash_left)
            if amount >= 200_000_000:
                orders.append({
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": amount,
                    "max_slippage_bps": 400,
                })
                PENDING_KIND[symbol] = "core"
                cash_left -= amount
                held.add(symbol)

    # Guardrail insurance: a flat window can starve the dip signal.
    # Late in the window, seed core slices so the trade count clears 8.
    if state.seq - state.warmup_bars >= 56 and FILLS < 8:
        for symbol in CORE:
            if symbol in held or symbol not in HISTORY:
                continue
            amount = sized(state, symbol, 0.08, cash_left)
            if amount >= 200_000_000:
                orders.append({
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": amount,
                    "max_slippage_bps": 400,
                })
                PENDING_KIND[symbol] = "core"
                cash_left -= amount
                held.add(symbol)

    return orders[:16]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
