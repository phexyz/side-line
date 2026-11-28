"""Parameter sweep + overfitting guards for the arena-tap strategy.

  python backtest/sweep.py                  # tune on lal-sas, validate out-of-sample on every other game
  python backtest/sweep.py --tune lal-sas-2026-11-27 --oos atl-bos-2026-11-27

Selection objective (robust by construction): total net P&L summed over 4 "worlds" =
  latency {0.2 s optimized, 0.6 s baseline} x liquidity {share 0.5 of each post-arrival fill within 10 s,
  100% of fills but only within the first 2 s}. Stamp lag fixed at 2.75 s for tuning, varied in robustness.
Parameters chosen: fair-value model, chase, $ cap, exit rule (+H, target), and filters
  (min E, min expected net, points type, game phase, margin, already-moved K, price range).

Guards: leave-one-quarter-out (choose on 3 quarters, score the 4th), split halves (H1->H2, H2->H1),
minimum trade count, and a true out-of-sample replay on games never used for tuning.
Outputs go to backtest/results/.
"""
from __future__ import annotations

import argparse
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

# ------------------------------------------------------------------ grids
MODELS = ["espn", "bm"]
CHASES = [0.25, 0.5, 0.75, 1.0]
CAPS = [200.0, 1000.0, 5000.0]
EXITS = ([E.Exit("taker", H) for H in (5, 10, 20, 40)]
         + [E.Exit("maker", H, tg) for H in (5, 10, 20, 40) for tg in (0.02, 0.03, 0.04, -0.5, -0.75, -1.0)])
SETTLE = E.Exit("settle", 0)
TUNE_LAT = [0.2, 0.6]
TUNE_LIQ = [("share0.5", 0.5, 10.0), ("first2s", 1.0, 2.0)]
FILTERS = [E.Filt(min_E=me, min_net=mn, pts=pt, when=wh, margin=mg, K=k, pmin=pm)
           for me in (0.0, 0.02, 0.03, 0.04, 0.05, 0.06)
           for mn in (-9.0, 0.0, 0.01)
           for pt in ("all", "fg")
           for wh in ("all", "q1-3", "not_last2", "last6")
           for mg in (99, 10)
           for k in (99.0, 0.5, 0.25)
           for pm in (0.05, 0.10)]
CFGS = list(itertools.product(CHASES, CAPS, range(len(EXITS))))   # per model
MIN_TRADES = 8          # per training set (in each world)


def exit_name(x: E.Exit):
    if x.kind == "settle":
        return "settle"
    if x.kind == "taker":
        return f"taker@H{x.H:g}"
    tg = f"{x.target*100:g}c" if x.target >= 0 else f"{-x.target:g}xE"
    return f"maker+{tg}@H{x.H:g}"


def filt_dict(f: E.Filt):
    return dict(f.__dict__)


# ------------------------------------------------------------------ per-play tables
def play_pnl(game, sim, ex: E.Exec, xt: E.Exit):
    pnl = np.zeros(len(game.plays))
    tr = np.zeros(len(game.plays))
    for k in range(len(game.plays)):
        t = sim.trade(k, ex, xt)
        if t and t["C"] > 0:
            pnl[k] = t["pnl"]
            tr[k] = 1
    return pnl, tr


def masks(game, sim, ex: E.Exec):
    M = np.zeros((len(FILTERS), len(game.plays)))
    ctxs = [sim.context(k, ex) for k in range(len(game.plays))]
    for i, f in enumerate(FILTERS):
        for k, pl in enumerate(game.plays):
            M[i, k] = E.passes(pl, ctxs[k], f)
    return M


def quarter_onehot(game):
    Q = np.zeros((4, len(game.plays)))
    for k, pl in enumerate(game.plays):
        Q[E.quarter(pl) - 1, k] = 1
    return Q


def world_tables(game, sim, model, lat, share, window, stamp=2.75):
    """returns tot[q, cfg, filt] (P&L by quarter) and cnt[q, cfg, filt] (trade counts)."""
    nP = len(game.plays)
    PN = np.zeros((len(CFGS), nP))
    TR = np.zeros((len(CFGS), nP))
    for ci, (ch, cap, xi) in enumerate(CFGS):
        ex = E.Exec(stamp_lag=stamp, latency=lat, model=model, chase=ch, share=share, window=window, cap=cap)
        PN[ci], TR[ci] = play_pnl(game, sim, ex, EXITS[xi])
    M = masks(game, sim, E.Exec(stamp_lag=stamp, latency=lat, model=model))
    Qh = quarter_onehot(game)
    tot = np.stack([PN @ (M * Qh[q]).T for q in range(4)]).astype(np.float32)
    cnt = np.stack([TR @ (M * Qh[q]).T for q in range(4)]).astype(np.float32)
    return tot, cnt


