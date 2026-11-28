"""Calibrate the fair-value model to Kalshi 1-minute mids (data/fv_cache, see fetch_fv.py).

Dataset: one row per (game, minute candle) during play. Game state at the candle close time t is the
last ESPN play with wallclock <= t + LAG (ESPN stamps trail the real event by ~3 s and the market
leads them). Rows within +-15 s of a scoring stamp, with a bid/ask spread > 4c, or with a mid outside
[0.03, 0.97] are dropped. Pregame price = last mid before the first play.

Fits (robust least squares on z = Phi^-1(mid)):  D(T) = sigma*(T+c)^alpha
  USED: sigma, c, k, h, alpha    sqrt-time (alpha=0.5)    no possession (h=0)    logistic link
  ESPN: same functional form fitted to ESPN's winprobability at the same rows (comparison)
Evaluation is leave-games-out (5 folds by game) so the reported errors are out of sample.

Writes the level parameters into model/params.json (keeps the jump parameters written by validate.py).
Then run model/validate.py --write-scale to refit eff_points and regenerate model/jump_table.json.
Usage: python model/calibrate.py [--exclude 26NOV27] [--out path.json]
"""
import bisect
import json
import math
import pathlib
import random
import statistics
import sys
from datetime import datetime

import numpy as np
from scipy.optimize import least_squares
from scipy.stats import norm

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fair_value as FV  # noqa: E402

CACHE = HERE.parent / "data" / "fv_cache"
LAG = 3.0
EXCL = 15.0


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def possession_track(plays, home_id, away_id):
    """Who has the ball after each play: +1 home, -1 away, 0 unknown (heuristic, ~85-90% right)."""
    poss, out = 0, []
    for p in plays:
        ty, tm = p["type"], p["team"]
        side = 1 if tm == home_id else (-1 if tm == away_id else 0)
        tl = ty.lower()
        if "end period" in tl or "end game" in tl:
            poss = 0
        elif "technical" in tl:
            pass
        elif tl.startswith("free throw"):
            # 'Free Throw - 2 of 2': made last FT -> other team; missed last FT -> rebound decides
            try:
                a, b = tl.split("free throw - ")[1].split(" of ")
                last = a.strip() == b.strip()[:1]
            except (IndexError, ValueError):
                last = False
            if last and p["sp"]:
                poss = -side
            else:
                poss = side
        elif "rebound" in tl:
            poss = side
        elif "turnover" in tl or "offensive foul" in tl or "offensive charge" in tl:
            poss = -side
        elif p["shoot"] and p["sp"]:
            poss = -side
        elif p["shoot"]:
            poss = side
        elif "jumpball" in tl or "jump ball" in tl:
            poss = side
        out.append(poss)
    return out


def build_rows():
    idx = json.loads((CACHE / "index.json").read_text())
    rows = []
    for g in idx:
        S = json.loads((CACHE / "espn" / f"summary_{g['id']}.json").read_text())
        C = json.loads((CACHE / "kalshi" / f"candles_{g['ticker']}.json").read_text())
        plays = [p for p in S["plays"] if p["wc"]]
        if len(plays) < 200 or len(C) < 100:
            continue
        wp = dict((a, b) for a, b in S["wp"])
        poss = possession_track(plays, g["home_id"], g["away_id"])
        pt = [ts(p["wc"]) for p in plays]
        order = sorted(range(len(pt)), key=lambda i: pt[i])
        pt_s = [pt[i] for i in order]
        score_t = sorted(ts(p["wc"]) for p in plays if p["sp"])
        tip = pt_s[0]
        mids = [(c[0], (c[1] + c[2]) / 2, c[2] - c[1]) for c in C if c[1] is not None and c[2] is not None
                and c[2] > c[1] > 0]
        pre = [m for m in mids if m[0] <= tip - 60]
        if not pre:
            continue
        p0 = pre[-1][1]
        final_margin = g["home_score"] - g["away_score"]
        last_wp = None
        for t, mid, spr in mids:
            if t < tip + 60 or t > pt_s[-1]:
                continue
            j = bisect.bisect_right(pt_s, t + LAG) - 1
            if j < 0:
                continue
            p = plays[order[j]]
            k = bisect.bisect_left(score_t, t - EXCL)
            if k < len(score_t) and score_t[k] <= t + EXCL:
                continue
            if spr > 0.04 or not (0.03 <= mid <= 0.97):
                continue
            if p["type"].lower().startswith("end"):
                continue
            secs = FV.parse_clock(p["clk"])
            rows.append({"game": g["ticker"], "t": t, "mid": mid, "spread": spr, "p0": p0,
                         "margin": (p["hs"] or 0) - (p["as"] or 0), "period": p["per"], "secs": secs,
                         "T": FV.seconds_left_total(p["per"], secs), "poss": poss[order[j]],
                         "espn": wp.get(p["id"]), "final": final_margin})
    return rows


