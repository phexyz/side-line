"""Validate predicted jumps against realized Kalshi moves after every score (tick data games).

For each scoring play (ESPN wallclock t0) in data/<game>/ with kalshi_trades.json:
  before   = median home-win fill price in [t0-60, t0-8]   (clipped to start 3 s after the previous score)
  after    = median fill price in [t0+20, t0+60]            (clipped to end 1 s before the next score;
             fallback [t0+8, next-1])
  realized = after - before                                  (home-win dollars)
  predicted= fair_value.expected_price_after(before, ...)    using pts, period, clock, FT flip info
  espn     = ESPN home-win-probability change on the play (benchmark)

Reports correlation, MAE, bias (mean predicted - realized) and the OLS slope realized~predicted, overall
and leave-one-game-out for the fitted eff_points (market reaction per score type, in points). Usage: python model/validate.py [--write-scale] [--tag NAME]   (env FV_PARAMS=alt params.json)
"""
import json
import math
import pathlib
import statistics
import sys
from datetime import datetime
from statistics import NormalDist

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fair_value as FV  # noqa: E402

DATA = HERE.parent / "data"
N = NormalDist()
GAMES = sorted(p.name for p in DATA.iterdir() if (p / "kalshi_trades.json").exists() and (p / "espn.json").exists())


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def load(game):
    D = DATA / game
    e = json.loads((D / "espn.json").read_text())
    comp = e["header"]["competitions"][0]["competitors"]
    home = next(c for c in comp if c["homeAway"] == "home")
    home_id = home["team"]["id"]
    wp = {w["playId"]: w["homeWinPercentage"] for w in e["winprobability"]}
    plays, prev = [], None
    for p in e["plays"]:
        cur = wp.get(p["id"], prev)
        if p.get("scoringPlay") and p.get("wallclock") and p.get("scoreValue", 0) > 0:
            ty = p.get("type", {}).get("text", "")
            tl = ty.lower()
            flip = 1.0
            if tl.startswith("free throw"):
                try:
                    a, b = tl.split("free throw - ")[1].split(" of ")
                    flip = 1.0 if a.strip() == b.strip()[:1] else 0.0
                except (IndexError, ValueError):
                    flip = 0.5
            if "technical" in tl:
                flip = 0.0
            hs = (p.get("team") or {}).get("id") == home_id
            plays.append({"t0": ts(p["wallclock"]), "home": hs, "pts": p["scoreValue"], "period": p["period"]["number"],
                          "secs": FV.parse_clock(p["clock"]["displayValue"]), "flip": flip, "type": ty,
                          "margin_after": p["homeScore"] - p["awayScore"],
                          "dwp": None if prev is None or cur is None else cur - prev})
        prev = cur
    k = json.loads((D / "kalshi_trades.json").read_text())
    fills = []
    for tk, trades in k.items():
        is_home = tk.rsplit("-", 1)[1] == tk.rsplit("-", 1)[0][-3:]
        for t in trades:
            y = float(t["yes_price_dollars"])
            fills.append((ts(t["created_time"]), y if is_home else 1 - y))
    fills.sort()
    return plays, fills


def med(fills, times, lo, hi):
    import bisect
    a, b = bisect.bisect_left(times, lo), bisect.bisect_right(times, hi)
    xs = [f[1] for f in fills[a:b]]
    return statistics.median(xs) if len(xs) >= 3 else None


LIVE = (-12, -4)      # "price at the tap": median fill shortly before the real event (~t0-3 s)