# ------------------------------------------------------------------ selection
def select(tot, cnt, quarters, min_trades=MIN_TRADES):
    """tot/cnt: [model, world, q, cfg, filt]. Objective = sum over worlds of P&L in `quarters`.
    Feasible only if every world has >= min_trades trades in those quarters."""
    obj = tot[:, :, quarters].sum(axis=(1, 2))                    # [model, cfg, filt]
    n_min = cnt[:, :, quarters].sum(axis=2).min(axis=1)          # [model, cfg, filt]
    obj = np.where(n_min >= min_trades, obj, -np.inf)
    idx = np.unravel_index(np.argmax(obj), obj.shape)
    return idx, float(obj[idx])


def describe(idx):
    m, ci, fi = idx
    ch, cap, xi = CFGS[ci]
    return {"model": MODELS[m], "chase": ch, "cap": cap, "exit": exit_name(EXITS[xi]), "filter": filt_dict(FILTERS[fi])}


def params_from(idx):
    m, ci, fi = idx
    ch, cap, xi = CFGS[ci]
    return MODELS[m], ch, cap, EXITS[xi], FILTERS[fi]


def evaluate(game, sim, model, ch, cap, xt, f, lat, share, window, stamp=2.75, anchor="stamp", cap_rule=None,
             rest=False, react=0.5):
    ex = E.Exec(stamp_lag=stamp, latency=lat, model=model, chase=ch, share=share, window=window, cap=cap,
                anchor=anchor, rest=rest, react=react)
    return E.run(game, sim, ex, xt, f, cap_rule=cap_rule)


