"""Event study: how fast does the market price react to a score vs the official timestamp?

For every scoring play we have:
  t0      = ESPN `wallclock` (official play-by-play entry time, 1s resolution)
  dWP     = change in ESPN home win probability caused by the play (the "fair" jump)
For each venue we build a Spurs-win price series from individual fills and look at the
price path from t0-60s to t0+60s, signed so the expected move is positive.

Outputs (data/<game>/analysis/):
  events.csv        one row per scoring play x venue: move, % of move done at offsets, edge
  curve_<venue>.csv mean incorporation curve (fraction of the move done vs offset)
  summary.json      headline numbers
"""
import bisect
import csv
import json
import pathlib
import statistics
import sys
from datetime import datetime, timezone

GAME = next((a for a in sys.argv[1:] if not a.startswith("--")), None) or "lal-sas-2026-11-27"
D = pathlib.Path(__file__).parent / "data" / GAME
OUT = D / "analysis"
PRE, POST = 60, 60          # window around t0 (seconds)
BASE = (-60, -20)           # "before" price = median of fills in this window
SETTLE = (20, 60)           # "after" price = median of fills in this window
MIN_DWP = 0.015             # only plays that should move the market >= 1.5c
LEADS = [0, 1, 2, 3, 5, 8, 10, 15]   # seconds of advance knowledge vs official timestamp


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


# ---------------------------------------------------------------- plays
def load_plays():
    e = json.loads((D / "espn.json").read_text())
    home = next(c for c in e["header"]["competitions"][0]["competitors"] if c["homeAway"] == "home")
    wp = {w["playId"]: w["homeWinPercentage"] for w in e["winprobability"]}
    plays, prev = [], None
    for p in e["plays"]:
        cur = wp.get(p["id"], prev)
        if p.get("scoringPlay") and p.get("wallclock") and prev is not None:
            plays.append({
                "id": p["id"], "t0": ts(p["wallclock"]), "wallclock": p["wallclock"],
                "period": p["period"]["number"], "clock": p["clock"]["displayValue"],
                "text": p["text"].replace("\n", " "), "pts": p.get("scoreValue", 0),
                "score": f'{p["awayScore"]}-{p["homeScore"]}',
                "dwp": (cur - prev),      # + = good for home (Spurs)
            })
        prev = cur
    return home["team"]["displayName"], plays


# ---------------------------------------------------------------- fills -> (t, home_win_price, size, taker_dir)
def load_poly():
    p = json.loads((D / "poly_trades.json").read_text())
    home_outcome = json.loads(p["market"]["outcomes"])[1]   # Polymarket lists "Away vs. Home"
    out = []
    for t in p["trades"]:
        h = t["outcome"] == home_outcome
        px = t["price"] if h else 1 - t["price"]
        d = (1 if t["side"] == "BUY" else -1) * (1 if h else -1)
        out.append((float(t["timestamp"]), px, t["size"], d))
    return sorted(out)


def load_kalshi():
    f = D / "kalshi_trades.json"
    if not f.exists():
        return None
    k = json.loads(f.read_text())
    out = []
    for tk, trades in k.items():
        for t in trades:
            y = float(t["yes_price_dollars"])
            sas = tk.endswith("-" + tk.rsplit("-", 1)[0][-3:])   # home-team contract (event code ends AWAYHOME)
            px = y if sas else 1 - y
            d = (1 if t["taker_side"] == "yes" else -1) * (1 if sas else -1)
            out.append((ts(t["created_time"]), px, float(t["count_fp"]), d))
    return sorted(out) if out else None


# taker fee per contract = rate * P * (1-P). Kalshi 0.07 is its published general schedule.
# Polymarket lists sports at a 0.05 taker rate; the exact formula/rate changed in Nov 2026,
# so treat this as an assumption and override with FEE_POLY_RATE=<x>.
FEE_RATE = {"kalshi": 0.07, "polymarket": float(__import__("os").environ.get("FEE_POLY_RATE", "0.05"))}


def fee(venue, p):
    return FEE_RATE[venue] * p * (1 - p)


def med(fills, lo, hi):
    xs = [f[1] for f in fills if lo <= f[0] <= hi]
    return statistics.median(xs) if xs else None


def last_px(times, fills, t):
    """last fill price at or before t (what you could roughly trade against)."""
    i = bisect.bisect_right(times, t) - 1
    return fills[i][1] if i >= 0 else None


