"""Parameter sweep + overfitting guards for the arena-tap strategy.

  python backtest/sweep.py            # everything below; ~5-10 min; writes backtest/results/

Protocol
  1. PRIMARY (as specified): tune on LAL@SAS only, guard with leave-one-quarter-out (LOQO) and split
     halves, then replay the chosen parameters untouched on ATL@BOS (true out-of-sample) and on every other
     game in data/ that has kalshi_trades.json.
  2. POOLED (more data, less overfit): tune on all games EXCEPT ATL@BOS (leave-one-game-out to measure
     selection bias), then replay on ATL@BOS, which is never used for any choice.
  The final recommendation is the POOLED choice; both are reported.

Decision parameters (what the app needs): chase, $ cap, exit rule (+H/target), filters (min E, min expected
net, points type, game phase, margin, already-moved K). The fair-value model used for decisions is "bm"
(market-anchored Brownian model) because ESPN's post-play win probability is not available live at tap
time; "espn" is reported as a benchmark only.

Uncertainty "worlds" (not chosen; summed in the objective so the choice must work in all of them):
  latency {0.2 s optimized, 0.6 s baseline} x stamp lag {2.0, 2.75 s} x liquidity
  {central: 50% of each post-arrival same-direction fill <= limit within 5 s; pessimistic: 100% but only
  within the first 1 s}.
"""
from __future__ import annotations

import csv
import itertools
import json
import pathlib
import sys
import time

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import engine as E  # noqa: E402

RES = pathlib.Path(__file__).resolve().parent / "results"
TUNE_GAME = "lal-sas-2026-11-27"
HOLDOUT = "atl-bos-2026-11-27"

# ------------------------------------------------------------------ grids
CHASES = [0.25, 0.5, 0.75, 1.0]
CAPS = [200.0, 1000.0, 5000.0]
EXITS = ([E.Exit("taker", H) for H in (10, 20, 40)]
         + [E.Exit("maker", H, tg) for H in (10, 20, 40) for tg in (0.02, 0.03, -0.5, -1.0)]
         + [E.Exit("maker_hold", H, tg) for H in (10, 20, 40) for tg in (0.02, 0.03, -0.5, -1.0)]
         + [E.Exit("hold", 20)])
SETTLE = E.Exit("settle", 0)
LIQ_CENTRAL = ("central(50%,5s)", 0.5, 5.0)
LIQ_PESS = ("pessimistic(100%,1s)", 1.0, 1.0)
WORLDS = [(lat, st, liq) for lat in (0.2, 0.6) for st in (2.0, 2.75) for liq in (LIQ_CENTRAL, LIQ_PESS)]
FILTERS = [E.Filt(min_E=me, min_net=mn, pts=pt, when=wh, margin=mg, K=k)
           for me in (0.0, 0.02, 0.03, 0.04, 0.05, 0.06)
           for mn in (-9.0, 0.0, 0.01)
           for pt in ("all", "fg")
           for wh in ("all", "q1-3", "not_last2", "last6")
           for mg in (99, 10)
           for k in (99.0, 0.5, 0.25)]
CFGS = list(itertools.product(CHASES, CAPS, range(len(EXITS))))
MIN_TRADES = 8          # per game per world, in the training quarters/games


def exit_name(x: E.Exit):
    if x.kind in ("settle", "hold"):
        return x.kind
    if x.kind == "taker":
        return f"taker@H{x.H:g}"
    tg = f"{x.target * 100:g}c" if x.target >= 0 else f"{-x.target:g}xE"
    return f"{x.kind}+{tg}@H{x.H:g}"


def write_csv(path, rows):
    if not rows:
        return
    keys = list(dict.fromkeys(k for r in rows for k in r))
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)