NAMES = ["sigma", "c", "k", "h", "alpha"]


def model_z(theta, R, use_h=True, free_alpha=True):
    sigma, c, k, h, alpha = theta
    if not use_h:
        h = 0.0
    if not free_alpha:
        alpha = 0.5
    D = sigma * (R["T"] + c) ** alpha
    D0 = sigma * (2880 + c) ** alpha
    mu0 = R["z0"] * D0
    frac = np.where(R["period"] <= 4, R["T"] / 2880.0, 0.0)
    return (R["margin"] + h * R["poss"] + k * mu0 * frac) / D


def to_arr(rows, target="mid"):
    R = {k: np.array([r[k] for r in rows], dtype=float) for k in ("T", "margin", "poss", "period", "mid")}
    R["z0"] = norm.ppf(np.clip([r["p0"] for r in rows], 0.02, 0.98))
    y = np.array([r[target] for r in rows], dtype=float)
    R["y"] = np.clip(y, 0.01, 0.99)
    return R


def fit(R, link="probit", use_h=True, free_alpha=True):
    if link == "probit":
        yz = norm.ppf(R["y"])
    else:  # logistic link: P = 1/(1+exp(-1.702 z))
        yz = np.log(R["y"] / (1 - R["y"])) / 1.702
    f = lambda th: model_z(th, R, use_h, free_alpha) - yz  # noqa: E731
    r = least_squares(f, x0=[0.23, 30.0, 1.0, 0.5, 0.5],
                      bounds=([0.01, 0.0, 0.0, -3.0, 0.2], [5.0, 3000.0, 3.0, 3.0, 1.0]),
                      loss="soft_l1", f_scale=0.3)
    th = r.x.copy()
    if not use_h:
        th[3] = 0.0
    if not free_alpha:
        th[4] = 0.5
    return th


def predict(th, R, link="probit", use_h=True, free_alpha=True):
    z = model_z(th, R, use_h, free_alpha)
    return norm.cdf(z) if link == "probit" else 1 / (1 + np.exp(-1.702 * z))


def metrics(pred, y):
    e = pred - y
    return {"mae_c": round(float(np.mean(np.abs(e))) * 100, 2), "rmse_c": round(float(np.sqrt(np.mean(e ** 2))) * 100, 2),
            "bias_c": round(float(np.mean(e)) * 100, 2), "median_ae_c": round(float(np.median(np.abs(e))) * 100, 2)}


def cv(rows, folds=5, **kw):
    games = sorted({r["game"] for r in rows})
    random.Random(7).shuffle(games)
    preds, ys = [], []
    for f in range(folds):
        test = set(games[f::folds])
        tr = [r for r in rows if r["game"] not in test]
        te = [r for r in rows if r["game"] in test]
        th = fit(to_arr(tr), **kw)
        Rt = to_arr(te)
        preds.append(predict(th, Rt, **kw))
        ys.append(Rt["y"])
    return metrics(np.concatenate(preds), np.concatenate(ys))


