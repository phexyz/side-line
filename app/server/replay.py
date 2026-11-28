"""Recorded game -> simulated live market (rehearsal mode). Stdlib only.

Data: data/<game>/kalshi_trades.json (public Kalshi fill tape, every fill records the taker side) and
data/<game>/espn.json (play-by-play with 1 s wallclock stamps).

No historical order book exists, so liquidity is inferred from the tape, exactly as sim/exchange.py:
  * a fill where the taker BOUGHT side s at price p proves an ask for side s rested at p;
  * a fill where the taker SOLD side s proves a bid for side s rested at p.
  IOC buy of side s, limit L, arriving at t: lots = fills in [t, t + ioc_window] whose taker bought s at
      a side price <= L (those asks were resting when we arrived), cheapest first, each lot x `share`.
  Resting sell of side s at A: filled by later taker buys of s at > A (lot x share) or == A (x queue).
Every lot can be consumed once across all our orders.
Quote at t: ask = last taker-buy price, bid = last taker-sell price (within 60 s).
The real basket happens `stamp_lag` s before ESPN's wallclock stamp; cues are emitted at that time.
"""
from __future__ import annotations

import bisect
import itertools
import json
import pathlib
from dataclasses import dataclass
from datetime import datetime

from .pricing import maker_fee, taker_fee_lots, floor_c
from .strategy import Quote, GameClock


def _ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def _clock_s(s: str) -> float:
    if ":" in s:
        m, sec = s.split(":")
        return int(m) * 60 + float(sec)
    return float(s)


@dataclass
class Cue:
    t_event: float
    team: str           # home | away
    points: int
    text: str
    period: int
    clock: str
    score: str


def list_games(data_dir: pathlib.Path) -> list[dict]:
    out = []
    for d in sorted(pathlib.Path(data_dir).glob("*")):
        if (d / "kalshi_trades.json").exists() and (d / "espn.json").exists():
            out.append({"game": d.name, "title": d.name.split("-2")[0].upper().replace("-", " @ ")})
    return out


