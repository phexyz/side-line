"""Calibrate the simulator from a real (paper or live) session: what was YOUR lead and error rate?

    python -m sim.calibrate_from_logs logs/relay-....jsonl lal-sas-2026-11-27 [--write-profile me]

Needs data/<game>/espn.json and kalshi_trades.json (python fetch.py <game> after the game).
For every tap in the relay log, it finds the matching ESPN scoring play and measures:
  lead_vs_stamp     ESPN stamp - tap time (how far ahead of the official feed you were)
  lead_vs_market    first market reaction - tap time (what actually matters: < ~0 means no edge)
  misses / wrong team / wrong points / false taps
It also reports IOC fill rates and resting-bid fills from the log. With --write-profile NAME it saves a
HumanProfile fitted to you to sim/profiles/NAME.json; `python -m sim.evaluate --profile-file ...` then
scores the strategy for YOUR measured timing and errors (the go/no-go gate in docs/DEPLOYMENT_PLAN.md).
"""
from __future__ import annotations

import argparse
import json
import math
import pathlib
import statistics
from dataclasses import asdict, replace

from backtest.engine import load_game
from sim.human import PROFILES
from sim.runner import _first_evidence

ROOT = pathlib.Path(__file__).resolve().parent.parent
STAMP_LAG = 2.75


def load_log(path):
    recs = [json.loads(l) for l in open(path) if l.strip()]
    return recs


def calibrate(log_path, game, window=(-8.0, 6.0)):
    g = load_game(game)
    recs = load_log(log_path)
    presses = [r for r in recs if r.get("ev") == "press"]
    decisions = {r["play"]: r for r in recs if r.get("ev") == "decision"}
    fgs = [p for p in g.plays if not p["is_ft"]]
    used, rows = set(), []
    for pr in presses:
        t = pr.get("tap_wall") or pr.get("mkt")
        btn = pr.get("btn", "")
        team = "home" if btn.startswith("HOME") else "away"
        pts = int(btn[-1]) if btn[-1:].isdigit() else 0
        s = 1 if team == "home" else -1
        # nearest scoring play whose stamp is within the window after/before the tap
        cands = [p for p in g.plays if window[0] <= p["t0"] - t <= window[1] + STAMP_LAG]
        match = min(cands, key=lambda p: (p["s"] != s, abs(p["t0"] - STAMP_LAG - t)), default=None)
        if match is None:
            rows.append({"play": pr.get("play"), "btn": btn, "kind": "false_tap"})
            continue
        used.add(match["id"])
        kind = "normal"
        if match["s"] != s:
            kind = "wrong_team"
        elif match["pts"] != pts:
            kind = "wrong_points"
        fe = _first_evidence(g, match["t0"], match["s"])
        rows.append({"play": pr.get("play"), "btn": btn, "kind": kind, "espn_play": match["id"],
                     "lead_vs_stamp": round(match["t0"] - t, 3),
                     "lead_vs_market": None if fe is None else round(fe - t, 3),
                     "decision": (decisions.get(pr.get("play")) or {}).get("reason")})
    missed = [p for p in fgs if p["id"] not in used]
    leads = [r["lead_vs_stamp"] for r in rows if r.get("lead_vs_stamp") is not None and r["kind"] == "normal"]
    mleads = [r["lead_vs_market"] for r in rows if r.get("lead_vs_market") is not None and r["kind"] == "normal"]
    acks = [r for r in recs if r.get("ev") == "order_ack"]
    sends = {r["play"]: r for r in recs if r.get("ev") == "order_send"}
    fills = [r for r in recs if r.get("ev") == "fill"]
    n_tap = max(1, len(presses))

    def q(xs, f):
        xs = sorted(xs)
        return None if not xs else round(xs[min(len(xs) - 1, int(f * len(xs)))], 3)

    rep = {
        "game": game, "taps": len(presses), "field_goals": len(fgs),
        "miss_rate": round(len(missed) / max(1, len(fgs)), 3),
        "wrong_team_rate": round(sum(r["kind"] == "wrong_team" for r in rows) / n_tap, 3),
        "wrong_points_rate": round(sum(r["kind"] == "wrong_points" for r in rows) / n_tap, 3),
        "false_tap_rate": round(sum(r["kind"] == "false_tap" for r in rows) / n_tap, 3),
        "lead_vs_stamp_s": {"p10": q(leads, .1), "median": q(leads, .5), "p90": q(leads, .9)},
        "lead_vs_market_s": {"p10": q(mleads, .1), "median": q(mleads, .5), "p90": q(mleads, .9),
                             "share_positive": round(sum(x > 0 for x in mleads) / len(mleads), 3) if mleads else None},
        "orders": len(acks), "ioc_filled_contracts": sum(a.get("filled") or 0 for a in acks),
        "rest_fills": sum(f["qty"] for f in fills if f.get("kind") == "entry_rest"),
        "exit_fills": sum(f["qty"] for f in fills if f.get("kind") == "exit"),
        "ack_ms_median": q([a["ack_ms"] for a in acks if a.get("ack_ms") is not None], .5),
        "rows": rows,
    }
    # fitted HumanProfile: reaction so that simulated (stamp - tap) matches the measured median, assuming
    # the simulator's stamp_lag; error rates as measured
    if leads:
        med = statistics.median(leads)
        spread = (q(leads, .9) - q(leads, .1)) / 2.56 if len(leads) >= 5 else 0.3
        react = max(0.05, STAMP_LAG - med)
        base = PROFILES["optimized"]
        prof = replace(base, name="measured", reaction_median=round(react, 3),
                       reaction_sigma=round(min(1.0, max(0.05, spread / max(react, 0.05))), 3),
                       miss=rep["miss_rate"], wrong_team=rep["wrong_team_rate"],
                       wrong_points=rep["wrong_points_rate"], network="arena_wifi")
        rep["fitted_profile"] = asdict(prof)
    return rep


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("log")
    ap.add_argument("game")
    ap.add_argument("--write-profile", default=None)
    a = ap.parse_args()
    rep = calibrate(a.log, a.game)
    show = {k: v for k, v in rep.items() if k != "rows"}
    print(json.dumps(show, indent=1))
    if a.write_profile and "fitted_profile" in rep:
        d = ROOT / "sim" / "profiles"
        d.mkdir(exist_ok=True)
        (d / f"{a.write_profile}.json").write_text(json.dumps(rep["fitted_profile"], indent=1))
        print("wrote", d / f"{a.write_profile}.json")


if __name__ == "__main__":
    main()
