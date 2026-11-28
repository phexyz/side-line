"""Grid search over strategy Params on the closed-loop simulator (train/validation split by game)."""
from __future__ import annotations

import itertools
import json
import sys
from concurrent.futures import ProcessPoolExecutor

from sim.runner import evaluate
from sim.strategy_ref import Params

TRAIN = ["lal-sas-2026-11-27", "mem-min-2026-11-27", "dal-phx-2026-11-27"]
VALID = ["atl-bos-2026-11-27", "nop-lac-2026-11-27"]


def _eval(kw):
    p = Params(**kw)
    tr = evaluate(p, TRAIN, "optimized", range(4))
    va = evaluate(p, VALID, "optimized", range(4))
    return {"params": kw, "train": tr["mean_pnl_per_game"], "valid": va["mean_pnl_per_game"],
            "train_p10": tr["p10_pnl_per_game"], "valid_p10": va["p10_pnl_per_game"],
            "entries": (tr["mean_entries"] + va["mean_entries"]) / 2,
            "rov_train": tr["return_on_volume"], "rov_valid": va["return_on_volume"]}


GRID = dict(
    exit=["maker_taker", "hold"],
    target_frac=[0.5, 1.0],
    H=[12.0, 30.0, 90.0],
    min_move=[0.0, 0.02, 0.04],
    trade_ft=[False, True],
    chase=[0.3, 0.6, 1.0],
    min_edge=[0.01, 0.02],
)

if __name__ == "__main__":
    keys = list(GRID)
    combos = [dict(zip(keys, v)) for v in itertools.product(*GRID.values())]
    combos = [c for c in combos if not (c["exit"] == "hold" and (c["target_frac"] != 0.5 or c["H"] != 12.0))]
    with ProcessPoolExecutor() as pool:
        res = list(pool.map(_eval, combos, chunksize=4))
    res.sort(key=lambda r: -(r["train"]))
    out = sys.argv[1] if len(sys.argv) > 1 else "sim/results/sweep1.json"
    import pathlib
    pathlib.Path(out).parent.mkdir(parents=True, exist_ok=True)
    pathlib.Path(out).write_text(json.dumps(res, indent=1))
    print(len(res), "configs")
    for r in res[:12]:
        print(f"train ${r['train']:7.1f} valid ${r['valid']:7.1f} | entries {r['entries']:.0f} | {r['params']}")
    best_v = max(res, key=lambda r: r["valid"])
    print("best on valid:", best_v)
