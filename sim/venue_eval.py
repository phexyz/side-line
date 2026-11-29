"""Score the deployed strategy on each venue's real tape (same simulated human, same games).
    python -m sim.venue_eval   -> sim/results/venue_eval.json"""
from __future__ import annotations

import json
import pathlib

import numpy as np

import sim.runner as R
import sim.venues as V
from sim.evaluate import ALL, CHAMPION
from sim.variants.final import FinalStrategy, Params, PILOT


def params(cap):
    kw = {**CHAMPION, **PILOT, "cap_usd": cap, "max_exposure_usd": 3 * cap, "inv_cap": 2 * cap}
    return Params(**{k: v for k, v in kw.items() if k in Params.__dataclass_fields__})


def score(prefix, cap, strict, profile="optimized", seeds=range(6)):
    R.STRICT = strict
    p = params(cap)
    per = {}
    for g in ALL:
        name = f"{prefix}{g}"
        per[g] = float(np.mean([R.run_one(name, p, profile, s, 0.5, 3.0, FinalStrategy)["ev"] for s in seeds]))
    R.STRICT = False
    return {"mean": round(float(np.mean(list(per.values()))), 1), "min_game": round(min(per.values()), 1),
            "per_game": {k: round(v, 1) for k, v in per.items()}}


if __name__ == "__main__":
    out = []
    for lag in (1.0, 2.0, 3.0):
        V.POLY_LAG = lag
        R._GAME_CACHE.clear()
        for venue, prefix in (("kalshi", ""), ("polymarket", "poly:")):
            if venue == "kalshi" and lag != 2.0:
                continue
            for cap in (1000, 5000):
                for strict in (False, True):
                    row = {"venue": venue, "poly_lag": lag if venue == "polymarket" else None, "cap": cap,
                           "mode": "strict" if strict else "default", **score(prefix, cap, strict)}
                    if cap == 1000:
                        row["placebo_wrongteam"] = score(prefix, cap, strict, "placebo_wrongteam", range(3))["mean"]
                        row["placebo_late10"] = score(prefix, cap, strict, "placebo_late10", range(3))["mean"]
                    out.append(row)
                    print({k: v for k, v in row.items() if k != "per_game"}, flush=True)
    pathlib.Path("sim/results/venue_eval.json").write_text(json.dumps(out, indent=1))