def write_csv(path, rows):
    if not rows:
        return
    keys = list(dict.fromkeys(k for r in rows for k in r))
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tune", default="lal-sas-2026-11-27")
    ap.add_argument("--oos", nargs="*", default=None)
    a = ap.parse_args()
    RES.mkdir(parents=True, exist_ok=True)
    t_start = time.time()

    tune = E.load_game(a.tune)
    pts_eff = E.fit_bm(tune)                        # fit on the tuning game's ESPN win prob only
    sim = E.Sim(tune, pts_eff)
    oos_names = a.oos if a.oos is not None else sorted(
        p.name for p in E.DATA.iterdir()
        if p.name != a.tune and (p / "kalshi_trades.json").exists() and (p / "espn.json").exists())
    print(f"tune={a.tune} plays={len(tune.plays)} fills={len(tune.T)} pts_eff={pts_eff} oos={oos_names}")
    print(f"grid: {len(MODELS)} models x {len(CFGS)} exec/exit cfgs x {len(FILTERS)} filters x "
          f"{len(TUNE_LAT) * len(TUNE_LIQ)} worlds")

    # -------- build tables [model, world, q, cfg, filt]
    worlds = [(lat, ln, sh, w) for lat in TUNE_LAT for (ln, sh, w) in TUNE_LIQ]
    tot = np.zeros((len(MODELS), len(worlds), 4, len(CFGS), len(FILTERS)), dtype=np.float32)
    cnt = np.zeros_like(tot)
    for mi, model in enumerate(MODELS):
        for wi, (lat, ln, sh, w) in enumerate(worlds):
            tot[mi, wi], cnt[mi, wi] = world_tables(tune, sim, model, lat, sh, w)
            print(f"  table {model} lat={lat} {ln} done ({time.time() - t_start:.0f}s)")

    # -------- in-sample best
    allq = [0, 1, 2, 3]
    best_idx, best_obj = select(tot, cnt, allq)
    best = describe(best_idx)
    print("IN-SAMPLE best:", best, "objective (sum of 4 worlds) =", round(best_obj, 1))

    # -------- leave-one-quarter-out
    loqo = []
    for q in allq:
        train = [x for x in allq if x != q]
        idx, obj = select(tot, cnt, train, min_trades=MIN_TRADES * 3 // 4)
        m, ci, fi = idx
        oos = float(tot[m, :, q, ci, fi].sum())
        ins_best_on_q = float(tot[best_idx[0], :, q, best_idx[1], best_idx[2]].sum())
        loqo.append({"held_out_q": q + 1, "chosen": describe(idx), "train_obj_per_q": round(obj / 3, 1),
                     "oos_obj": round(oos, 1), "full_sample_best_on_q": round(ins_best_on_q, 1)})
    halves = []
    for tr_q, te_q in (([0, 1], [2, 3]), ([2, 3], [0, 1])):
        idx, obj = select(tot, cnt, tr_q, min_trades=MIN_TRADES // 2)
        m, ci, fi = idx
        halves.append({"train": [x + 1 for x in tr_q], "test": [x + 1 for x in te_q], "chosen": describe(idx),
                       "train_obj": round(obj, 1), "test_obj": round(float(tot[m, :, te_q, ci, fi].sum()), 1)})

    # -------- stability: how often each choice wins across folds + top-50 list
    obj_all = tot.sum(axis=(1, 2))
    nmin = cnt.sum(axis=2).min(axis=1)
    obj_all = np.where(nmin >= MIN_TRADES, obj_all, -np.inf)
    flat = np.argsort(obj_all, axis=None)[::-1][:200]
    top = []
    for r, fl in enumerate(flat):
        idx = np.unravel_index(fl, obj_all.shape)
        m, ci, fi = idx
        row = {"rank": r + 1, **{k: v for k, v in describe(idx).items() if k != "filter"},
               **{f"f_{k}": v for k, v in filt_dict(FILTERS[fi]).items()}, "obj_4worlds": round(float(obj_all[idx]), 1)}
        for wi, (lat, ln, sh, w) in enumerate(worlds):
            row[f"pnl_lat{lat}_{ln}"] = round(float(tot[m, wi, :, ci, fi].sum()), 1)
            row[f"n_lat{lat}_{ln}"] = int(cnt[m, wi, :, ci, fi].sum())
        for q in allq:
            row[f"q{q + 1}_4worlds"] = round(float(tot[m, :, q, ci, fi].sum()), 1)
        row["n_quarters_positive"] = int(sum(tot[m, :, q, ci, fi].sum() > 0 for q in allq))
        top.append(row)
    write_csv(RES / "top_configs.csv", top)

    # -------- marginal tables: best achievable per exit kind / per filter dimension (shows the shape)
    marg = []
    for xi, xt in enumerate(EXITS):
        sel = [ci for ci, c in enumerate(CFGS) if c[2] == xi]
        sub = obj_all[:, sel, :]
        j = np.unravel_index(np.argmax(sub), sub.shape)
        marg.append({"dimension": "exit", "value": exit_name(xt), "best_obj_4worlds": round(float(sub[j]), 1)})
    for ch in CHASES:
        sel = [ci for ci, c in enumerate(CFGS) if c[0] == ch]
        marg.append({"dimension": "chase", "value": ch, "best_obj_4worlds": round(float(obj_all[:, sel, :].max()), 1)})
    for cap in CAPS:
        sel = [ci for ci, c in enumerate(CFGS) if c[1] == cap]
        marg.append({"dimension": "cap", "value": cap, "best_obj_4worlds": round(float(obj_all[:, sel, :].max()), 1)})
    for mi, model in enumerate(MODELS):
        marg.append({"dimension": "model", "value": model, "best_obj_4worlds": round(float(obj_all[mi].max()), 1)})
    for dim in ("min_E", "min_net", "pts", "when", "margin", "K", "pmin"):
        for v in sorted({getattr(f, dim) for f in FILTERS}, key=str):
            sel = [fi for fi, f in enumerate(FILTERS) if getattr(f, dim) == v]
            marg.append({"dimension": f"filter.{dim}", "value": v,
                         "best_obj_4worlds": round(float(obj_all[:, :, sel].max()), 1)})
    write_csv(RES / "marginals.csv", marg)

    # -------- recommendation = in-sample best of the robust objective (LOQO reports its OOS cost)
    model, ch, cap, xt, f = params_from(best_idx)
    rec = {"model": model, "chase": ch, "cap_usd": cap, "exit": exit_name(xt), "exit_kind": xt.kind, "H": xt.H,
           "target": xt.target, "filter": filt_dict(f), "pts_eff": pts_eff, "sigma": E.SIGMA,
           "stamp_lag_assumed": 2.75}

    # -------- robustness of the recommendation (tuning game + OOS games)
    games = {a.tune: (tune, sim)}
    for n in oos_names:
        g = E.load_game(n)
        games[n] = (g, E.Sim(g, pts_eff))
    LIQS = [("full(100%,10s)", 1.0, 10.0, False), ("share0.5", 0.5, 10.0, False), ("share0.25", 0.25, 10.0, False),
            ("first1s", 1.0, 1.0, False), ("first2s", 1.0, 2.0, False), ("rest-bid", 1.0, 10.0, True)]
    rob = []
    for gname, (g, s) in games.items():
        for stamp in (2.0, 2.75, 3.5):
            for lat in (0.2, 0.4, 0.6, 1.0):
                for (ln, sh, w, rest) in LIQS:
                    m, _ = evaluate(g, s, model, ch, cap, xt, f, lat, sh, w, stamp=stamp, rest=rest)
                    rob.append({"game": gname, "oos": gname != a.tune, "anchor": "stamp", "stamp_lag": stamp,
                                "latency": lat, "liquidity": ln, **m})
        for react in (0.3, 0.5, 0.8):
            for lat in (0.2, 0.6):
                for (ln, sh, w, rest) in LIQS[:5]:
                    m, _ = evaluate(g, s, model, ch, cap, xt, f, lat, sh, w, anchor="mkt", rest=rest, react=react)
                    rob.append({"game": gname, "oos": gname != a.tune, "anchor": f"mkt(react {react}s)",
                                "stamp_lag": None, "latency": lat, "liquidity": ln, **m})
    write_csv(RES / "robustness.csv", rob)

    # -------- size / exit / settle tables for the recommendation, both latencies, all games
    sizes, exits_tbl, trades_rows = [], [], []
    for gname, (g, s) in games.items():
        for lat in (0.2, 0.6):
            for (ln, sh, w, rest) in LIQS[:5]:
                for c in (200.0, 1000.0, 5000.0, "liq"):
                    m, _ = evaluate(g, s, model, ch, 5000.0 if c == "liq" else c, xt, f, lat, sh, w,
                                    cap_rule="liq" if c == "liq" else None)
                    sizes.append({"game": gname, "latency": lat, "liquidity": ln, "cap": c, **m})
            for xx in [E.Exit("taker", H) for H in (5, 10, 20, 40)] + \
                      [E.Exit("maker", H, tg) for H in (10, 20, 40) for tg in (0.02, 0.03, 0.04, -0.5, -1.0)] + [SETTLE]:
                m, _ = evaluate(g, s, model, ch, cap, xx, f, lat, 0.5, 10.0)
                exits_tbl.append({"game": gname, "latency": lat, "liquidity": "share0.5", "exit": exit_name(xx), **m})
            m, trs = evaluate(g, s, model, ch, cap, xt, f, lat, 0.5, 10.0)
            for t in trs:
                pl, en = g.plays[t["k"]], t["en"]
                if t["C"] <= 0:
                    continue
                trades_rows.append({"game": gname, "latency": lat, "period": pl["period"], "clock": pl["clock"],
                                    "pts": pl["pts"], "side": "home" if pl["s"] == 1 else "away",
                                    "margin0": pl["margin0"], "text": pl["text"][:60],
                                    "E": round(en["ctx"]["E"], 4), "ask_pre": round(en["ctx"]["ask_pre"], 2),
                                    "limit": en["lim"], "vwap": round(en["vwap"], 4), "contracts": round(t["C"], 1),
                                    "cost": round(t["cost"], 2), "fee_in": en["fee"], "pnl": round(t["pnl"], 2)})
    write_csv(RES / "size_rules.csv", sizes)
    write_csv(RES / "exit_rules.csv", exits_tbl)
    write_csv(RES / "trades_recommended.csv", trades_rows)

    def pick(game, lat, liq, stamp=2.75):
        r = next(x for x in rob if x["game"] == game and x["anchor"] == "stamp" and x["stamp_lag"] == stamp
                 and x["latency"] == lat and x["liquidity"] == liq)
        return {k: r[k] for k in ("n", "pnl", "per_trade", "hit", "mdd", "q1", "q2", "q3", "q4")}

    headline = {g: {f"lat{lat}_{liq}": pick(g, lat, liq) for lat in (0.2, 0.6)
                    for liq in ("full(100%,10s)", "share0.5", "share0.25", "first2s")} for g in games}
    out = {"tuning_game": a.tune, "oos_games": oos_names, "recommended": rec,
           "in_sample_objective_4worlds": round(best_obj, 1), "loqo": loqo,
           "loqo_oos_total_4worlds": round(sum(x["oos_obj"] for x in loqo), 1),
           "halves": halves, "headline": headline,
           "grid_size": {"models": len(MODELS), "cfgs_per_model": len(CFGS), "filters": len(FILTERS),
                         "worlds": len(worlds)},
           "runtime_s": round(time.time() - t_start, 1)}
    (RES / "summary.json").write_text(json.dumps(out, indent=1, default=float))
    print(json.dumps(out, indent=1, default=float))


if __name__ == "__main__":
    main()