# ------------------------------------------------------------------ tables
def world_tables(game, sim, lat, stamp, share, window, model="bm"):
    """tot[q, cfg, filt] = P&L by quarter; cnt = trade counts."""
    nP = len(game.plays)
    PN, TR = np.zeros((len(CFGS), nP)), np.zeros((len(CFGS), nP))
    for ci, (ch, cap, xi) in enumerate(CFGS):
        ex = E.Exec(stamp_lag=stamp, latency=lat, model=model, chase=ch, share=share, window=window, cap=cap)
        for k in range(nP):
            t = sim.trade(k, ex, EXITS[xi])
            if t and t["C"] > 0:
                PN[ci, k], TR[ci, k] = t["pnl"], 1
    ex0 = E.Exec(stamp_lag=stamp, latency=lat, model=model)
    ctxs = [sim.context(k, ex0) for k in range(nP)]
    M = np.array([[E.passes(pl, ctxs[k], f) for k, pl in enumerate(game.plays)] for f in FILTERS], dtype=float)
    Qh = np.zeros((4, nP))
    for k, pl in enumerate(game.plays):
        Qh[E.quarter(pl) - 1, k] = 1
    tot = np.stack([PN @ (M * Qh[q]).T for q in range(4)]).astype(np.float32)
    cnt = np.stack([TR @ (M * Qh[q]).T for q in range(4)]).astype(np.float32)
    return tot, cnt


def select(tot, cnt, quarters=(0, 1, 2, 3), min_trades=MIN_TRADES):
    """tot/cnt: [world, q, cfg, filt] (already summed over the training games when pooled, with cnt the
    per-game minimum). Objective = sum over worlds and `quarters`."""
    q = list(quarters)
    obj = tot[:, q].sum(axis=(0, 1))
    nmin = cnt[:, q].sum(axis=1).min(axis=0)
    obj = np.where(nmin >= min_trades, obj, -np.inf)
    idx = np.unravel_index(np.argmax(obj), obj.shape)
    return idx, float(obj[idx])


def describe(idx):
    ci, fi = idx
    ch, cap, xi = CFGS[ci]
    return {"chase": ch, "cap": cap, "exit": exit_name(EXITS[xi]), "filter": dict(FILTERS[fi].__dict__)}


def params(idx):
    ci, fi = idx
    ch, cap, xi = CFGS[ci]
    return ch, cap, EXITS[xi], FILTERS[fi]


def run_params(g, s, ch, cap, xt, f, lat=0.2, stamp=2.75, share=0.5, window=5.0, model="bm", anchor="stamp",
               react=0.5, cap_rule=None, inv_cap=None):
    ex = E.Exec(stamp_lag=stamp, latency=lat, model=model, chase=ch, share=share, window=window, cap=cap,
                anchor=anchor, react=react)
    return E.run(g, s, ex, xt, f, cap_rule=cap_rule, inv_cap=inv_cap)


def top_table(tot, cnt, label, n=100):
    obj = tot.sum(axis=(0, 1))
    nmin = cnt.sum(axis=1).min(axis=0)
    obj = np.where(nmin >= MIN_TRADES, obj, -np.inf)
    rows = []
    for r, fl in enumerate(np.argsort(obj, axis=None)[::-1][:n]):
        ci, fi = np.unravel_index(fl, obj.shape)
        d = describe((ci, fi))
        row = {"rank": r + 1, "chase": d["chase"], "cap": d["cap"], "exit": d["exit"],
               **{f"f_{k}": v for k, v in d["filter"].items()}, f"obj_{label}": round(float(obj[ci, fi]), 1)}
        for wi, (lat, st, liq) in enumerate(WORLDS):
            row[f"lat{lat}_stamp{st}_{liq[0]}"] = round(float(tot[wi, :, ci, fi].sum()), 1)
        for q in range(4):
            row[f"q{q + 1}"] = round(float(tot[:, q, ci, fi].sum()), 1)
        rows.append(row)
    return rows


def marginals(tot, cnt):
    obj = tot.sum(axis=(0, 1))
    nmin = cnt.sum(axis=1).min(axis=0)
    obj = np.where(nmin >= MIN_TRADES, obj, -np.inf)
    out = []
    for xi, xt in enumerate(EXITS):
        sel = [ci for ci, c in enumerate(CFGS) if c[2] == xi]
        out.append({"dimension": "exit", "value": exit_name(xt), "best_obj": round(float(obj[sel].max()), 1)})
    for j, name, vals in ((0, "chase", CHASES), (1, "cap", CAPS)):
        for v in vals:
            sel = [ci for ci, c in enumerate(CFGS) if c[j] == v]
            out.append({"dimension": name, "value": v, "best_obj": round(float(obj[sel].max()), 1)})
    for dim in ("min_E", "min_net", "pts", "when", "margin", "K"):
        for v in sorted({getattr(f, dim) for f in FILTERS}, key=str):
            sel = [fi for fi, f in enumerate(FILTERS) if getattr(f, dim) == v]
            out.append({"dimension": f"filter.{dim}", "value": v, "best_obj": round(float(obj[:, sel].max()), 1)})
    return out



