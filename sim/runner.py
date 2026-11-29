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


class LookaheadError(RuntimeError):
    pass


class GuardedBroker:
    """What a strategy is allowed to see: market data only up to `now`, orders only at >= now.
    Any attempt to read the future tape raises LookaheadError (the run is invalid)."""

    def __init__(self, ex):
        self._ex = ex
        self.now = -1e18

    def _chk_read(self, t):
        if t > self.now + 1e-6:
            raise LookaheadError(f"read at {t} > now {self.now}")

    def _chk_order(self, t):
        if t < self.now - 1e-6:
            raise LookaheadError(f"order back-dated {t} < now {self.now}")

    def quote(self, t, *a, **k):
        self._chk_read(t)
        return self._ex.quote(t, *a, **k)

    def side_quote(self, t, side):
        self._chk_read(t)
        return self._ex.side_quote(t, side)

    def ioc(self, t, *a, **k):
        self._chk_order(t)
        return self._ex.ioc(t, *a, **k)

    def market_sell(self, t, *a, **k):
        self._chk_order(t)
        return self._ex.market_sell(t, *a, **k)

    def place_resting(self, t, *a, **k):
        self._chk_order(t)
        return self._ex.place_resting(t, *a, **k)

    def cancel(self, t, order):
        self._chk_order(t)
        return self._ex.cancel(t, order)

    def position_side(self):
        return self._ex.position_side()


def _game(name):
    from backtest.engine import load_game
    if name not in _GAME_CACHE:
        if name.startswith("poly:"):
            from sim.venues import load_poly_game
            _GAME_CACHE[name] = load_poly_game(name.split(":", 1)[1])
        else:
            _GAME_CACHE[name] = load_game(name)
    return _GAME_CACHE[name]


STRICT = False      # module-level switches so evaluate.py --strict can flip them for every run
REACT = 0.5         # strict timing: the basket can't be earlier than first market evidence - REACT


def _first_evidence(g, t0, s):
    """First fill that shows the market reacting to the play: same-direction taker paying >= 1c over the
    last same-direction price seen 6 s before the stamp, inside [t0-6, t0+4]."""
    import bisect as _b
    BP = g.P if s == 1 else 1.0 - g.P
    i0 = _b.bisect_right(g.T, t0 - 6.0) - 1
    ref = None
    while i0 >= 0 and g.T[i0] >= t0 - 66:
        if g.D[i0] == s:
            ref = BP[i0]
            break
        i0 -= 1
    if ref is None:
        return None
    lo, hi = _b.bisect_right(g.T, t0 - 6.0), _b.bisect_right(g.T, t0 + 4.0)
    for j in range(lo, hi):
        if g.D[j] == s and BP[j] >= ref + 0.01 - 1e-9:
            return float(g.T[j])
    return None


def _strict_timing(g, presses):
    """Shift each press later if its assumed event time precedes first market evidence - REACT."""
    from datetime import datetime
    stamps = {p["id"]: (p["t0"], p["s"]) for p in g.plays}
    for pr in presses:
        if pr.play_id not in stamps:
            continue
        t0, s = stamps[pr.play_id]
        if pr.t_event < t0 - 6.0:          # not timed off this play (e.g. placebo presses): leave alone
            continue
        fe = _first_evidence(g, t0, s)
        if fe is None:
            continue
        delta = (fe - REACT) - pr.t_event
        if delta > 0:
            pr.t_event += delta
            pr.t_press += delta
            pr.t_server += delta
    presses.sort(key=lambda x: x.t_server)
    return presses


def run_one(game: str, params: Params, profile="optimized", seed=0, share=0.5, ioc_window=3.0,
            strategy_cls=RefStrategy, relay_lat=RELAY_LAT, keep_log=False) -> dict:
    g = _game(game)
    from sim.venues import FEES, venue_of
    tr, mr = FEES[venue_of(game)]
    ex = Exchange(g, share=share, ioc_window=ioc_window, seed=seed, strict=STRICT, taker_rate=tr, maker_rate=mr)
    bx = GuardedBroker(ex)
    strat = strategy_cls(params)
    presses = simulate_presses(game.split(":", 1)[-1], profile, seed)
    if STRICT:
        presses = _strict_timing(g, presses)
    from types import SimpleNamespace
    HIDDEN = ("t_event", "truth_team", "truth_points", "kind")      # ground truth: never shown to the engine
    views = [SimpleNamespace(**{k: v for k, v in pr.to_dict().items() if k not in HIDDEN}) for pr in presses]
    truth = {id(v): pr for v, pr in zip(views, presses)}
    q = [(pr.t_server, 0, i, "press", views[i]) for i, pr in enumerate(presses)]
    heapq.heapify(q)
    n = len(q)
    while q:
        t, _, _, kind, obj = heapq.heappop(q)
        bx.now = t
        if kind == "press":
            strat.on_press(t, obj, bx, relay_lat)
        else:
            strat.on_timer(t, obj[0], obj[1], bx, relay_lat)
        for (tt, k, payload) in strat.timers:
            n += 1
            heapq.heappush(q, (tt, 1, n, "timer", (k, payload)))
        strat.timers.clear()
    t_end = float(g.T[-1])
    ex.advance(t_end)
    entries = [r for r in strat.log if r["ev"] == "entry" and r["qty"] > 0]
    # expected-value accounting: every fill marked to the home mid 30 s later (post-event fair)
    ev_pnl, pos, max_pos = 0.0, 0.0, 0.0
    for f in ex.fills:
        sign = 1 if f.action == "buy" else -1
        qh = sign * f.side * f.qty
        ph = f.price if f.side == 1 else 1 - f.price
        m = ex.quote(f.t + 30.0)["mid"]
        ev_pnl += qh * ((m if m is not None else ph) - ph) - f.fee
        pos += qh
        max_pos = max(max_pos, abs(pos))
    out = {
        "game": game, "seed": seed, "profile": profile if isinstance(profile, str) else profile.name,
        "pnl": ex.equity(t_end), "pnl_settle": ex.settle(), "ev": ev_pnl, "fees": ex.fees,
        "max_pos": max_pos,
        "entries": len(entries), "contracts": sum(r["qty"] for r in entries),
        "volume_usd": sum(r["qty"] * r["vwap"] for r in entries),
        "wrong_entries": sum(1 for r in entries if truth.get(r.get("_view")) is not None and
                             truth[r["_view"]].kind in ("wrong_team", "false_make")),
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
    ev = np.array([r["ev"] for r in rows])
    pg_ev = {}
    for r in rows:
        pg_ev.setdefault(r["game"], []).append(r["ev"])
    return {
        "mean_ev_per_game": float(ev.mean()),
        "worst_game_ev": float(min(np.mean(v) for v in pg_ev.values())),
        "per_game_ev": {k: round(float(np.mean(v)), 1) for k, v in pg_ev.items()},
        "mean_max_pos": float(np.mean([r["max_pos"] for r in rows])),
        "realized_sd": float(pnl.std()),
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
