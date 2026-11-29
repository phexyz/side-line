"""How big can a tap be? Sweep the per-tap $ cap (position cap scaled with it) and measure expected
value, the dollars that actually FILL per traded play, and the biggest single play — in default and
strict simulator modes. Writes sim/results/size_sweep.json."""
from __future__ import annotations

import json
import pathlib

import numpy as np

import sim.runner as R
from sim.evaluate import ALL, CHAMPION, TRAIN, VALID
from sim.variants.final import FinalStrategy, Params, PILOT

CAPS = [250, 500, 1000, 2000, 3000, 5000, 10000, 25000]


def play_buys(fills, gap=8.0):
    """Group our BUY fills into plays (fills closer than `gap` s belong to the same tap) -> $ per play."""
    buys = sorted((f["t"], f["qty"] * f["price"]) for f in fills if f["action"] == "buy")
    out, cur, last = [], 0.0, None
    for t, usd in buys:
        if last is not None and t - last > gap:
            out.append(cur)
            cur = 0.0
        cur += usd
        last = t
    if cur:
        out.append(cur)
    return out


def run(cap, strict, seeds=range(6)):
    R.STRICT = strict
    # same base as the evaluation harness (CHAMPION defaults) + the deployed pilot overrides
    kw = {**CHAMPION, **PILOT, "cap_usd": cap, "max_exposure_usd": 3 * cap, "inv_cap": 2 * cap}
    p = Params(**{k: v for k, v in kw.items() if k in Params.__dataclass_fields__})
    evs, per_play, tr, va = [], [], [], []
    for g in ALL:
        for s in seeds:
            r = R.run_one(g, p, "optimized", s, 0.5, 3.0, FinalStrategy, keep_log=True)
            evs.append(r["ev"])
            (tr if g in TRAIN else va).append(r["ev"])
            per_play += play_buys(r["fills"])
    R.STRICT = False
    pp = np.array(per_play) if per_play else np.zeros(1)
    return {"cap": cap, "mode": "strict" if strict else "default",
            "ev_mean": round(float(np.mean(evs)), 1),
            "ev_robust": round(min(float(np.mean(tr)), float(np.mean(va))), 1),
            "filled_usd_per_play_median": round(float(np.median(pp)), 0),
            "filled_usd_per_play_p90": round(float(np.percentile(pp, 90)), 0),
            "filled_usd_max_play": round(float(pp.max()), 0),
            "share_of_plays_hitting_cap": round(float(np.mean(pp >= 0.95 * cap)), 3)}


if __name__ == "__main__":
    rows = [run(c, st) for st in (False, True) for c in CAPS]
    pathlib.Path("sim/results").mkdir(exist_ok=True)
    pathlib.Path("sim/results/size_sweep.json").write_text(json.dumps(rows, indent=1))
    for r in rows:
        print(f"{r['mode']:7s} cap ${r['cap']:>6,} | EV mean ${r['ev_mean']:7.1f} robust ${r['ev_robust']:7.1f} | "
              f"filled/play median ${r['filled_usd_per_play_median']:>6,.0f} p90 ${r['filled_usd_per_play_p90']:>7,.0f} "
              f"max ${r['filled_usd_max_play']:>7,.0f} | plays at cap {100*r['share_of_plays_hitting_cap']:.0f}%")