# ------------------------------------------------------------------ stage 2 (inventory-aware)
S2_EXITS = [E.Exit("hold", 20)] + [E.Exit("maker_hold", H, tg) for H in (10, 20, 40) for tg in (-1.0, 0.03)] \
    + [E.Exit("taker", 40)]
S2_CHASE = [0.5, 0.75, 1.0]
S2_CAP = [1000.0, 2000.0, 5000.0]
S2_FILT = [E.Filt(), E.Filt(min_E=0.02), E.Filt(pts="fg"), E.Filt(K=0.5), E.Filt(margin=10)]
S2_INV = [1000, 2000, 3000, 5000, None]
S2_RISK_LAMBDA = 0.25    # objective = mean mark P&L - lambda * residual-risk proxy (0.5 $ x |end inventory|)


def risk_stage(games, sims, pool, names):
    rows, agg = [], {}
    for n in names:
        g, s = games[n], sims[n]
        for (lat, st, (ln, sh, w)) in WORLDS:
            for xt in S2_EXITS:
                for ch in S2_CHASE:
                    for cap in S2_CAP:
                        for fi, f in enumerate(S2_FILT):
                            for ic in S2_INV:
                                m, _ = run_params(g, s, ch, cap, xt, f, lat, st, sh, w, inv_cap=ic)
                                key = (exit_name(xt), ch, cap, fi, ic)
                                risk = 0.5 * abs(m["end_inventory_home_eq"]) if xt.kind != "taker" else 0.0
                                agg.setdefault(key, {}).setdefault(n, []).append((m["pnl"], risk, m["n"]))
    pickx = {exit_name(x): x for x in S2_EXITS}
    for key, per in agg.items():
        xn, ch, cap, fi, ic = key
        row = {"exit": xn, "chase": ch, "cap": cap, "filter": json.dumps(S2_FILT[fi].__dict__), "inv_cap": ic}
        for n, v in per.items():
            row[f"mark_{n}"] = round(float(np.mean([a for a, _, _ in v])), 1)
            row[f"risk_{n}"] = round(float(np.mean([b for _, b, _ in v])), 1)
            row[f"nmin_{n}"] = int(min(c for _, _, c in v))
        pm = [row[f"mark_{n}"] for n in pool]
        pr = [row[f"risk_{n}"] for n in pool]
        row["pool_mean_mark"] = round(float(np.mean(pm)), 1)
        row["pool_mean_risk"] = round(float(np.mean(pr)), 1)
        row["pool_obj"] = round(row["pool_mean_mark"] - S2_RISK_LAMBDA * row["pool_mean_risk"], 1)
        row["pool_min_game_mark"] = round(float(min(pm)), 1)
        feasible = all(row[f"nmin_{n}"] >= MIN_TRADES for n in pool)
        row["feasible"] = feasible
        rows.append(row)
    rows.sort(key=lambda r: (not r["feasible"], -r["pool_obj"]))
    b = rows[0]
    # leave-one-game-out inside the pool for the stage-2 choice
    logo = []
    for n in pool:
        rest = [m for m in pool if m != n]
        cand = [r for r in rows if all(r[f"nmin_{m}"] >= MIN_TRADES for m in rest)]
        r = max(cand, key=lambda r: np.mean([r[f"mark_{m}"] - S2_RISK_LAMBDA * r[f"risk_{m}"] for m in rest]))
        logo.append({"held_out": n, "chosen": {k: r[k] for k in ("exit", "chase", "cap", "filter", "inv_cap")},
                     "oos_mark": r[f"mark_{n}"], "oos_risk": r[f"risk_{n}"]})
    fi = next(i for i, f in enumerate(S2_FILT) if json.dumps(f.__dict__) == b["filter"])
    best = {"params": (b["chase"], b["cap"], pickx[b["exit"]], S2_FILT[fi], b["inv_cap"]),
            "chosen": {k: b[k] for k in ("exit", "chase", "cap", "filter", "inv_cap")},
            "objective": f"mean over pool games and 8 worlds of mark P&L - {S2_RISK_LAMBDA} x 0.5$ x |end inventory|",
            "pool_mean_mark": b["pool_mean_mark"], "pool_mean_risk": b["pool_mean_risk"],
            "holdout_mark": b.get(f"mark_{HOLDOUT}"), "holdout_risk": b.get(f"risk_{HOLDOUT}"),
            "logo": logo, "logo_mean_oos_mark": round(float(np.mean([x["oos_mark"] for x in logo])), 1)}
    return rows, best