class ReplayGame:
    def __init__(self, game_dir: pathlib.Path, stamp_lag: float = 2.75):
        self.dir = pathlib.Path(game_dir)
        self.name = self.dir.name
        self.stamp_lag = stamp_lag
        self._load_tape()
        self._load_plays()

    # ------------------------------------------------------------ loading
    def _load_tape(self):
        k = json.loads((self.dir / "kalshi_trades.json").read_text())
        rows = []
        for tk, trades in k.items():
            event = tk.rsplit("-", 1)[0]
            home = tk.endswith("-" + event[-3:])        # event code ends AWAY+HOME
            self.event_ticker = event
            self.home_code, self.away_code = event[-3:], event[-6:-3]
            for t in trades:
                y = float(t["yes_price_dollars"])
                px = y if home else 1 - y
                d = (1 if t["taker_side"] == "yes" else -1) * (1 if home else -1)
                rows.append((_ts(t["created_time"]), round(px, 4), float(t["count_fp"]), d))
        rows.sort()
        self.home_ticker = f"{self.event_ticker}-{self.home_code}"
        self.T = [r[0] for r in rows]
        self.P = [r[1] for r in rows]
        self.Q = [r[2] for r in rows]
        self.D = [r[3] for r in rows]
        # index of the latest taker buy / sell at or before i (for O(log n) quotes)
        self.lb, self.ls = [], []
        b = s = -1
        for i, d in enumerate(self.D):
            if d == 1:
                b = i
            else:
                s = i
            self.lb.append(b)
            self.ls.append(s)

    def _load_plays(self):
        e = json.loads((self.dir / "espn.json").read_text())
        comp = e["header"]["competitions"][0]["competitors"]
        home = next(c for c in comp if c["homeAway"] == "home")
        away = next(c for c in comp if c["homeAway"] == "away")
        self.home_name, self.away_name = home["team"]["displayName"], away["team"]["displayName"]
        self.plays, self.cues = [], []
        prev_h = prev_a = 0
        for p in e["plays"]:
            if not p.get("wallclock"):
                continue
            tw = _ts(p["wallclock"])
            per, clk = p["period"]["number"], p["clock"]["displayValue"]
            hs, as_ = p.get("homeScore", prev_h), p.get("awayScore", prev_a)
            self.plays.append((tw - self.stamp_lag, per, _clock_s(clk), hs, as_))
            if p.get("scoringPlay") and p.get("scoreValue"):
                team = "home" if hs > prev_h else "away"
                self.cues.append(Cue(tw - self.stamp_lag, team, int(p["scoreValue"]),
                                     p.get("text", "").replace("\n", " "), per, clk, f"{as_}-{hs}"))
            prev_h, prev_a = hs, as_
        self.plays.sort(key=lambda r: r[0])
        self.play_t = [r[0] for r in self.plays]
        self.cues.sort(key=lambda c: c.t_event)

    # ------------------------------------------------------------ queries
    @property
    def t_start(self) -> float:
        return self.T[0]

    @property
    def t_end(self) -> float:
        return self.T[-1]

    def start_time(self, spec: str = "Q4") -> float:
        """'Q1'..'Q4', 'OT', or 'Q4@6:00' -> sim time ~20 s before that point."""
        spec = (spec or "Q1").upper()
        per_s, _, clk = spec.partition("@")
        per = 5 if per_s.startswith("OT") else int(per_s.lstrip("Q") or 1)
        lim = _clock_s(clk) if clk else 720.0
        for t, p, c, *_ in self.plays:
            if p == per and c <= lim:
                return max(self.t_start, t - 20.0)
        return self.t_start

    def quote(self, t: float, lookback: float = 60.0) -> Quote:
        i = bisect.bisect_right(self.T, t) - 1
        if i < 0:
            return Quote(t, None, None, None)
        b, s = self.lb[i], self.ls[i]
        ask = self.P[b] if b >= 0 and self.T[b] >= t - lookback else None
        bid = self.P[s] if s >= 0 and self.T[s] >= t - lookback else None
        if ask is not None and bid is not None and bid > ask:
            bid, ask = ask, bid
        return Quote(t, bid, ask, self.P[i])

    def last_trade_t(self, t: float) -> float | None:
        i = bisect.bisect_right(self.T, t) - 1
        return self.T[i] if i >= 0 else None

    def clock(self, t: float) -> GameClock:
        i = bisect.bisect_right(self.play_t, t) - 1
        if i < 0:
            return GameClock(1, 720.0, "replay", 0, 0)
        _, per, c, hs, as_ = self.plays[i]
        return GameClock(per, c, "replay", hs, as_)

    def cues_between(self, t0: float, t1: float) -> list[Cue]:
        lo = bisect.bisect_right([c.t_event for c in self.cues], t0)
        return [c for c in self.cues[lo:] if c.t_event <= t1]

    def synthetic_book(self, t: float, window: float = 10.0, n: int = 3) -> dict:
        """Display-only book: recent proven resting size by price."""
        lo, hi = bisect.bisect_left(self.T, t - window), bisect.bisect_right(self.T, t)
        asks, bids = {}, {}
        for j in range(lo, hi):
            (asks if self.D[j] == 1 else bids)[self.P[j]] = (asks if self.D[j] == 1 else bids).get(self.P[j], 0) + self.Q[j]
        return {"asks": sorted(asks.items())[:n], "bids": sorted(bids.items(), reverse=True)[:n]}


_ids = itertools.count(1)


@dataclass
class Resting:
    order_id: str
    t_placed: float
    side: int
    price: float
    qty: float
    filled: float = 0.0
    cancelled: bool = False
    action: str = "sell"           # sell = exit (hit by buyers), buy = resting entry bid (hit by sellers)

    @property
    def remaining(self) -> float:
        return 0.0 if self.cancelled else max(0.0, self.qty - self.filled)


