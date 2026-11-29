"""Other venues on the same simulator: build a Game whose tape comes from another exchange's fills.

  poly:<game>   Polymarket (international, on-chain CLOB) fills from data/<game>/poly_trades.json.
                Timestamps are on-chain settlement times; the match happened earlier, so they are shifted
                back by POLY_LAG seconds (measured ~2 s: Polymarket's repricing curve trails Kalshi's matching-
                engine curve by ~2 s on the same plays). Taker direction = the trade record's BUY/SELL of its
                outcome token (data-api reports the taker side).
Fees (assumptions, see docs/venues.md): Polymarket sports taker rate 0.05*C*P*(1-P), makers free.
"""
from __future__ import annotations

import json
from dataclasses import replace

import numpy as np

from backtest.engine import DATA, load_game

POLY_LAG = 2.0
FEES = {"kalshi": (0.07, 0.0175), "poly": (0.05, 0.0)}


def load_poly_game(name: str, lag: float | None = None):
    lag = POLY_LAG if lag is None else lag
    g = load_game(name)                       # ESPN plays, teams, result (Kalshi tape replaced below)
    d = json.loads((DATA / name / "poly_trades.json").read_text())
    home_outcome = json.loads(d["market"]["outcomes"])[1]       # "Away vs. Home"
    rows = []
    for t in d["trades"]:
        h = t["outcome"] == home_outcome
        px = t["price"] if h else 1 - t["price"]
        dd = (1 if t["side"] == "BUY" else -1) * (1 if h else -1)
        rows.append((float(t["timestamp"]) - lag, px, float(t["size"]), dd))
    rows.sort()
    a = np.array(rows, dtype=float)
    return replace(g, name=f"poly:{name}", T=a[:, 0], P=a[:, 1], Q=a[:, 2], D=a[:, 3].astype(int))


def venue_of(name: str) -> str:
    return name.split(":", 1)[0] if ":" in name else "kalshi"
