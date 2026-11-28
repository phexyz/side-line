"""Final strategy selection: every candidate scored in BOTH default and strict simulator modes, 12 seeds,
with placebos in both modes. Writes sim/results/final_select.json and prints a ranking.

Selection rule (deliberately conservative, because real liquidity is unobserved):
  1. every placebo EV < 0 in BOTH modes (no component that profits without the information edge)
  2. maximise strict ev_robust (the pessimistic liquidity/timing world), tie-break on default ev_robust
  3. prefer lower realized_sd / better p10 when strict ev_robust is within $10
"""
from __future__ import annotations

import json
import pathlib
import sys

import sim.runner as R
from sim.evaluate import full_report, load_strategy

REST = {"chase": 0.4, "min_edge": 0.01, "rest_s": 6, "rest_off": 0.01, "rest_frac": 1, "rest_min_over": 0.02}
CANDIDATES = {
    "champion0 (maker_hold ref)": ("", {}),
    "RestEntry (r1)": ("sim.variants.r1_entry_rest:RestEntry", REST),
    "ExitR2 (r2)": ("sim.variants.r2_exit:ExitR2", {**REST, "merge": True, "exit_on_skip": True, "ask_off": 0,
                                                   "H": 60, "reprice_s": 1, "exit_skew": 0.03, "skew_c": 0.5}),
    "SelectRest full (r2 champ)": ("sim.variants.r2_select:SelectRest",
                                   {**REST, "end_s": 24, "undo_mode": "last", "q4_cap": 6000, "q4_usd": 3000,
                                    "q4_exp": 8000}),
    "SelectRest dead+undo (no Q4 size-up)": ("sim.variants.r2_select:SelectRest",
                                             {**REST, "end_s": 24, "undo_mode": "last"}),
    "R2Entry (r2)": ("sim.variants.r2_entry:R2Entry",
                     {"chase": 0.4, "min_edge": 0.01, "rest_s": 6, "rest_off": 0.03, "rest_frac": 1,
                      "rest_min_over": 0, "rest_levels": 2, "rest_step": 0.01, "rest_pow": 1}),
}


def score(spec, params, strict, seeds=12):
    R.STRICT = strict
    S, P = load_strategy(spec or None)
    rep = full_report(S, P, params, seeds=seeds)
    R.STRICT = False
    keep = ("ev_robust", "ev_train", "ev_valid", "robust", "p10", "realized_sd", "max_pos", "entries", "fees",
            "placebos", "placebos_ok", "profiles", "share_sensitivity", "ev_per_game")
    return {k: rep[k] for k in keep}


def main(extra: dict | None = None):
    cands = {**CANDIDATES, **(extra or {})}
    out = {}
    for name, (spec, params) in cands.items():
        out[name] = {"spec": spec, "params": params,
                     "default": score(spec, params, False), "strict": score(spec, params, True)}
        d, s = out[name]["default"], out[name]["strict"]
        print(f"{name:40s} default ev {d['ev_robust']:7.1f} real {d['robust']:7.1f} p10 {d['p10']:7.1f} "
              f"plc {d['placebos_ok']} | strict ev {s['ev_robust']:7.1f} real {s['robust']:7.1f} "
              f"plc {s['placebos_ok']}", flush=True)
    ok = {k: v for k, v in out.items() if v["default"]["placebos_ok"] and v["strict"]["placebos_ok"]}
    ranked = sorted(ok, key=lambda k: (-ok[k]["strict"]["ev_robust"], -ok[k]["default"]["ev_robust"]))
    res = {"results": out, "ranking": ranked}
    p = pathlib.Path("sim/results/final_select.json")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(res, indent=1))
    print("ranking (placebos ok in both modes):", ranked)
    return res


if __name__ == "__main__":
    extra = json.loads(sys.argv[1]) if len(sys.argv) > 1 else None
    main({k: tuple(v) for k, v in extra.items()} if extra else None)
