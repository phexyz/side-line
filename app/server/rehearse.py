"""Headless end-to-end check of the APP engine on recorded games (no phone, no network, no orders).

A scripted "perfect tapper" presses the right button `reaction` seconds after every real basket
(ESPN stamp - stamp_lag) and the full app stack runs: risk gates -> decide() -> SimBroker/ReplayMarket
-> exits -> ledger. Confirms the deployed code path reproduces the research P&L.

    python -m app.server.rehearse                    # all recorded games
    python -m app.server.rehearse lal-sas-2026-11-27 --reaction 0.6 --share 0.5
"""
from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import tempfile

from .config import Settings, load_params
from .engine import Engine
from .jsonlog import JsonlLog
from .replay import list_games


class ManualClock:
    """Market time == 'wall' time, advanced explicitly."""
    speed = 1.0

    def __init__(self, t: float):
        self.t = t

    def now(self) -> float:
        return self.t

    def wall_to_mkt(self, wall: float) -> float:
        return wall


async def run_game(game: str, reaction: float = 0.3, share: float = 0.5, params_path=None,
                   data_dir: pathlib.Path | None = None, log_dir: pathlib.Path | None = None,
                   overrides: dict | None = None, wrong_team: bool = False, start: str = "Q1",
                   strict: bool = True) -> dict:
    s = Settings.from_env({"MODE": "replay", "APP_TOKEN": "x"})
    s.replay_strict = strict
    if data_dir:
        s.data_dir = data_dir
    s.replay_share = share
    sp, rl = load_params(params_path)
    for k, v in (overrides or {}).items():
        setattr(sp, k, v)
    rl.dedupe_s = 0.5
    rl.max_consecutive_losses = 10 ** 6         # measure the strategy, not the circuit breaker
    rl.max_daily_loss_usd = 10 ** 9
    tmp = pathlib.Path(log_dir or tempfile.mkdtemp())
    eng = Engine(s, sp, rl, jlog=JsonlLog(tmp, prefix=f"rehearse-{game}"))
    await eng.select(game, start=start)
    g = eng.game
    clk = ManualClock(g.start_time(start))
    eng.clock = clk
    eng.risk.arm()
    cues = [c for c in g.cues if c.t_event >= clk.t]
    step = 0.25
    for i, c in enumerate(cues):
        t_press = c.t_event + reaction
        while clk.t + step < t_press:
            clk.t += step
            await eng._tick()
        clk.t = t_press
        team = c.team if not wrong_team else ("away" if c.team == "home" else "home")
        btn = f"{team.upper()}{min(3, c.points)}"
        await eng.on_fire(None, btn, f"r{i}", None, recv_wall=t_press)
        await asyncio.sleep(0)                   # let _after_entry post the exit
        await asyncio.sleep(0)
    while clk.t < g.t_end:
        clk.t = min(g.t_end, clk.t + 1.0)
        await eng._tick()
    final = g.P[-1]
    settle = 1.0 if final >= 0.5 else 0.0
    led = eng.ledger

    def mid_at(t):
        m = g.quote(t).mid
        return final if m is None else m
    # expected value: every fill marked to the mid 30 s later (removes open-inventory luck)
    ev = sum(f.direction * f.qty * (mid_at(f.t + 30.0) - f.yes_price) - f.fee for f in led.fills)
    out = {"game": game, "presses": len(cues), "fills": led.n_fills, "ev_30s": round(ev, 2),
           "entries": sum(1 for p in eng.plays.values()),
           "fees": round(led.fees, 2), "end_position": led.position,
           "pnl_settled": round(led.cash + led.position * settle, 2),
           "pnl_marked_last": round(led.pnl(final), 2), "log": str(eng.log.path)}
    eng.log.close()
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("games", nargs="*")
    ap.add_argument("--reaction", type=float, default=0.3)
    ap.add_argument("--share", type=float, default=0.5)
    ap.add_argument("--params", default=None)
    ap.add_argument("--wrong-team", action="store_true", help="placebo: press the other team")
    ap.add_argument("--lenient", action="store_true", help="non-strict tape matching (original sim mode)")
    ap.add_argument("--set", default=None, help='JSON strategy overrides, e.g. \'{"chase": 0.5}\'')
    a = ap.parse_args(argv)
    s = Settings.from_env({"MODE": "replay", "APP_TOKEN": "x"})
    games = a.games or [g["game"] for g in list_games(s.data_dir)]
    ov = json.loads(a.set) if a.set else None
    rows = [asyncio.run(run_game(g, a.reaction, a.share, a.params, overrides=ov, wrong_team=a.wrong_team,
                                 strict=not a.lenient)) for g in games]
    for r in rows:
        print(json.dumps(r))
    n = len(rows)
    print(json.dumps({"mean_ev_30s": round(sum(r["ev_30s"] for r in rows) / n, 2),
                      "mean_pnl_settled": round(sum(r["pnl_settled"] for r in rows) / n, 2),
                      "mean_fees": round(sum(r["fees"] for r in rows) / n, 2), "games": n}))


if __name__ == "__main__":
    main()
