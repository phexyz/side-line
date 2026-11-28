"""Realistic $/game: how much stale liquidity was actually there, and what you'd make at a size cap.

For each qualifying scoring play we take the fills where a taker traded in the direction of the
score within [t0-3s, t0+10s] — liquidity that someone really hit at a stale price. Assume you are
first in line (or get only a share), take those fills cheapest-first up to a $ cap, and value each
contract at settled price - entry - taker fee - exit slippage (exit via resting order, no exit fee).
"""
import analyze as A

EXIT_SLIP = 0.005


def plays_liquidity(venue, fills):
    _, plays = A.load_plays()
    allt = [p["t0"] for p in plays]
    out = []
    for i, pl in enumerate(plays):
        if abs(pl["dwp"]) < A.MIN_DWP:
            continue
        t0, s = pl["t0"], (1 if pl["dwp"] > 0 else -1)
        nxt = min([t for t in allt[i + 1:] if t > t0 + 1], default=1e18)
        after = A.med(fills, t0 + A.SETTLE[0], min(t0 + A.SETTLE[1], nxt - 1)) or \
            A.med(fills, t0 + 8, min(t0 + A.SETTLE[1], nxt - 1))
        if after is None:
            continue
        lots = []
        for (t, p, q, d) in fills:
            if t0 - 3 <= t <= min(t0 + 10, nxt) and d == s:
                buy = p if s == 1 else 1 - p                 # price of the side bought
                v = s * (after - p) - A.fee(venue, buy) - EXIT_SLIP
                if v > 0:
                    lots.append((v, q, buy))
        lots.sort(key=lambda x: -x[0])                       # best (stalest) first
        out.append(lots)
    return out


def pnl(lots_by_play, cap_usd, share):
    tot, staked, n = 0.0, 0.0, 0
    for lots in lots_by_play:
        budget, made = cap_usd, 0.0
        for v, q, buy in lots:
            q = q * share
            take = min(q, budget / buy)
            made += take * v
            budget -= take * buy
            staked += take * buy
            if budget <= 0:
                break
        tot += made
        n += made > 0
    return tot, staked, n


if __name__ == "__main__":
    for venue, fills in {"polymarket": A.load_poly(), "kalshi": A.load_kalshi()}.items():
        if not fills:
            continue
        L = plays_liquidity(venue, fills)
        pie = sum(v * q for lots in L for v, q, _ in lots)
        print(f"\n== {venue}: {len(L)} plays, total stale-liquidity profit actually on offer ≈ ${pie:,.0f}")
        print(f"{'cap/play':>9} | " + " | ".join(f"share {int(s*100):>3}%" for s in (1, .5, .25, .1)))
        for cap in (50, 200, 1000, 5000, 25000):
            cells = []
            for share in (1, .5, .25, .1):
                t, st, n = pnl(L, cap, share)
                cells.append(f"${t:>9,.0f}")
            print(f"{'$'+format(cap,','):>9} | " + " | ".join(f"{c:>10}" for c in cells))
