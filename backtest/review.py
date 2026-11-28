"""Adversarial review of the backtest (see backtest/REVIEW.md). Paper only; reads local data, places nothing.

  python backtest/review.py   -> backtest/results/review.json (+ prints)

Runs the recommended parameters from results/summary.json and attacks them:
  A  reproduce headline numbers
  B  direction labels (ESPN team vs score deltas; Kalshi home contract vs settlement)
  C  fill re-use across plays (entry of one play vs maker exit / entry of another)
  D  where entry liquidity comes from: seconds after arrival; before vs after the first market reaction
  E  causal timing: the 'stamp' anchor can put the tap seconds before the real event. 'hybrid' anchor
     forbids arriving more than R_MAX before the market's first reaction (fastest bots cannot react
     faster than ~0.3 s, so the event is at most ~R_MAX before that reaction).
  F  mark horizon: hold P&L marked at +10 s vs +30/+60/+120/+300 s (post-event drift / mean reversion)
  G  share of the post-arrival same-direction volume we assume we take
  H  concentration: top trades, Q4, per-game
  I  bootstrap over games (game = unit) for the corrected central number
"""
from __future__ import annotations

import json
import pathlib
import random
import statistics
import sys

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import engine as E  # noqa: E402

RES = pathlib.Path(__file__).resolve().parent / "results"
S = json.loads((RES / "summary.json").read_text())
R = S["recommended"]
PTS_EFF = {int(k): v for k, v in R["pts_eff"].items()}
XT = E.Exit(R["exit_kind"], R["H"], R["target"])
F = E.Filt(**R["filter"])
IC = R["inv_cap_contracts"]
NAMES = S["games"]
OUT = {}


def ex(lat=0.2, stamp=2.75, share=0.5, window=5.0, anchor="stamp", react=0.5, **kw):
    return E.Exec(stamp_lag=stamp, latency=lat, model="bm", chase=R["chase"], share=share, window=window,
                  cap=R["cap_usd"], anchor=anchor, react=react, **kw)


games = {n: E.load_game(n) for n in NAMES}
sims = {n: E.Sim(g, PTS_EFF) for n, g in games.items()}


def run(n, e, xt=XT, f=F, ic=IC):
    return E.run(games[n], sims[n], e, xt, f, inv_cap=ic)


def mean_pnl(e, xt=XT, f=F, ic=IC):
    v = {n: run(n, e, xt, f, ic)[0]["pnl"] for n in NAMES}
    return round(float(np.mean(list(v.values()))), 1), {k[:7]: round(x) for k, x in v.items()}


# ---------------------------------------------------------------- A reproduce
A = {}
for lat in (0.2, 0.6):
    A[f"lat{lat}_central"] = mean_pnl(ex(lat))
    A[f"lat{lat}_pess1s"] = mean_pnl(ex(lat, share=1.0, window=1.0))
OUT["A_reproduce"] = A

# ---------------------------------------------------------------- B direction labels
B = {}
for n, g in games.items():
    bad = 0
    prev = (0, 0)
    import json as _j
    e = _j.loads((E.DATA / n / "espn.json").read_text())
    hid = next(c for c in e["header"]["competitions"][0]["competitors"] if c["homeAway"] == "home")["team"]["id"]
    for p in e["plays"]:
        if p.get("scoringPlay") and p.get("team"):
            dh, da = p["homeScore"] - prev[0], p["awayScore"] - prev[1]
            s = 1 if p["team"]["id"] == hid else -1
            if (s == 1 and not (dh > 0 and da == 0)) or (s == -1 and not (da > 0 and dh == 0)):
                bad += 1
        if "homeScore" in p:
            prev = (p["homeScore"], p["awayScore"])
    last = float(g.P[-1])
    B[n] = {"espn_team_vs_score_mismatch": bad, "home_won": g.home_won, "last_home_price": last,
            "consistent": (last > 0.5) == g.home_won}
