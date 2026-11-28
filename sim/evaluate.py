"""Standard verification harness for any strategy variant.

    python -m sim.evaluate                                   # reference strategy, champion params
    python -m sim.evaluate --strategy sim.variants.foo:FooStrategy --params '{"H": 45}'

Reports (all $ per game, $1k cap unless params say otherwise):
  train     mean over TRAIN games x seeds          (use for tuning)
  valid     mean over VALID games x seeds          (never tune on it; must also improve)
  robust    min(train, valid)                      the number to maximise
  p10       10th percentile game                   downside
  placebos  wrong-team / 10 s late / random-early  MUST be negative, else the variant has a leak
  profiles  perfect / baseline / congested humans  sensitivity to the human
  ev_*      expected value: every fill marked to the mid 30 s later (removes hold-position luck)
A variant is ACCEPTED only if ev_robust improves by > $5, realized robust doesn't collapse, and every
placebo EV stays < 0.
"""
from __future__ import annotations

import argparse
import importlib
import json
from dataclasses import replace, fields

import sim.human as H
from sim.runner import evaluate
from sim.strategy_ref import RefStrategy, Params

TRAIN = ["lal-sas-2026-11-27", "mem-min-2026-11-27", "dal-phx-2026-11-27"]
VALID = ["atl-bos-2026-11-27", "nop-lac-2026-11-27"]
ALL = TRAIN + VALID

CHAMPION = dict(exit="maker_hold", target_frac=1.0, H=30.0, min_move=0.04, trade_ft=False,
                chase=0.3, min_edge=0.02, inv_cap=2000)

_base = H.PROFILES["optimized"]
H.PROFILES.update({
    "placebo_wrongteam": replace(_base, name="placebo_wrongteam", wrong_team=1.0),
    "placebo_late10": replace(_base, name="placebo_late10", stamp_lag=-10.0, stamp_lag_sd=0.0),
    "placebo_early30": replace(_base, name="placebo_early30", stamp_lag=30.0, stamp_lag_sd=5.0),
})


def load_strategy(spec: str | None):
    if not spec:
        return RefStrategy, Params
    mod, _, cls = spec.partition(":")
    m = importlib.import_module(mod)
    S = getattr(m, cls)
    P = getattr(m, "Params", Params)
    return S, P


def full_report(S=RefStrategy, P=Params, overrides=None, seeds=6, share=0.5, quick=False, profile="optimized"):
    kw = {**CHAMPION, **(overrides or {})}
    names = {f.name for f in fields(P)}
    p = P(**{k: v for k, v in kw.items() if k in names})
    sd = range(seeds)
    tr = evaluate(p, TRAIN, profile, sd, share, strategy_cls=S)
    va = evaluate(p, VALID, profile, sd, share, strategy_cls=S)
    rep = {"params": p.as_dict() if hasattr(p, "as_dict") else kw,
           "train": round(tr["mean_pnl_per_game"], 1), "valid": round(va["mean_pnl_per_game"], 1),
           "robust": round(min(tr["mean_pnl_per_game"], va["mean_pnl_per_game"]), 1),
           "ev_train": round(tr["mean_ev_per_game"], 1), "ev_valid": round(va["mean_ev_per_game"], 1),
           "ev_robust": round(min(tr["mean_ev_per_game"], va["mean_ev_per_game"]), 1),
           "ev_per_game": {**tr["per_game_ev"], **va["per_game_ev"]},
           "realized_sd": round((tr["realized_sd"] + va["realized_sd"]) / 2, 1),
           "max_pos": round((tr["mean_max_pos"] + va["mean_max_pos"]) / 2, 0),
           "p10": round(min(tr["p10_pnl_per_game"], va["p10_pnl_per_game"]), 1),
           "per_game": {**tr["per_game_mean"], **va["per_game_mean"]},
           "entries": round((tr["mean_entries"] + va["mean_entries"]) / 2, 1),
           "fees": round((tr["mean_fees"] + va["mean_fees"]) / 2, 1)}
    if quick:
        return rep
    rep["placebos"] = {}
    for pr in ("placebo_wrongteam", "placebo_late10", "placebo_early30"):
        e = evaluate(p, ALL, pr, range(3), share, strategy_cls=S)
        rep["placebos"][pr] = {"realized": round(e["mean_pnl_per_game"], 1), "ev": round(e["mean_ev_per_game"], 1)}
    rep["placebos_ok"] = all(v["ev"] < 0 for v in rep["placebos"].values())
    rep["profiles"] = {pr: round(evaluate(p, ALL, pr, range(3), share, strategy_cls=S)["mean_pnl_per_game"], 1)
                       for pr in ("perfect", "baseline", "congested")}
    rep["share_sensitivity"] = {str(s): round(evaluate(p, ALL, "optimized", range(3), s, strategy_cls=S)
                                              ["mean_pnl_per_game"], 1) for s in (0.25, 1.0)}
    return rep


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--strategy", default=None, help="module:Class (default: sim.strategy_ref:RefStrategy)")
    ap.add_argument("--params", default=None, help="JSON overrides on top of CHAMPION")
    ap.add_argument("--seeds", type=int, default=6)
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--profile-file", default=None,
                    help="HumanProfile JSON (e.g. from sim.calibrate_from_logs --write-profile) to score YOUR timing")
    ap.add_argument("--share", type=float, default=0.5, help="fraction of stale liquidity you win")
    ap.add_argument("--strict", action="store_true",
                    help="conservative mode: strict IOC liquidity, trade-through-only resting fills, "
                         "basket never earlier than first market evidence - 0.5 s")
    a = ap.parse_args()
    if a.strict:
        import sim.runner as R
        R.STRICT = True
    S, P = load_strategy(a.strategy)
    prof = "optimized"
    if a.profile_file:
        from sim.human import HumanProfile
        hp = HumanProfile(**json.loads(open(a.profile_file).read()))
        hp.name = "custom"
        H.PROFILES["custom"] = hp
        prof = "custom"
    print(json.dumps(full_report(S, P, json.loads(a.params) if a.params else None, a.seeds,
                                 share=a.share, quick=a.quick, profile=prof), indent=1))


if __name__ == "__main__":
    main()