def events(game, params=None, ft_default=False, mode="empirical", pre="spec"):
    """pre='spec': before = median [t0-60, t0-8] (task definition); pre='live': median [t0-12, t0-4]."""
    p = dict(FV.PARAMS, **(params or {}))
    plays, fills = load(game)
    times = [f[0] for f in fills]
    allt = [q["t0"] for q in plays]
    out = []
    for i, q in enumerate(plays):
        t0 = q["t0"]
        prv = max([t for t in allt[:i] if t < t0 - 0.5], default=-1e18)
        nxt = min([t for t in allt[i + 1:] if t > t0 + 0.5], default=1e18)
        if pre == "spec":
            before = med(fills, times, max(t0 - 60, prv + 3), t0 - 8)
        else:
            before = med(fills, times, max(t0 + LIVE[0], prv + 3), t0 + LIVE[1])
        after = med(fills, times, t0 + 20, min(t0 + 60, nxt - 1))
        if after is None:
            after = med(fills, times, t0 + 8, min(t0 + 60, nxt - 1))
        if before is None or after is None or not (0.03 < before < 0.97):
            continue
        flip = None if ft_default else q["flip"]
        fair, jump = FV.expected_price_after(before, q["home"], q["pts"], q["period"], q["secs"],
                                             poss_flip=flip, mode=mode, p=p)
        T = FV.seconds_left_total(q["period"], q["secs"])
        sgn = 1 if q["home"] else -1
        a = min(0.99, max(0.01, after))
        eff = sgn * (N.inv_cdf(a) - N.inv_cdf(before)) * FV._D(T, p)   # realized move in market points
        out.append({"game": game, "t0": t0, "home": q["home"], "pts": q["pts"], "period": q["period"], "secs": q["secs"],
                    "T": T, "type": q["type"], "before": before, "after": after, "realized": after - before,
                    "pred": jump, "espn": q["dwp"], "eff": eff})
    return out


def fit_eff(evs, late_T=360.0):
    """Median realized market-points per score type, and the late-game shrink factor (pooled 2s+3s)."""
    eff = {}
    for k in (1, 2, 3):
        xs = [e["eff"] for e in evs if e["pts"] == k and (e["T"] >= late_T and e["period"] <= 4)]
        eff[str(k)] = round(statistics.median(xs), 3) if xs else float(k)
    ratios = [e["eff"] / eff[str(e["pts"])] for e in evs if e["pts"] >= 2 and (e["T"] < late_T or e["period"] > 4)]
    late = round(min(1.2, max(0.5, statistics.median(ratios))), 3) if len(ratios) >= 5 else 0.8
    return {"eff_points": eff, "late_factor": late}


def stats(pred, real):
    n = len(pred)
    if n < 3:
        return {"n": n}
    mp, mr = statistics.mean(pred), statistics.mean(real)
    cov = sum((a - mp) * (b - mr) for a, b in zip(pred, real))
    vp = sum((a - mp) ** 2 for a in pred)
    vr = sum((b - mr) ** 2 for b in real)
    slope0 = sum(a * b for a, b in zip(pred, real)) / sum(a * a for a in pred)
    # scorer view: sign by the predicted direction, so + bias = model over-predicts the jump size
    sg = [1 if a >= 0 else -1 for a in pred]
    ps, rs = [g * a for g, a in zip(sg, pred)], [g * b for g, b in zip(sg, real)]
    mps, mrs = statistics.mean(ps), statistics.mean(rs)
    cs = sum((a - mps) * (b - mrs) for a, b in zip(ps, rs))
    vs = math.sqrt(sum((a - mps) ** 2 for a in ps) * sum((b - mrs) ** 2 for b in rs)) or 1.0
    return {"n": n, "corr": round(cov / math.sqrt(vp * vr), 3),
            "corr_jump_size_scorer_view": round(cs / vs, 3),
            "bias_scorer_view_c": round((mps - mrs) * 100, 2),
            "mae_c": round(statistics.mean(abs(a - b) for a, b in zip(pred, real)) * 100, 2),
            "median_ae_c": round(statistics.median(abs(a - b) for a, b in zip(pred, real)) * 100, 2),
            "bias_home_dollars_c": round((mp - mr) * 100, 2),
            "mean_abs_pred_c": round(statistics.mean(abs(a) for a in pred) * 100, 2),
            "mean_abs_real_c": round(statistics.mean(abs(b) for b in real) * 100, 2),
            "slope_real_on_pred_thru_0": round(slope0, 3),
            "sign_hit": round(sum((a > 0) == (b > 0) for a, b in zip(pred, real) if abs(b) > 0.005)
                              / max(1, sum(abs(b) > 0.005 for b in real)), 3)}


def scorer_view(evs, key):
    """Signed so + = good for the scorer (jumps of home and away scores pool cleanly)."""
    return [(e[key] if e["home"] else -e[key]) for e in evs if e[key] is not None]