OUT["B_direction"] = B

# ---------------------------------------------------------------- C/D/G per-trade forensics (central, 0.2 s)


def forensics(n, e):
    g, sim = games[n], sims[n]
    _, trades = run(n, e)
    entry_use, exit_use = {}, {}
    tbins = {"0-1s": 0.0, "1-2s": 0.0, "2-5s": 0.0, "5s+": 0.0}
    pre_react = post_react = 0.0
    share_rows = []
    for t in trades:
        if t["C"] <= 0:
            continue
        k, en = t["k"], t["en"]
        pl = g.plays[k]
        s = pl["s"]
        for j in en["used"]:
            entry_use.setdefault(j, []).append(k)
            dt = g.T[j] - en["t_arr"]
            q = g.Q[j] * e.share
            tbins["0-1s" if dt < 1 else "1-2s" if dt < 2 else "2-5s" if dt < 5 else "5s+"] += q
            a0 = sim._last(pl["t0"] - 6, s, d=s)
            tr = sim.first_reaction(pl, a0, max(pl["dwp"] or 0, 0)) if a0 is not None else None
            if tr is not None and g.T[j] < tr - 1e-9:
                pre_react += q
            else:
                post_react += q
        # maker-exit fills (reconstruct)
        if XT.kind in ("maker", "maker_hold"):
            tgt = max(0.01, -XT.target * en["ctx"]["E"]) if XT.target < 0 else XT.target
            ask = min(E.ceil_cent(en["vwap"] + tgt), 0.99)
            lo, hi = sim._i(en["t_arr"] + 0.2), sim._i(en["t_arr"] + XT.H)
            for j in range(lo, hi):
                if g.D[j] == s and j not in en["used"] and sim.BP[s][j] >= ask - 1e-9:
                    exit_use.setdefault(j, []).append(k)
        lo, hi = sim._i(en["t_arr"]), sim._i(en["t_arr"] + e.window)
        vol = float(g.Q[lo:hi][g.D[lo:hi] == s].sum())
        share_rows.append((t["C"], vol))
    dup_entry = sum(1 for v in entry_use.values() if len(v) > 1)
    cross = [j for j in exit_use if j in entry_use and set(exit_use[j]) != set(entry_use[j])]
    cross_q = float(sum(g.Q[j] for j in cross))
    tot_q = float(sum(g.Q[j] for j in entry_use))
    our = sum(c for c, _ in share_rows)
    vol = sum(v for _, v in share_rows)
    return {"fills_used_by_2_entries": dup_entry, "fills_entry_and_other_plays_maker_exit": len(cross),
            "cross_contracts": round(cross_q), "entry_fill_contracts_raw": round(tot_q),
            "entry_contracts_by_delay": {k: round(v) for k, v in tbins.items()},
            "entry_contracts_before_first_market_reaction": round(pre_react),
            "entry_contracts_after": round(post_react),
            "our_contracts": round(our), "same_dir_volume_in_window": round(vol),
            "our_share_of_window_volume": round(our / vol, 3) if vol else None}


OUT["CDG_forensics_lat0.2_central"] = {n[:7]: forensics(n, ex(0.2)) for n in NAMES}

# ---------------------------------------------------------------- E causal timing
Ehyb = {}


