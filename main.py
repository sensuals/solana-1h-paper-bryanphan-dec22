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
ENTRY = {}
COOLDOWN = {}


def closes(symbol):
    return HISTORY.get(symbol, [])


def pct(new, old):
    if old <= 0:
        return 0.0
    return (new - old) / old


def on_batch(state, batch):
    for bar in batch["bars"]:
        HISTORY.setdefault(bar["symbol"], []).append(int(bar["c"]))
    if state.warming_up:
        return []
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)