# ------------------------------------------------------------------ main
def main():
    RES.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    names = sorted(p.name for p in E.DATA.iterdir()
                   if (p / "kalshi_trades.json").exists() and (p / "espn.json").exists())
    tune_g = E.load_game(TUNE_GAME)
    pts_eff = E.fit_bm(tune_g)            # ESPN win-prob of the tuning game only; never Kalshi, never OOS
    games = {n: E.load_game(n) for n in names}
    sims = {n: E.Sim(g, pts_eff) for n, g in games.items()}
    print(f"games={names} pts_eff={pts_eff}")
    print(f"grid: {len(CFGS)} cfgs x {len(FILTERS)} filters x {len(WORLDS)} worlds x {len(names)} games")

    T, C = {}, {}
    for n in names:
        tt = np.zeros((len(WORLDS), 4, len(CFGS), len(FILTERS)), dtype=np.float32)
        cc = np.zeros_like(tt)
        for wi, (lat, st, (ln, sh, w)) in enumerate(WORLDS):
            tt[wi], cc[wi] = world_tables(games[n], sims[n], lat, st, sh, w)
        T[n], C[n] = tt, cc
        print(f"  tables {n} done ({time.time() - t0:.0f}s)", flush=True)

    out = {"pts_eff": pts_eff, "sigma": E.SIGMA, "games": names,
           "worlds": [f"lat{a}_stamp{b}_{c[0]}" for a, b, c in WORLDS],
           "grid": {"cfgs": len(CFGS), "filters": len(FILTERS), "worlds": len(WORLDS)}}

    # ---------------- PRIMARY: tune on LAL@SAS only
    tt, cc = T[TUNE_GAME], C[TUNE_GAME]
    idx, obj = select(tt, cc)
    prim = {"chosen": describe(idx), "in_sample_obj_sum8worlds": round(obj, 1)}
    loqo = []
    for q in range(4):
        tr = [x for x in range(4) if x != q]
        j, o = select(tt, cc, tr, min_trades=MIN_TRADES * 3 // 4)
        loqo.append({"held_out_q": q + 1, "chosen": describe(j), "train_obj_per_quarter": round(o / 3, 1),
                     "oos_obj": round(float(tt[:, q, j[0], j[1]].sum()), 1),
                     "full_sample_choice_on_q": round(float(tt[:, q, idx[0], idx[1]].sum()), 1)})
    prim["loqo"] = loqo
    prim["loqo_oos_sum"] = round(sum(x["oos_obj"] for x in loqo), 1)
    halves = []
    for a, b in (([0, 1], [2, 3]), ([2, 3], [0, 1])):
        j, o = select(tt, cc, a, min_trades=MIN_TRADES // 2)
        halves.append({"train_q": [x + 1 for x in a], "test_q": [x + 1 for x in b], "chosen": describe(j),
                       "train_obj": round(o, 1), "test_obj": round(float(tt[:, b][:, :, j[0], j[1]].sum()), 1)})
    prim["halves"] = halves
    prim["oos_by_game_sum8worlds"] = {n: round(float(T[n][:, :, idx[0], idx[1]].sum()), 1) for n in names if n != TUNE_GAME}
    out["primary_tune_lalsas"] = prim
    write_csv(RES / "top_configs_lalsas.csv", top_table(tt, cc, "lalsas"))
    write_csv(RES / "marginals_lalsas.csv", marginals(tt, cc))
    print("PRIMARY", json.dumps(prim["chosen"]), prim["in_sample_obj_sum8worlds"], prim["oos_by_game_sum8worlds"])

    # ---------------- POOLED: tune on all games except the holdout, leave-one-game-out
    pool = [n for n in names if n != HOLDOUT]

    def pooled(ns):
        return sum(T[n] for n in ns), np.minimum.reduce([C[n] for n in ns])

    pt, pc = pooled(pool)
    pidx, pobj = select(pt, pc)
    logo = []
    for n in pool:
        rest = [m for m in pool if m != n]
        j, o = select(*pooled(rest))
        logo.append({"held_out_game": n, "chosen": describe(j), "train_obj_per_game": round(o / len(rest), 1),
                     "oos_obj": round(float(T[n][:, :, j[0], j[1]].sum()), 1),
                     "pooled_choice_on_game": round(float(T[n][:, :, pidx[0], pidx[1]].sum()), 1)})
    out["pooled"] = {"train_games": pool, "chosen": describe(pidx), "in_sample_obj_sum8worlds": round(pobj, 1),
                     "in_sample_obj_per_game": round(pobj / len(pool), 1), "logo": logo,
                     "logo_oos_per_game": round(sum(x["oos_obj"] for x in logo) / len(logo), 1),
                     "holdout_obj_sum8worlds": round(float(T[HOLDOUT][:, :, pidx[0], pidx[1]].sum()), 1)
                     if HOLDOUT in T else None}
    write_csv(RES / "top_configs_pooled.csv", top_table(pt, pc, "pooled"))
    write_csv(RES / "marginals_pooled.csv", marginals(pt, pc))
    print("POOLED", json.dumps(out["pooled"]["chosen"]), out["pooled"]["holdout_obj_sum8worlds"])

    # ---------------- reports for the recommendation (stage-2 pooled choice)
    # ---------------- STAGE 2: inventory risk. Hold-type exits accumulate a net position; $-capped entries
    # buy many more contracts of the cheap side, so without a cap the book drifts into a huge underdog bet.
    # Re-select exit/chase/cap/filter jointly with an inventory cap, pooled (holdout untouched).
    risk_rows, best2 = risk_stage(games, sims, pool, names)
    write_csv(RES / "risk_sizing.csv", risk_rows)
    ch, cap, xt, f, IC = best2["params"]
    out["stage2_inventory"] = {k: v for k, v in best2.items() if k != "params"}

    def rp(*a, **k):
        return run_params(*a, **{"inv_cap": IC, **k})

    rec = {"model": "bm", "chase": ch, "cap_usd": cap, "inv_cap_contracts": IC, "exit": exit_name(xt),
           "exit_kind": xt.kind, "H": xt.H, "target": xt.target, "filter": dict(f.__dict__), "pts_eff": pts_eff,
           "sigma": E.SIGMA, "stage1_pooled_choice_without_inventory_cap": describe(pidx)}
    out["recommended"] = rec
    LIQS = [("optimistic(100%,10s)", 1.0, 10.0), ("central(50%,5s)", 0.5, 5.0), ("share25%(10s)", 0.25, 10.0),
            ("pessimistic(100%,1s)", 1.0, 1.0), ("first2s(100%)", 1.0, 2.0)]
    rob = []
    for n in names:
        g, s = games[n], sims[n]
        for model in ("bm", "espn"):
            for stamp in (2.0, 2.75, 3.5):
                for lat in (0.2, 0.4, 0.6, 1.0):
                    for (ln, sh, w) in LIQS:
                        m, _ = rp(g, s, ch, cap, xt, f, lat, stamp, sh, w, model=model)
                        rob.append({"game": n, "role": "tune" if n == TUNE_GAME else ("holdout" if n == HOLDOUT else "pool"),
                                    "model": model, "anchor": "stamp", "stamp_lag": stamp, "latency": lat,
                                    "liquidity": ln, **m})
        for react in (0.3, 0.5, 0.8):
            for lat in (0.2, 0.6):
                for (ln, sh, w) in LIQS:
                    m, _ = rp(g, s, ch, cap, xt, f, lat, 2.75, sh, w, anchor="mkt", react=react)
                    rob.append({"game": n, "role": "", "model": "bm", "anchor": f"mkt(react {react}s)",
                                "stamp_lag": None, "latency": lat, "liquidity": ln, **m})
    write_csv(RES / "robustness.csv", rob)

    sizes, exits_tbl, trades_rows = [], [], []
    for n in names:
        g, s = games[n], sims[n]
        for lat in (0.2, 0.6):
            for (ln, sh, w) in LIQS:
                for c in (200.0, 1000.0, 2000.0, 5000.0, "liq"):
                    m, _ = rp(g, s, ch, 5000.0 if c == "liq" else c, xt, f, lat, 2.75, sh, w,
                                      cap_rule="liq" if c == "liq" else None)
                    sizes.append({"game": n, "latency": lat, "liquidity": ln, "cap": c, "inv_cap": IC, **m})
                for ic in [x for x in (1000, 2000, 3000, 5000, 10000, None) if x != IC]:
                    m, _ = rp(g, s, ch, cap, xt, f, lat, 2.75, sh, w, inv_cap=ic)
                    sizes.append({"game": n, "latency": lat, "liquidity": ln, "cap": cap, "inv_cap": ic, **m})
            for xx in EXITS + [SETTLE]:
                m, _ = rp(g, s, ch, cap, xx, f, lat, 2.75, 0.5, 5.0)
                exits_tbl.append({"game": n, "latency": lat, "liquidity": LIQ_CENTRAL[0], "exit": exit_name(xx), **m})
            _, trs = rp(g, s, ch, cap, xt, f, lat, 2.75, 0.5, 5.0)
            for t in trs:
                if t["C"] <= 0:
                    continue
                pl, en = g.plays[t["k"]], t["en"]
                trades_rows.append({"game": n, "latency": lat, "period": pl["period"], "clock": pl["clock"],
                                    "pts": pl["pts"], "side": "home" if pl["s"] == 1 else "away",
                                    "margin0": pl["margin0"], "text": pl["text"][:60],
                                    "E": round(en["ctx"]["E"], 4), "ask_pre": round(en["ctx"]["ask_pre"], 2),
                                    "moved": round(en["ctx"]["moved"], 3), "limit": en["lim"],
                                    "vwap": round(en["vwap"], 4), "contracts": round(t["C"], 1),
                                    "cost": round(t["cost"], 2), "fee_in": en["fee"], "pnl": round(t["pnl"], 2)})
    write_csv(RES / "size_rules.csv", sizes)
    write_csv(RES / "exit_rules.csv", exits_tbl)
    write_csv(RES / "trades_recommended.csv", trades_rows)

    def pick(n, lat, liq, stamp=2.75):
        r = next(x for x in rob if x["game"] == n and x["model"] == "bm" and x["anchor"] == "stamp"
                 and x["stamp_lag"] == stamp and x["latency"] == lat and x["liquidity"] == liq)
        return {k: r[k] for k in ("n", "pnl", "per_trade", "hit", "mdd", "max_abs_inventory", "q1", "q2", "q3", "q4")}

    out["headline"] = {n: {f"lat{lat}_{ln}": pick(n, lat, ln) for lat in (0.2, 0.6) for (ln, _, _) in LIQS}
                       for n in names}
    per_game = {}
    for lat in (0.2, 0.6):
        for (ln, _, _) in LIQS:
            vals = [pick(n, lat, ln)["pnl"] for n in names]
            per_game[f"lat{lat}_{ln}"] = {"mean_$_per_game": round(float(np.mean(vals)), 1),
                                          "min": round(float(min(vals)), 1), "max": round(float(max(vals)), 1),
                                          "holdout": pick(HOLDOUT, lat, ln)["pnl"] if HOLDOUT in names else None}
    out["dollars_per_game"] = per_game
    out["runtime_s"] = round(time.time() - t0, 1)
    (RES / "summary.json").write_text(json.dumps(out, indent=1, default=float))
    print(json.dumps({k: out[k] for k in ("recommended", "dollars_per_game", "runtime_s")}, indent=1, default=float))


if __name__ == "__main__":
    main()