class HybridSim(E.Sim):
    """t_event = max(t0 - stamp_lag, first_reaction - R_MAX): the tap cannot be more than R_MAX before the
    fastest market participant reacted (that participant saw the basket at most R_MAX after it happened)."""
    R_MAX = 1.0

    def context(self, k, ex_):
        key = (k, ex_.stamp_lag, ex_.latency, ex_.model, "hyb", self.R_MAX)
        if key in self._ctx:
            return self._ctx[key]
        pl = self.g.plays[k]
        s = pl["s"]
        a0 = self._last(pl["t0"] - 6, s, d=s)
        tr = self.first_reaction(pl, a0, max(pl["dwp"] or 0.0, 0.0)) if a0 is not None else None
        t_ev = pl["t0"] - ex_.stamp_lag
        if tr is not None:
            t_ev = max(t_ev, tr - self.R_MAX)
        # reuse the parent's computation by temporarily faking stamp_lag
        ex2 = E.Exec(**{**ex_.__dict__, "stamp_lag": pl["t0"] - t_ev, "anchor": "stamp"})
        ctx = E.Sim.context(self, k, ex2)
        self._ctx[key] = ctx
        return ctx

    def next_event_time(self, k, ex_):
        return E.Sim.next_event_time(self, k, ex_)


for rmax in (0.5, 1.0, 1.5, 2.0):
    for lat in (0.2, 0.6):
        tot = {}
        for n in NAMES:
            hs = HybridSim(games[n], PTS_EFF)
            hs.R_MAX = rmax
            m, _ = E.run(games[n], hs, ex(lat), XT, F, inv_cap=IC)
            tot[n[:7]] = round(m["pnl"])
        Ehyb[f"hybrid_Rmax{rmax}_lat{lat}"] = (round(float(np.mean(list(tot.values()))), 1), tot)
Emkt = {}
for react in (0.3, 0.5, 0.8, 1.0, 1.5):
    for lat in (0.2, 0.6):
        Emkt[f"mkt_react{react}_lat{lat}"] = mean_pnl(ex(lat, anchor="mkt", react=react))
# how often the market anchor finds no reaction (falls back to stamp)
fb = {}
for n in NAMES:
    g, sim = games[n], sims[n]
    tot = none = 0
    offs = []
    for k, pl in enumerate(g.plays):
        if pl["pts"] < 2:
            continue
        a0 = sim._last(pl["t0"] - 6, pl["s"], d=pl["s"])
        tr = sim.first_reaction(pl, a0, max(pl["dwp"] or 0, 0)) if a0 is not None else None
        tot += 1
        if tr is None:
            none += 1
        else:
            offs.append(tr - pl["t0"])
    fb[n[:7]] = {"fg": tot, "no_reaction_found": none,
                 "first_reaction_minus_stamp_median_s": round(statistics.median(offs), 2),
                 "p10": round(float(np.percentile(offs, 10)), 2), "p90": round(float(np.percentile(offs, 90)), 2)}
OUT["E_timing"] = {"hybrid": Ehyb, "market_anchor": Emkt, "reaction_stats": fb}

# ---------------------------------------------------------------- F mark horizon
Fh = {}
for H in (10, 20, 30, 60, 120, 300):
    Fh[f"hold_mark_H{H}"] = mean_pnl(ex(0.2), xt=E.Exit("hold", H))
Fh["settle_realized"] = mean_pnl(ex(0.2), xt=E.Exit("settle", 0))
OUT["F_mark_horizon_hold_lat0.2_central"] = Fh

# ---------------------------------------------------------------- H concentration
Hc = {}
for n in NAMES:
    m, tr = run(n, ex(0.2))
    p = sorted((t["pnl"] for t in tr if t["C"] > 0), reverse=True)
    Hc[n[:7]] = {"n": m["n"], "pnl": m["pnl"], "top5": round(sum(p[:5])), "rest": round(sum(p[5:])),
                 "q1": m["q1"], "q2": m["q2"], "q3": m["q3"], "q4": m["q4"]}
OUT["H_concentration"] = Hc

# ---------------------------------------------------------------- J IOC-consistent liquidity (strict)
J = {}
for lat in (0.2, 0.6, 0.8):
    for (ln, sh, w) in (("100%,5s", 1.0, 5.0), ("50%,5s", 0.5, 5.0), ("100%,10s", 1.0, 10.0), ("50%,1s", 0.5, 1.0)):
        J[f"strict_lat{lat}_{ln}"] = mean_pnl(ex(lat, share=sh, window=w, strict=True))
    J[f"nonstrict_lat{lat}_50%,5s"] = mean_pnl(ex(lat))
