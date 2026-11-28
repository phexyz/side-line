"""Start with $1, go all-in on the favoured side at every qualifying score, exit at the settled
price, compound through the game. Entry = 'exec' price (last same-direction taker fill at t0-L)."""
import sys
import analyze as A
import edge_model as E


def run(venue, fills, plays, L, entry_fee=True, exit_mode="maker", exit_slip=0.0):
    allt = [p["t0"] for p in plays]
    bank, n, wins, path = 1.0, 0, 0, []
    for i, pl in enumerate(plays):
        if abs(pl["dwp"]) < A.MIN_DWP:
            continue
        t0, s = pl["t0"], (1 if pl["dwp"] > 0 else -1)
        nxt = min([t for t in allt[i + 1:] if t > t0 + 1], default=1e18)
        prv = max([t for t in allt[:i] if t < t0 - 1], default=-1e18)
        after = A.med(fills, t0 + A.SETTLE[0], min(t0 + A.SETTLE[1], nxt - 1)) or \
            A.med(fills, t0 + 8, min(t0 + A.SETTLE[1], nxt - 1))
        if after is None or prv > t0 - 6:
            continue
        _, ex = E.entry_prices(fills, t0 - L, s)
        if ex is None:
            continue
        buy = ex if s == 1 else 1 - ex            # price of the side we buy
        sell = (after if s == 1 else 1 - after) - exit_slip
        cost = buy + (A.fee(venue, buy) if entry_fee else 0)
        proceeds = sell - (A.fee(venue, sell) if exit_mode == "taker" else 0)
        r = proceeds / cost - 1
        bank *= 1 + r
        n += 1
        wins += r > 0
        path.append(r)
    return bank, n, wins, path


if __name__ == "__main__":
    _, plays = A.load_plays()
    venues = {"polymarket": A.load_poly(), "kalshi": A.load_kalshi()}
    for venue, fills in venues.items():
        if not fills:
            continue
        print(f"\n== {venue}")
        for L in [0, 1, 2]:
            for label, kw in [("no fees, exit free at settled price", dict(entry_fee=False, exit_mode="maker")),
                              ("taker fee in, maker exit (no fee)", dict(entry_fee=True, exit_mode="maker")),
                              ("taker fee in AND out", dict(entry_fee=True, exit_mode="taker")),
                              ("taker in/out + 0.5c exit slippage", dict(entry_fee=True, exit_mode="taker", exit_slip=0.005))]:
                b, n, w, path = run(venue, fills, plays, L, **kw)
                avg = 100 * sum(path) / len(path)
                print(f"lead {L}s | {label:38s} | $1 -> ${b:6.2f} ({100*(b-1):+7.0f}%)  trades {n}  win {w}/{n}  avg/trade {avg:+.2f}%")
