"""Local order book for one Kalshi market + a short quote history.

Kalshi lists both sides as BIDS (YES bids and NO bids), ascending, best level last. A NO bid at x is
a YES ask at 1-x. Prices are kept as integer cents to avoid float keys.
"""
from __future__ import annotations

import bisect
from collections import deque

from .strategy import Quote


def _c(price) -> int:
    return int(round(float(price) * 100))


class OrderBook:
    def __init__(self, ticker: str = ""):
        self.ticker = ticker
        self.yes: dict[int, float] = {}
        self.no: dict[int, float] = {}
        self.t_update: float | None = None
        self.seq: int | None = None

    # ------------------------------------------------------------ updates
    def apply_snapshot(self, yes_levels, no_levels, t: float, seq: int | None = None):
        self.yes = {_c(p): float(q) for p, q in (yes_levels or []) if float(q) > 0}
        self.no = {_c(p): float(q) for p, q in (no_levels or []) if float(q) > 0}
        self.t_update, self.seq = t, seq

    def apply_delta(self, side: str, price, delta: float, t: float, seq: int | None = None):
        book = self.yes if side == "yes" else self.no
        c = _c(price)
        q = book.get(c, 0.0) + float(delta)
        if q <= 1e-9:
            book.pop(c, None)
        else:
            book[c] = q
        self.t_update, self.seq = t, seq

    @classmethod
    def from_rest(cls, ticker: str, payload: dict, t: float) -> "OrderBook":
        ob = payload.get("orderbook_fp") or payload.get("orderbook") or {}
        b = cls(ticker)
        b.apply_snapshot(ob.get("yes_dollars") or ob.get("yes") or [], ob.get("no_dollars") or ob.get("no") or [], t)
        return b

    # ------------------------------------------------------------ reads (home YES = this ticker's YES)
    def best_bid(self) -> float | None:
        return max(self.yes) / 100 if self.yes else None

    def best_ask(self) -> float | None:
        return (100 - max(self.no)) / 100 if self.no else None

    def quote(self, t: float | None = None) -> Quote:
        return Quote(self.t_update if t is None else t, self.best_bid(), self.best_ask())

    def asks(self, side: int) -> list[tuple[float, float]]:
        """Levels at which we can BUY `side`, cheapest first: [(price of side, size)]."""
        src = self.no if side == 1 else self.yes       # buying YES lifts NO bids; buying NO lifts YES bids
        return [((100 - c) / 100, q) for c, q in sorted(src.items(), reverse=True)]

    def bids(self, side: int) -> list[tuple[float, float]]:
        """Levels at which we can SELL `side`, best first."""
        src = self.yes if side == 1 else self.no
        return [(c / 100, q) for c, q in sorted(src.items(), reverse=True)]

    def top(self, n: int = 3) -> dict:
        return {"bids": [(round(p, 2), q) for p, q in self.bids(1)[:n]],
                "asks": [(round(p, 2), q) for p, q in self.asks(1)[:n]]}


class QuoteHistory:
    """Ring buffer of quotes so a press can look up the price from just BEFORE the basket."""

    def __init__(self, maxlen: int = 4000):
        self.ts: deque = deque(maxlen=maxlen)
        self.qs: deque = deque(maxlen=maxlen)

    def push(self, q: Quote):
        if self.ts and q.t < self.ts[-1]:
            return
        if self.qs and self.qs[-1].bid == q.bid and self.qs[-1].ask == q.ask and self.qs[-1].last == q.last:
            return
        self.ts.append(q.t)
        self.qs.append(q)

    def at(self, t: float) -> Quote | None:
        i = bisect.bisect_right(self.ts, t) - 1
        return self.qs[i] if i >= 0 else (self.qs[0] if self.qs else None)

    def latest(self) -> Quote | None:
        return self.qs[-1] if self.qs else None