OUT["J_strict_ioc_stamp"] = J


# ---------------------------------------------------------------- K causal timing with volume-burst detection
def burst_time(sim, pl, thr_min=1000.0, mult=5.0):
    """first same-direction taker fill in [t0-6, t0+4] that starts >= max(thr_min, mult x baseline) contracts
    of same-direction taker buying within 1 s (informed flow can hit a deep stale ask without moving price)."""
    g, s, t0 = sim.g, pl["s"], pl["t0"]
    lo, hi = sim._i(t0 - 60), sim._i(t0 - 8)
    base = float(g.Q[lo:hi][g.D[lo:hi] == s].sum()) / 52.0
    thr = max(thr_min, mult * base)
    lo, hi = sim._i(t0 - 6), sim._i(t0 + 4)
    for j in range(lo, hi):
        if g.D[j] != s:
            continue
        a, b = j, sim._i(g.T[j] + 1.0)
        if float(g.Q[a:b][g.D[a:b] == s].sum()) >= thr:
            return float(g.T[j])
    return None


class CausalSim(E.Sim):
    """t_event = earliest market evidence (price reaction or volume burst) - REACT  (mode 'mkt'), or
    max(t0 - stamp_lag, evidence - REACT) (mode 'hyb': stamp timing but never earlier than physically possible
    if the fastest participant needs at least REACT to respond)."""
    REACT, MODE = 0.5, "hyb"

    def first(self, pl):
        s = pl["s"]
        a0 = self._last(pl["t0"] - 6, s, d=s)
        tr = self.first_reaction(pl, a0, max(pl["dwp"] or 0.0, 0.0)) if a0 is not None else None
        tb = burst_time(self, pl)
        c = [x for x in (tr, tb) if x is not None]
        return min(c) if c else None

    def context(self, k, ex_):
        key = (k, ex_.stamp_lag, ex_.latency, ex_.model, "causal", self.REACT, self.MODE)
        if key in self._ctx:
            return self._ctx[key]
        pl = self.g.plays[k]
        tf = self.first(pl)
        t_ev = pl["t0"] - ex_.stamp_lag
        if tf is not None:
            t_ev = (tf - self.REACT) if self.MODE == "mkt" else max(t_ev, tf - self.REACT)
        ex2 = E.Exec(**{**ex_.__dict__, "stamp_lag": pl["t0"] - t_ev, "anchor": "stamp"})
        ctx = E.Sim.context(self, k, ex2)
        self._ctx[key] = ctx
        return ctx


K = {}
fstats = {}
for mode in ("mkt", "hyb"):
    for react in (0.3, 0.5, 1.0, 1.5):
        for lat in (0.2, 0.6, 0.8):
            for strict, sh in ((False, 0.5), (True, 1.0), (True, 0.5)):
                tot = {}
                for n in NAMES:
                    cs = CausalSim(games[n], PTS_EFF)
                    cs.REACT, cs.MODE = react, mode
                    m, _ = E.run(games[n], cs, ex(lat, share=sh, strict=strict), XT, F, inv_cap=IC)
                    tot[n[:7]] = round(m["pnl"])
                K[f"{mode}_react{react}_lat{lat}_{'strict' if strict else 'loose'}{int(sh*100)}"] = (
                    round(float(np.mean(list(tot.values()))), 1), tot)
for n in NAMES:
    cs = CausalSim(games[n], PTS_EFF)
    offs = [cs.first(pl) - pl["t0"] for pl in games[n].plays if pl["pts"] >= 2 and cs.first(pl) is not None]
    fstats[n[:7]] = {"median_first_evidence_minus_stamp": round(statistics.median(offs), 2),
                     "p25": round(float(np.percentile(offs, 25)), 2), "n": len(offs)}