def study(name, fills, plays):
    times = [f[0] for f in fills]
    rows, curves = [], {k: [] for k in range(-PRE, POST + 1)}
    allt = [p["t0"] for p in plays]
    for i, pl in enumerate(plays):
        if abs(pl["dwp"]) < MIN_DWP:
            continue
        t0, s = pl["t0"], (1 if pl["dwp"] > 0 else -1)
        # keep before/after windows clean of neighbouring scoring plays
        prev_t = max([t for t in allt[:i] if t < t0 - 1], default=-1e18)
        next_t = min([t for t in allt[i + 1:] if t > t0 + 1], default=1e18)
        before = med(fills, max(t0 + BASE[0], prev_t + 3), t0 + BASE[1])
        after = med(fills, t0 + SETTLE[0], min(t0 + SETTLE[1], next_t - 1))
        if after is None:  # next score came quickly: settle on [t0+8, next-1]
            after = med(fills, t0 + 8, min(t0 + SETTLE[1], next_t - 1))
        if before is None or after is None:
            continue
        move = s * (after - before)
        row = {"venue": name, **{k: pl[k] for k in ("wallclock", "period", "clock", "score", "pts", "text")},
               "dwp_espn": round(s * pl["dwp"], 4), "px_before": round(before, 4),
               "px_after": round(after, 4), "move": round(move, 4)}
        # when did the market get half-way? (first fill past the midpoint, searched from t0-20)
        half = None
        if move > 0.005:
            mid = before + s * move / 2
            j = bisect.bisect_left(times, t0 - 20)
            while j < len(fills) and fills[j][0] <= t0 + POST:
                if s * (fills[j][1] - mid) >= 0:
                    half = fills[j][0] - t0
                    break
                j += 1
        row["t_half"] = half
        # edge if you knew L seconds before the official stamp and lifted the last traded price
        for L in LEADS:
            px = last_px(times, fills, t0 - L)
            row[f"edge_L{L}"] = None if px is None else round(s * (after - px), 4)
        # fills in the direction of the move at "stale" prices (before half-way): who got them
        # what takers ACTUALLY earned trading in the direction of the move right around t0:
        # fills in [t0-5, t0+30] where the taker bought the side that the score favoured.
        # value per contract = (settled price - fill price), i.e. a real execution at a stale quote.
        win = [f for f in fills if t0 - 5 <= f[0] <= t0 + 30 and f[3] == s]
        val = [(q, s * (after - p), p) for (_, p, q, _) in win]
        row["fast_taker_contracts"] = round(sum(q for q, _, _ in val), 1)
        row["fast_taker_gross_$"] = round(sum(q * v for q, v, _ in val), 2)
        row["fast_taker_net_$"] = round(sum(q * (v - fee(name, p)) for q, v, p in val), 2)
        row["stale_contracts_2c"] = round(sum(q for q, v, _ in val if v >= 0.02), 1)
        rows.append(row)
        if move > 0.005:
            for k in curves:
                px = last_px(times, fills, t0 + k)
                if px is not None:
                    curves[k].append(s * (px - before) / move)
    curve = [(k, statistics.median(v) if v else None, len(v)) for k, v in curves.items()]
    return rows, curve


def main():
    OUT.mkdir(exist_ok=True)
    home, plays = load_plays()
    venues = {"polymarket": load_poly(), "kalshi": load_kalshi()}
    summary, allrows = {"home": home, "n_scoring_plays": len(plays)}, []
    for name, fills in venues.items():
        if not fills:
            continue
        rows, curve = study(name, fills, plays)
        allrows += rows
        with open(OUT / f"curve_{name}.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["offset_s", "median_frac_of_move", "n"])
            w.writerows(curve)
        halves = [r["t_half"] for r in rows if r["t_half"] is not None]
        s = {"n_events": len(rows), "n_fills": len(fills),
             "median_t_half_s": statistics.median(halves) if halves else None,
             "share_half_before_t0": round(sum(h < 0 for h in halves) / len(halves), 3) if halves else None,
             "median_move": statistics.median(r["move"] for r in rows),
             "mean_espn_dwp": round(statistics.mean(r["dwp_espn"] for r in rows), 4)}
        for L in LEADS:
            e = [r[f"edge_L{L}"] for r in rows if r[f"edge_L{L}"] is not None]
            s[f"edge_L{L}"] = {"mean": round(statistics.mean(e), 4), "median": round(statistics.median(e), 4),
                               "sum": round(sum(e), 3), "n": len(e)}
        for k in ("fast_taker_contracts", "fast_taker_gross_$", "fast_taker_net_$", "stale_contracts_2c"):
            s[k + "_total"] = round(sum(r[k] for r in rows), 1)
        summary[name] = s
    with open(OUT / "events.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(allrows[0].keys()))
        w.writeheader()
        w.writerows(allrows)
    (OUT / "summary.json").write_text(json.dumps(summary, indent=1))
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()


def fast_wallets():
    """Polymarket only: which wallets repeatedly take the right side within [t0-3, t0+6]?"""
    import collections
    _, plays = load_plays()
    trades = json.loads((D / "poly_trades.json").read_text())["trades"]
    fills = load_poly()
    agg = collections.defaultdict(lambda: {"events": set(), "right": 0.0, "wrong": 0.0, "value_$": 0.0})
    allt = [p["t0"] for p in plays]
    for i, pl in enumerate(plays):
        if abs(pl["dwp"]) < MIN_DWP:
            continue
        t0, s = pl["t0"], (1 if pl["dwp"] > 0 else -1)
        nxt = min([t for t in allt[i + 1:] if t > t0 + 1], default=1e18)
        after = med(fills, t0 + 8, min(t0 + SETTLE[1], nxt - 1))
        if after is None:
            continue
        for t in trades:
            if not (t0 - 3 <= t["timestamp"] <= t0 + 6):
                continue
            px = t["price"] if t["outcome"] == "Spurs" else 1 - t["price"]
            d = (1 if t["side"] == "BUY" else -1) * (1 if t["outcome"] == "Spurs" else -1)
            a = agg[t["proxy_wallet"]]
            a["events"].add(pl["id"])
            a["right" if d == s else "wrong"] += t["size"]
            a["value_$"] += t["size"] * d * (after - px)
    rows = sorted(({"wallet": w, "n_events": len(a["events"]), "right_side_shares": round(a["right"]),
                    "wrong_side_shares": round(a["wrong"]), "value_$": round(a["value_$"], 2)}
                   for w, a in agg.items()), key=lambda r: -r["value_$"])
    with open(OUT / "fast_wallets_polymarket.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return rows


if __name__ == "__main__" and "--wallets" in sys.argv:
    for r in fast_wallets()[:12]:
        print(r)
