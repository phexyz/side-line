"""How much edge does an in-arena phone trader have?

lead L (seconds before the official play-by-play stamp you can get an order to the exchange)
    L = stamp_lag - your_latency
      stamp_lag    = real event -> official stamp (NBA stat crew entry + feed), ~1-3 s
      your_latency = see it + tap + phone uplink + internet to exchange + exchange accept

For each scoring play and each lead L we price the trade two ways:
  last     : last fill price at t0-L (optimistic: quotes may already be pulled)
  exec     : last fill where a taker traded in the same direction as you, at or before t0-L
             (that price was really hittable on the book moments earlier; conservative proxy)
edge = settled price - entry price (per $1 contract), net = edge - taker fee.

Run: python edge_model.py   -> data/<game>/analysis/edge_by_lead.csv + latency_scenarios.csv
"""
import bisect
import csv
import statistics

import analyze as A

LEADS = [-2, -1, -0.5, 0, 0.5, 1, 1.5, 2, 3, 5]

# latency budget, seconds. Sources/assumptions documented in README.
HUMAN = {"anticipating (finger on button)": 0.15, "reacting (see ball drop, tap)": 0.30}
LINK = {"arena Wi-Fi": 0.03, "5G uncongested": 0.05, "LTE busy arena (median)": 0.25,
        "LTE congested (bad tail)": 1.0}
EXCHANGE = {"kalshi": 0.03, "polymarket": 0.12}      # measured warm request RTT/2-ish + accept
APP = 0.05                                            # pre-signed order, warm TLS connection
STAMP_LAG = {"1s": 1.0, "2s": 2.0, "3s": 3.0}         # event -> official stamp


def entry_prices(fills, t, s):
    times = [f[0] for f in fills]
    i = bisect.bisect_right(times, t) - 1
    last = fills[i][1] if i >= 0 else None
    ex = None
    j = i
    while j >= 0 and fills[j][0] > t - 120:
        if fills[j][3] == s:
            ex = fills[j][1]
            break
        j -= 1
    return last, ex


def per_event(name, fills, plays):
    allt = [p["t0"] for p in plays]
    rows = []
    for i, pl in enumerate(plays):
        if abs(pl["dwp"]) < A.MIN_DWP:
            continue
        t0, s = pl["t0"], (1 if pl["dwp"] > 0 else -1)
        nxt = min([t for t in allt[i + 1:] if t > t0 + 1], default=1e18)
        prv = max([t for t in allt[:i] if t < t0 - 1], default=-1e18)
        after = A.med(fills, t0 + A.SETTLE[0], min(t0 + A.SETTLE[1], nxt - 1)) or \
            A.med(fills, t0 + 8, min(t0 + A.SETTLE[1], nxt - 1))
        if after is None or prv > t0 - 6:     # need a clean pre-event book
            continue
        for L in LEADS:
            last, ex = entry_prices(fills, t0 - L, s)
            if last is None or ex is None:
                continue
            e_last, e_ex = s * (after - last), s * (after - ex)
            rows.append({"venue": name, "play": pl["id"], "L": L, "dwp": abs(pl["dwp"]),
                         "edge_last": e_last, "edge_exec": e_ex,
                         "net_exec": e_ex - A.fee(name, ex)})
    return rows


def main():
    _, plays = A.load_plays()
    venues = {"polymarket": A.load_poly(), "kalshi": A.load_kalshi()}
    out = []
    for name, fills in venues.items():
        if not fills:
            continue
        rows = per_event(name, fills, plays)
        for L in LEADS:
            r = [x for x in rows if x["L"] == L]
            if not r:
                continue
            out.append({"venue": name, "lead_s": L, "n_plays": len(r),
                        "mean_edge_last_c": round(100 * statistics.mean(x["edge_last"] for x in r), 2),
                        "mean_edge_exec_c": round(100 * statistics.mean(x["edge_exec"] for x in r), 2),
                        "mean_net_exec_c": round(100 * statistics.mean(x["net_exec"] for x in r), 2),
                        "hit_rate_exec": round(sum(x["edge_exec"] > 0 for x in r) / len(r), 2),
                        "plays_net_gt_1c": sum(x["net_exec"] > 0.01 for x in r)})
    with open(A.OUT / "edge_by_lead.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0].keys()))
        w.writeheader()
        w.writerows(out)

    # scenario table: lead = stamp_lag - latency, then interpolate edge from the table above
    def interp(venue, L, col):
        pts = sorted((r["lead_s"], r[col]) for r in out if r["venue"] == venue)
        if not pts:
            return None
        if L <= pts[0][0]:
            return pts[0][1]
        for (a, ya), (b, yb) in zip(pts, pts[1:]):
            if a <= L <= b:
                return round(ya + (yb - ya) * (L - a) / (b - a), 2)
        return pts[-1][1]

    scen = []
    for venue in [v for v in venues if venues[v]]:
        for hn, h in HUMAN.items():
            for ln, link in LINK.items():
                lat = h + link + EXCHANGE[venue] + APP
                for sn, sl in STAMP_LAG.items():
                    L = round(sl - lat, 2)
                    scen.append({"venue": venue, "human": hn, "link": ln, "latency_s": round(lat, 2),
                                 "stamp_lag": sn, "lead_s": L,
                                 "edge_exec_c": interp(venue, L, "mean_edge_exec_c"),
                                 "net_exec_c": interp(venue, L, "mean_net_exec_c")})
    with open(A.OUT / "latency_scenarios.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(scen[0].keys()))
        w.writeheader()
        w.writerows(scen)
    for r in out:
        print(r)


if __name__ == "__main__":
    main()