OUT["K_causal_timing"] = {"runs": K, "first_evidence_stats": fstats}


# ---------------------------------------------------------------- L close-game reweighting
def clutch(pl):
    return pl["period"] >= 4 and pl["sec_left"] <= 300 and abs(pl["margin0"]) <= 5


L = {}
for label, e in (("stamp_lat0.2_loose50", ex(0.2)), ("stamp_lat0.6_strict100", ex(0.6, share=1.0, strict=True)),
                 ("stamp_lat0.6_strict50", ex(0.6, share=0.5, strict=True))):
    cl, nc = [], []
    for n in NAMES:
        _, tr = run(n, e)
        cl.append(sum(t["pnl"] for t in tr if t["C"] > 0 and clutch(games[n].plays[t["k"]])))
        nc.append(sum(t["pnl"] for t in tr if t["C"] > 0 and not clutch(games[n].plays[t["k"]])))
    L[label] = {"clutch_mean": round(float(np.mean(cl))), "nonclutch_mean": round(float(np.mean(nc))),
                "reweighted_p_clutch_0.45": round(float(np.mean(nc) + 0.45 * np.mean(cl)))}
OUT["L_close_game_reweight"] = L

json.dump(OUT, open(RES / "review.json", "w"), indent=1, default=float)
print(json.dumps(OUT, indent=1, default=float))


# ---------------------------------------------------------------- M do the recommended params survive in the
# defensible world (hybrid timing, strict IOC liquidity, 0.6 s)?  Small re-sweep, all 5 games, reported per game.
def world_runs(chase, xt, f, ic, lat=0.6, react=0.5, share=1.0):
    out = {}
    for n in NAMES:
        cs = CausalSim(games[n], PTS_EFF)
        cs.REACT, cs.MODE = react, "hyb"
        e = E.Exec(stamp_lag=2.75, latency=lat, model="bm", chase=chase, share=share, window=5.0,
                   cap=R["cap_usd"], strict=True)
        m, _ = E.run(games[n], cs, e, xt, f, inv_cap=ic)
        out[n[:7]] = round(m["pnl"])
    return out


M = []
for chase in (0.25, 0.5, 0.75, 1.0):
    for xn, xt in (("maker_hold+1xE@H10", XT), ("hold@H20", E.Exit("hold", 20)), ("hold@H60", E.Exit("hold", 60)),
                   ("taker@H10", E.Exit("taker", 10))):
        for fn, f in (("fg", F), ("all", E.Filt()), ("fg_minE2c", E.Filt(pts="fg", min_E=0.02)),
                      ("fg_last6", E.Filt(pts="fg", when="last6"))):
            for ic in (2000, 5000, 10000):
                worlds = [world_runs(chase, xt, f, ic, 0.6, r, sh) for r in (0.5, 1.0) for sh in (1.0, 0.5)]
                per = [float(np.mean(list(w.values()))) for w in worlds]
                pos = sum(v > 0 for w in worlds for v in w.values())
                M.append({"chase": chase, "exit": xn, "filter": fn, "inv_cap": ic, "mean4worlds": round(float(np.mean(per)), 1),
                          "worlds": [round(x) for x in per], "game_world_cells_positive_of_20": pos})
M.sort(key=lambda r: -r["mean4worlds"])
OUT["M_resweep_defensible"] = M
json.dump(OUT, open(RES / "review.json", "w"), indent=1, default=float)


