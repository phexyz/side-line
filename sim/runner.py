"""Closed-loop simulator: simulated human -> strategy engine -> Kalshi tape replay.

    python -m sim.runner                       # default params, all games, optimized profile, 20 seeds
    python -m sim.runner --games lal-sas-2026-11-27 --profile baseline --seeds 50

Each run: presses from sim.human for (game, profile, seed); events processed in server-time order;
relay->Kalshi latency added to every order; P&L marked at the end of each game at the mid
(positions still open are also reported at settlement separately).
"""
from __future__ import annotations

import argparse
import heapq
import json
import statistics
from dataclasses import replace

import numpy as np

from sim.exchange import Exchange
from sim.human import simulate_presses, PROFILES
from sim.strategy_ref import RefStrategy, Params

GAMES = ["lal-sas-2026-11-27", "atl-bos-2026-11-27", "nop-lac-2026-11-27",
         "dal-phx-2026-11-27", "mem-min-2026-11-27"]
RELAY_LAT = 0.015          # relay server next to Kalshi -> matching engine (one way), seconds

_GAME_CACHE = {}


def _game(name):
    from backtest.engine import load_game
    if name not in _GAME_CACHE:
        _GAME_CACHE[name] = load_game(name)
    return _GAME_CACHE[name]


def run_one(game: str, params: Params, profile="optimized", seed=0, share=0.5, ioc_window=3.0,
            strategy_cls=RefStrategy, relay_lat=RELAY_LAT, keep_log=False) -> dict:
    g = _game(game)
    ex = Exchange(g, share=share, ioc_window=ioc_window, seed=seed)
    strat = strategy_cls(params)
    presses = simulate_presses(game, profile, seed)
    q = [(pr.t_server, 0, i, "press", pr) for i, pr in enumerate(presses)]
    heapq.heapify(q)
    n = len(q)
    while q:
        t, _, _, kind, obj = heapq.heappop(q)
        if kind == "press":
            strat.on_press(t, obj, ex, relay_lat)
        else:
            strat.on_timer(t, obj[0], obj[1], ex, relay_lat)
        for (tt, k, payload) in strat.timers:
            n += 1
            heapq.heappush(q, (tt, 1, n, "timer", (k, payload)))
        strat.timers.clear()
    t_end = float(g.T[-1])
    ex.advance(t_end)
    entries = [r for r in strat.log if r["ev"] == "entry" and r["qty"] > 0]
    out = {
        "game": game, "seed": seed, "profile": profile if isinstance(profile, str) else profile.name,
        "pnl": ex.equity(t_end), "pnl_settle": ex.settle(), "fees": ex.fees,
        "entries": len(entries), "contracts": sum(r["qty"] for r in entries),
        "volume_usd": sum(r["qty"] * r["vwap"] for r in entries),
        "wrong_entries": sum(1 for r in entries if r["kind"] in ("wrong_team", "false_make")),
        "open_at_end": ex.pos,
    }
    # per-entry realized P&L proxy: group fills by time between entries
    if keep_log:
        out["log"] = strat.log
        out["fills"] = [f.__dict__ for f in ex.fills]
    return out


def evaluate(params: Params, games=GAMES, profile="optimized", seeds=range(10), share=0.5,
             ioc_window=3.0, strategy_cls=RefStrategy) -> dict:
    rows = [run_one(g, params, profile, s, share, ioc_window, strategy_cls) for g in games for s in seeds]
    per_game = {}
    for r in rows:
        per_game.setdefault(r["game"], []).append(r["pnl"])
    pg_mean = {g: float(np.mean(v)) for g, v in per_game.items()}
    pnl = np.array([r["pnl"] for r in rows])
    return {
        "mean_pnl_per_game": float(pnl.mean()),
        "median_pnl_per_game": float(np.median(pnl)),
        "p10_pnl_per_game": float(np.percentile(pnl, 10)),
        "worst_game_mean": float(min(pg_mean.values())),
        "per_game_mean": {k: round(v, 1) for k, v in pg_mean.items()},
        "mean_entries": float(np.mean([r["entries"] for r in rows])),
        "mean_volume_usd": float(np.mean([r["volume_usd"] for r in rows])),
        "mean_fees": float(np.mean([r["fees"] for r in rows])),
        "return_on_volume": float(pnl.sum() / max(1e-9, sum(r["volume_usd"] for r in rows))),
        "n_runs": len(rows),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--games", nargs="*", default=GAMES)
    ap.add_argument("--profile", default="optimized", choices=list(PROFILES))
    ap.add_argument("--seeds", type=int, default=20)
    ap.add_argument("--share", type=float, default=0.5)
    ap.add_argument("--params", default=None, help="JSON dict of Params overrides")
    a = ap.parse_args()
    p = Params(**json.loads(a.params)) if a.params else Params()
    res = evaluate(p, a.games, a.profile, range(a.seeds), a.share)
    print(json.dumps({"params": p.as_dict(), "profile": a.profile, "share": a.share, **res}, indent=1))


if __name__ == "__main__":
    main()
