"""Paper market: live Kalshi order book (public data), simulated fills, nothing is ever sent.

IOC buy of side s at limit L: walk the live asks of side s up to L, taking `share` of each level's size
(we are competing with other fast traders for the same stale quotes). Consumed size is remembered
until the next book update.
Resting sell of side s at A: filled once the live best bid of side s reaches >= A (someone is now
willing to pay our price, so our ask would have traded).
Resting buy of side s at B: filled once the live best ask of side s drops to <= B.
"""
from __future__ import annotations

import itertools

from .book import OrderBook, QuoteHistory
from .pricing import maker_fee
from .replay import Resting
from .strategy import Quote

_ids = itertools.count(1)


class PaperMarket:
    def __init__(self, book: OrderBook, history: QuoteHistory, share: float = 0.5):
        self.book, self.hist, self.share = book, history, share
        self.resting: dict[str, Resting] = {}
        self._consumed: dict[tuple[int, int], float] = {}
        self._consumed_at: float | None = None
        # WS feeds only update on changes, so a quiet book is not stale: set liveness to a callable
        # returning True while the feed is connected (REST polling refreshes t_update every poll).
        self.liveness = None

    def quote(self, t: float) -> Quote:
        q = self.hist.at(t)
        return q if q is not None else self.book.quote(t)

    def book_age(self, t: float) -> float | None:
        if self.book.t_update is None:
            return None
        if self.liveness is not None:
            return 0.0 if self.liveness() else None
        return max(0.0, t - self.book.t_update)

    def _reset_if_new_book(self):
        if self._consumed_at != self.book.t_update:
            self._consumed, self._consumed_at = {}, self.book.t_update

    def ioc_buy(self, t: float, side: int, limit: float, count: float) -> list[tuple[float, float]]:
        self._reset_if_new_book()
        lots, want = [], float(count)
        for px, size in self.book.asks(side):
            if px > limit + 1e-9 or want < 1:
                break
            key = (side, int(round(px * 100)))
            avail = size * self.share - self._consumed.get(key, 0.0)
            take = float(int(min(avail, want)))
            if take <= 0:
                continue
            self._consumed[key] = self._consumed.get(key, 0.0) + take
            want -= take
            lots.append((take, px))
        return lots

    def aggressive_buy(self, t: float, side: int, limit: float, count: float) -> list[tuple[float, float]]:
        self._reset_if_new_book()
        lots, want = [], float(count)
        for px, size in self.book.asks(side):
            if px > limit + 1e-9 or want <= 0:
                break
            take = min(size, want)
            want -= take
            lots.append((take, px))
        return lots

    def place_resting(self, t: float, side: int, price: float, qty: float, action: str = "sell") -> str:
        oid = f"paper-r{next(_ids)}"
        self.resting[oid] = Resting(oid, t, side, price, qty, action=action)
        return oid

    def cancel(self, oid: str) -> float:
        r = self.resting.get(oid)
        if not r or r.cancelled:
            return 0.0
        rem = r.remaining
        r.cancelled = True
        return rem

    def advance(self, t: float):
        out = []
        for r in self.resting.values():
            if r.remaining <= 0 or self.book.t_update is None or self.book.t_update <= r.t_placed:
                continue
            if r.action == "sell":
                bids = self.book.bids(r.side)
                hit = bool(bids) and bids[0][0] >= r.price - 1e-9
            else:
                asks = self.book.asks(r.side)
                hit = bool(asks) and asks[0][0] <= r.price + 1e-9
            if hit:
                take = r.remaining
                r.filled += take
                out.append((r.order_id, r.side, take, r.price, maker_fee(take, r.price), r.action))
        return out