# ---------------------------------------------------------------- N post-entry drift of the mark (overshoot test)
def drift_test(lat=0.6, react=0.5, share=1.0, strict=True):
    rows = []
    for n in NAMES:
        cs = CausalSim(games[n], PTS_EFF)
        cs.REACT, cs.MODE = react, "hyb"
        e = E.Exec(stamp_lag=2.75, latency=lat, model="bm", chase=R["chase"], share=share, window=5.0,
                   cap=R["cap_usd"], strict=strict)
        _, tr = E.run(games[n], cs, e, E.Exit("hold", 10), F, inv_cap=IC)
        for t in tr:
            if t["C"] <= 0:
                continue
            s = games[n].plays[t["k"]]["s"]
            ta = t["en"]["t_arr"]
            m = {H: cs.mid_at(ta + H, s) for H in (10, 20, 30, 60, 120)}
            if None in m.values():
                continue
            rows.append((t["C"], {H: m[H] - m[10] for H in m}, games[n].plays[t["k"]]["period"] >= 4))
    out = {}
    rng = random.Random(0)
    for H in (20, 30, 60, 120):
        d = [r[1][H] for r in rows]
        w = [r[0] * r[1][H] for r in rows]
        bs = []
        for _ in range(2000):
            smp = [rng.randrange(len(w)) for _ in w]
            bs.append(sum(w[i] for i in smp) / len(NAMES))
        out[f"+10->+{H}"] = {"mean_c_per_trade": round(100 * float(np.mean(d)), 2),
                             "contract_weighted_$_per_game": round(sum(w) / len(NAMES), 1),
                             "boot95": [round(float(np.percentile(bs, 2.5)), 1), round(float(np.percentile(bs, 97.5)), 1)]}
    out["n_trades"] = len(rows)
    return out


OUT["N_mark_drift"] = {"stamp_loose50_lat0.2": None, "hyb0.5_strict100_lat0.6": drift_test()}
OUT["N_mark_drift"]["stamp_loose50_lat0.2"] = drift_test(lat=0.2, react=99.0, share=0.5, strict=False)
json.dump(OUT, open(RES / "review.json", "w"), indent=1, default=float)


# ---------------------------------------------------------------- O corrected planning number: hybrid timing,
# strict IOC liquidity, 0.6 s, close-game reweighting, game bootstrap
def defensible(ic=IC, lat=0.6):
    cells = []
    for react in (0.5, 1.0):
        for sh in (1.0, 0.5):
            per = {}
            for n in NAMES:
                cs = CausalSim(games[n], PTS_EFF)
                cs.REACT, cs.MODE = react, "hyb"
                e = E.Exec(stamp_lag=2.75, latency=lat, model="bm", chase=R["chase"], share=sh, window=5.0,
                           cap=R["cap_usd"], strict=True)
                _, tr = E.run(games[n], cs, e, XT, F, inv_cap=ic)
                cl = sum(t["pnl"] for t in tr if t["C"] > 0 and clutch(games[n].plays[t["k"]]))
                nc = sum(t["pnl"] for t in tr if t["C"] > 0 and not clutch(games[n].plays[t["k"]]))
                per[n] = (cl, nc)
            cells.append(per)
    raw = [float(np.mean([c + d for c, d in p.values()])) for p in cells]
    rew = [float(np.mean([0.45 * c + d for c, d in p.values()])) for p in cells]
    rng = random.Random(1)
    boots = []
    for _ in range(4000):
        smp = [rng.choice(NAMES) for _ in NAMES]
        boots.append(float(np.mean([np.mean([0.45 * p[n][0] + p[n][1] for n in smp]) for p in cells])))
    return {"raw_4worlds": [round(x) for x in raw], "raw_mean": round(float(np.mean(raw))),
            "clutch_reweighted_4worlds": [round(x) for x in rew], "reweighted_mean": round(float(np.mean(rew))),
            "reweighted_game_bootstrap_90": [round(float(np.percentile(boots, 5))), round(float(np.percentile(boots, 95)))]}


OUT["O_defensible"] = {"inv5000_lat0.6": defensible(), "inv10000_lat0.6": defensible(10000),
                       "inv5000_lat0.8": defensible(lat=0.8), "inv5000_lat0.2": defensible(lat=0.2)}
json.dump(OUT, open(RES / "review.json", "w"), indent=1, default=float)