class ReplayMarket:
    """Order matching against the tape (see module docstring).

    strict=True (default; same as sim/exchange.py strict mode from the backtest review):
      * IOC: a later print at p only counts as resting at our arrival if no same-direction taker paid
        MORE than p before it inside the window (otherwise that quote was provably posted after us);
      * resting exits fill only on trade-through prints, and only `queue` of each (others are ahead)."""

    def __init__(self, game: ReplayGame, share: float = 0.5, ioc_window: float = 3.0, queue: float = 0.5,
                 strict: bool = True):
        self.g = game
        self.share, self.ioc_window, self.queue, self.strict = share, ioc_window, queue, strict
        self.left = [q * share for q in game.Q]
        self.resting: dict[str, Resting] = {}
        self._cursor = 0

    def quote(self, t: float) -> Quote:
        return self.g.quote(t)

    def book_age(self, t: float) -> float:
        return 0.0                         # the tape is always "fresh"; quotes carry their own lookback

    def ioc_buy(self, t: float, side: int, limit: float, count: float) -> list[tuple[float, float]]:
        """Returns lots [(qty, price of side)]."""
        g = self.g
        lo, hi = bisect.bisect_left(g.T, t), bisect.bisect_right(g.T, t + self.ioc_window)
        cand, worst = [], None                 # worst = highest same-direction price printed so far
        for j in range(lo, hi):
            if g.D[j] != side:
                continue
            bp = g.P[j] if side == 1 else round(1 - g.P[j], 4)
            stale_ok = not (self.strict and worst is not None and bp < worst - 1e-9)
            if worst is None or bp > worst:
                worst = bp
            if stale_ok and self.left[j] > 1e-9 and bp <= limit + 1e-9:
                cand.append((bp, j))
        cand.sort()
        lots, want = [], float(count)
        for bp, j in cand:
            if want < 1:
                break
            take = float(int(min(self.left[j], want)))
            if take <= 0:
                continue
            self.left[j] -= take
            want -= take
            lots.append((take, bp))
        return lots

    def aggressive_buy(self, t: float, side: int, limit: float, count: float) -> list[tuple[float, float]]:
        """UNDO / FLATTEN: always completes at the current side ask + 1c (impact), if within `limit`."""
        q = self.g.quote(t)
        ask = q.side_ask(side)
        if ask is None:
            m = q.mid
            if m is None:
                return []
            ask = m if side == 1 else 1 - m
        px = min(0.99, floor_c(ask + 0.01 + 1e-9))
        if px > limit + 1e-9:
            return []
        return [(float(count), px)]

    def place_resting(self, t: float, side: int, price: float, qty: float, action: str = "sell") -> str:
        oid = f"sim-r{next(_ids)}"
        self.resting[oid] = Resting(oid, t, side, price, qty, action=action)
        return oid

    def cancel(self, oid: str) -> float:
        r = self.resting.get(oid)
        if not r or r.cancelled:
            return 0.0
        rem = r.remaining
        r.cancelled = True
        return rem

    def advance(self, t: float) -> list[tuple[str, int, float, float, float, str]]:
        """Process tape up to t against our resting orders.
        Resting SELL of side s: filled by takers BUYING s at a higher price (trade-through).
        Resting BUY of side s:  filled by takers SELLING s (D == -s) at a lower price.
        Returns [(order_id, side, qty, price, fee, action)]."""
        g = self.g
        hi = bisect.bisect_right(g.T, t)
        live = [r for r in self.resting.values() if r.remaining > 0]
        out = []
        if live:
            for j in range(self._cursor, hi):
                for r in live:
                    need = r.side if r.action == "sell" else -r.side
                    if r.remaining <= 0 or g.T[j] <= r.t_placed or g.D[j] != need or self.left[j] <= 1e-9:
                        continue
                    bp = g.P[j] if r.side == 1 else 1 - g.P[j]
                    through = bp > r.price + 1e-9 if r.action == "sell" else bp < r.price - 1e-9
                    if through:
                        avail = self.left[j] * (self.queue if self.strict else 1.0)
                    elif abs(bp - r.price) <= 1e-9 and not self.strict:
                        avail = self.left[j] * self.queue
                    else:
                        continue
                    take = float(int(min(avail, r.remaining)))
                    if take <= 0:
                        continue
                    self.left[j] -= take
                    r.filled += take
                    out.append((r.order_id, r.side, take, r.price, maker_fee(take, r.price), r.action))
        self._cursor = max(self._cursor, hi)
        return out


def lots_fee(lots) -> float:
    return taker_fee_lots(lots)