def bucket_report(th, R):
    """Calibration of the model vs market by time remaining."""
    out = []
    pred = predict(th, R)
    for lo, hi in [(2160, 2880), (1440, 2160), (720, 1440), (300, 720), (120, 300), (0, 120)]:
        m = (R["T"] > lo) & (R["T"] <= hi) & (R["period"] <= 4)
        if m.sum() < 20:
            continue
        out.append({"T_range_s": f"{lo}-{hi}", "n": int(m.sum()), **metrics(pred[m], R["y"][m])})
    return out


def main():
    # --exclude TAG drops games whose ticker contains TAG (e.g. 26NOV27 = the tick-data validation games);
    # --out FILE writes there instead of model/params.json
    args = sys.argv[1:]
    excl = args[args.index("--exclude") + 1] if "--exclude" in args else None
    out = pathlib.Path(args[args.index("--out") + 1]) if "--out" in args else HERE / "params.json"
    rows = [r for r in build_rows() if not excl or excl not in r["game"]]
    games = sorted({r["game"] for r in rows})
    print(f"rows={len(rows)} games={len(games)}")
    R = to_arr(rows)
    res = {"n_rows": len(rows), "n_games": len(games), "games": games, "excluded": excl}
    V = {"probit_free_alpha (USED)": {}, "probit_sqrt_time": {"free_alpha": False},
         "probit_no_possession": {"use_h": False}, "logit_free_alpha": {"link": "logit"}}
    res["fit_full_sample"], res["in_sample"], res["cv_5fold_by_game"] = {}, {}, {}
    for name, kw in V.items():
        th = fit(R, **kw)
        res["fit_full_sample"][name] = dict(zip(NAMES, map(float, th)))
        res["in_sample"][name] = metrics(predict(th, R, **kw), R["y"])
        res["cv_5fold_by_game"][name] = cv(rows, **kw)
    thA = fit(R)
    D = lambda T: thA[0] * (T + thA[1]) ** thA[4]  # noqa: E731
    res["implied_margin_sd_points"] = {f"{m}min_left": round(float(D(m * 60)), 2) for m in (48, 36, 24, 12, 6, 2, 1)}
    res["by_time_left"] = bucket_report(thA, R)
    # ESPN win probability vs Kalshi mid at the same rows
    er = [r for r in rows if r["espn"] is not None]
    e = np.array([r["espn"] for r in er])
    y = np.array([r["mid"] for r in er])
    res["espn_vs_kalshi"] = {"n": len(er), **metrics(e, y), "corr": round(float(np.corrcoef(e, y)[0, 1]), 4)}
    Re = to_arr(er, "espn")
    thE = fit(Re)
    res["fit_to_espn"] = dict(zip(NAMES, map(float, thE)))
    res["fit_to_espn_sqrt_time"] = dict(zip(NAMES, map(float, fit(Re, free_alpha=False))))
    # possession heuristic sanity: share of rows with known possession
    res["poss_known_share"] = round(float(np.mean(R["poss"] != 0)), 3)
    # simple outcome check: Brier of market vs model on final result (row-level, correlated!)
    won = np.array([1.0 if r["final"] > 0 else 0.0 for r in rows])
    res["brier_rowlevel"] = {"kalshi_mid": round(float(np.mean((R["y"] - won) ** 2)), 4),
                             "model": round(float(np.mean((predict(thA, R) - won) ** 2)), 4)}
    print(json.dumps(res, indent=1))
    params = dict(zip(NAMES, map(float, thA)))
    pf = out
    src = HERE / "params.json"
    old = json.loads(src.read_text()) if src.exists() else {}
    old.update({"params": {**old.get("params", {}), **params}, "calibration": res})
    pf.write_text(json.dumps(old, indent=1))


if __name__ == "__main__":
    main()
