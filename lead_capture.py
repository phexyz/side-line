"""$ per game as a function of how early your order lands (lead L before the official stamp).

You arrive at t0-L. Stale fills that happened AFTER that were still on the book -> yours (up to a $
cap per play, best first). Fills before t0-L were taken by someone faster. Polymarket timestamps are
on-chain (settle after the match), so we shift them earlier by POLY_CHAIN_LAG seconds.
Each latency scenario = (human, link, exchange path); lead = STAMP_LAG - latency.
"""
import analyze as A

STAMP_LAG = 1.5          # real event -> official stamp (measured jitter suggests ~1-3 s)
EXIT_SLIP = 0.005
SCEN = {  # seconds from seeing the basket to the order reaching the matching engine
    "baseline: react+tap, busy LTE, phone->exchange":       {"kalshi": 0.30 + 0.25 + 0.05 + 0.03, "polymarket": 0.30 + 0.25 + 0.05 + 0.12},
    "optimized: anticipate, arena Wi-Fi, relay next to exch": {"kalshi": 0.15 + 0.03 + 0.02 + 0.01, "polymarket": 0.15 + 0.03 + 0.07 + 0.01},
    "optimized + CV ball-flight call (~0.4s earlier)":        {"kalshi": 0.21 - 0.40, "polymarket": 0.26 - 0.40},
}


def lots(venue, fills, chain_lag):
    _, plays = A.load_plays()
    allt = [p["t0"] for p in plays]
    out = []
    for i, pl in enumerate(plays):
        if abs(pl["dwp"]) < A.MIN_DWP:
            continue
        t0, s = pl["t0"], (1 if pl["dwp"] > 0 else -1)
        nxt = min([t for t in allt[i + 1:] if t > t0 + 1], default=1e18)
        prv = max([t for t in allt[:i] if t < t0 - 1], default=-1e18)
        after = A.med(fills, t0 + A.SETTLE[0], min(t0 + A.SETTLE[1], nxt - 1)) or \
            A.med(fills, t0 + 8, min(t0 + A.SETTLE[1], nxt - 1))
        if after is None:
            continue
        ls = []
        for (t, p, q, d) in fills:
            tm = t - chain_lag
            if max(t0 - 4, prv + 1) <= tm <= min(t0 + 10, nxt) and d == s:
                buy = p if s == 1 else 1 - p
                v = s * (after - p) - A.fee(venue, buy) - EXIT_SLIP
                if v > 0:
                    ls.append((tm - t0, v, q, buy))
        out.append(ls)
    return out


def capture(L_by_play, lead, cap):
    tot = 0.0
    for ls in L_by_play:
        avail = sorted([x for x in ls if x[0] >= -lead], key=lambda x: -x[1])
        budget = cap
        for _, v, q, buy in avail:
            take = min(q, budget / buy)
            tot += take * v
            budget -= take * buy
            if budget <= 0:
                break
    return tot


def biggest_play_removed(L_by_play):
    return sorted(L_by_play, key=lambda ls: -sum(v * q for _, v, q, _ in ls))[1:]


if __name__ == "__main__":
    venues = {"kalshi": (A.load_kalshi(), [0.0]), "polymarket": (A.load_poly(), [0.0, 2.0])}
    for venue, (fills, lags) in venues.items():
        if not fills:
            continue
        for lag in lags:
            Lp = lots(venue, fills, lag)
            Lx = biggest_play_removed(Lp)
            tag = f"{venue}" + (f" (timestamps shifted -{lag:.0f}s for on-chain lag)" if venue == "polymarket" else "")
            print(f"\n== {tag}")
            for name, lat in SCEN.items():
                lead = round(STAMP_LAG - lat[venue], 2)
                cells = [f"${capture(Lx, lead, c):>7,.0f}" for c in (200, 1000, 5000)]
                allp = capture(Lp, lead, 1000)
                print(f"{name:55s} lead {lead:+.2f}s | ex-biggest-play @ $200/$1k/$5k cap: {' '.join(cells)} | all plays @ $1k: ${allp:,.0f}")