def block(E, key="pred"):
    out = {"all": stats([e[key] for e in E], [e["realized"] for e in E])}
    out["by_points"] = {str(k): stats([e[key] for e in E if e["pts"] == k], [e["realized"] for e in E if e["pts"] == k])
                        for k in (1, 2, 3)}
    for lo, hi, nm in [(1440, 9e9, "1st half"), (360, 1440, "2nd half >6min"), (0, 360, "last 6 min + OT")]:
        sub = [e for e in E if (lo <= e["T"] < hi and e["period"] <= 4) or (nm.endswith("OT") and e["period"] > 4)]
        out.setdefault("by_time", {})[nm] = stats([e[key] for e in sub], [e["realized"] for e in sub])
    return out


def main():
    write = "--write-scale" in sys.argv
    res = {"games": GAMES, "level_params": {k: FV.PARAMS[k] for k in ("sigma", "c", "alpha", "k", "h")},
           "definitions": {"realized": "median fill [t0+20,t0+60] - before", "spec_before": "median fill [t0-60,t0-8]",
                           "live_before": f"median fill [t0{LIVE[0]},t0{LIVE[1]}] (price at the tap)"}}
    for pre in ("live", "spec"):
        # 1) fit eff points on all games (reported) and leave-one-game-out (validated)
        base = {g: events(g, mode="structural", pre=pre) for g in GAMES}   # eff does not depend on mode
        allE = [e for g in GAMES for e in base[g]]
        full = fit_eff(allE)
        loo = []
        for g in GAMES:
            prm = fit_eff([e for e in allE if e["game"] != g])
            loo += events(g, params=prm, mode="empirical", pre=pre)
        R = {"fitted_eff_all_games": full,
             "empirical_LOO": block(loo),
             "empirical_in_sample": block([e for g in GAMES for e in events(g, params=full, pre=pre)]),
             "structural_level_model_only": block(allE),
             "espn_dwp_benchmark": stats([e["espn"] for e in allE if e["espn"] is not None],
                                         [e["realized"] for e in allE if e["espn"] is not None]),
             "by_game_empirical_LOO": {g: stats([e["pred"] for e in loo if e["game"] == g],
                                                [e["realized"] for e in loo if e["game"] == g]) for g in GAMES},
             "eff_points_by_game": {g: fit_eff([e for e in allE if e["game"] == g])["eff_points"] for g in GAMES}}
        lal = [e for e in loo if e["game"] == "lal-sas-2026-11-27"]
        R["lal_sas_empirical_LOO"] = stats([e["pred"] for e in lal], [e["realized"] for e in lal])
        lal_s = [e for e in allE if e["game"] == "lal-sas-2026-11-27"]
        R["lal_sas_structural"] = stats([e["pred"] for e in lal_s], [e["realized"] for e in lal_s])
        R["lal_sas_espn"] = stats([e["espn"] for e in lal_s if e["espn"] is not None],
                                  [e["realized"] for e in lal_s if e["espn"] is not None])
        res[pre] = R
        if pre == "live":
            E_out, live_full = loo, full
    print(json.dumps(res, indent=1))
    if "--tag" in sys.argv:   # robustness runs (e.g. FV_PARAMS=holdout.json) don't touch the main outputs
        tag = sys.argv[sys.argv.index("--tag") + 1]
        (HERE / f"validation_{tag}.json").write_text(json.dumps(res, indent=1))
        return
    (HERE / "validation.json").write_text(json.dumps(res, indent=1))
    with open(HERE / "validation_events.csv", "w") as f:
        f.write("game,t0,home_scored,pts,period,secs,type,before_live,after,realized,pred_empirical_loo,espn_dwp,eff_points\n")
        for e in E_out:
            f.write(f'{e["game"]},{e["t0"]:.0f},{int(e["home"])},{e["pts"]},{e["period"]},{e["secs"]},'
                    f'"{e["type"]}",{e["before"]:.4f},{e["after"]:.4f},{e["realized"]:.4f},{e["pred"]:.4f},'
                    f'{"" if e["espn"] is None else round(e["espn"], 4)},{e["eff"]:.3f}\n')
    if write:
        pf = HERE / "params.json"
        d = json.loads(pf.read_text())
        d["params"].update(live_full)
        d["validation_summary"] = {pre: {k: res[pre][k] for k in ("fitted_eff_all_games",)} for pre in ("live", "spec")}
        pf.write_text(json.dumps(d, indent=1))
        FV.PARAMS.update(live_full)
        FV.jump_table(str(HERE / "jump_table.json"))
        print("wrote params.json eff_points/late_factor and jump_table.json:", live_full)


if __name__ == "__main__":
    main()
