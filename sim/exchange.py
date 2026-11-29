"""Stateful Kalshi exchange replay built from the real fill tape of one game.

No historical order book exists, so liquidity is inferred from the tape (every Kalshi fill records
the taker side):
  * a fill where the taker BOUGHT side s at price p proves an ask for side s rested at p;
  * a fill where the taker SOLD side s (bought the other side) proves a bid for side s rested at p.
Our orders compete for those proven resting orders:

  IOC buy  side s, limit L, at t:  lots = fills in [t, t+ioc_window] with taker buying s at price <= L
                                   (those asks were resting when we arrived), cheapest first,
                                   each lot available x `share` (competition for the same stale quotes)
  IOC sell side s, limit L, at t:  lots = fills in [t, t+ioc_window] with taker selling s at >= L
  resting sell (exit) at A:        filled by later fills with taker buying s at > A (full lot x share)
                                   or == A (lot x share x queue)
  resting buy at B:                filled by later fills with taker selling s at < B / == B
Every lot is consumable once across all our orders (no double counting).

Prices are always "price of side s" (home YES = p, away = NO = 1-p). Kalshi nets YES and NO in one
market, so the account holds one signed position in home-YES units.
Fees: KXNBAGAME fee_type quadratic_with_maker_fees: taker ceil_cent(0.07*C*P*(1-P)) per order,
maker ceil_cent(0.0175*C*P*(1-P)) per fill event.
"""
from __future__ import annotations

import bisect
import math
import itertools
from dataclasses import dataclass, field

import numpy as np

from backtest.engine import Game, load_game, ceil_cent


def _fee(rate, contracts_prices):
    raw = sum(rate * c * p * (1 - p) for c, p in contracts_prices)
    return ceil_cent(raw) if raw > 0 else 0.0

_ids = itertools.count(1)


@dataclass
class Fill:
    t: float
    side: int        # +1 home, -1 away
    action: str      # buy | sell
    price: float     # price of `side`
    qty: float
    liquidity: str   # taker | maker
    fee: float
    order_id: int


@dataclass
class RestingOrder:
    order_id: int
    t_placed: float
    side: int
    action: str
    price: float
    qty: float
    filled: float = 0.0
    fills: list = field(default_factory=list)
    cancelled: bool = False

    @property
    def remaining(self):
        return 0.0 if self.cancelled else max(0.0, self.qty - self.filled)


class Exchange:
    def __init__(self, game: Game | str, share: float = 0.5, ioc_window: float = 3.0,
                 queue: float = 0.5, seed: int = 0, strict: bool = False,
                 taker_rate: float = 0.07, maker_rate: float = 0.0175):
        """strict=True (conservative, from the backtest review):
          * IOC: a later fill at price p only counts as liquidity resting at our arrival if no taker in the
            same direction paid MORE than p before it inside the window (otherwise that ask at p was
            provably posted after we arrived);
          * resting orders: only trade-through prints fill us, and only `queue` of them (others' bids/asks
            at our price or better are ahead of us)."""
        self.strict = strict
        self.taker_rate, self.maker_rate = taker_rate, maker_rate     # Kalshi KXNBAGAME by default
        self.g = load_game(game) if isinstance(game, str) else game
        self.T, self.P, self.Q, self.D = self.g.T, self.g.P, self.g.Q, self.g.D
        self.share, self.ioc_window, self.queue = share, ioc_window, queue
        self.left = self.Q * share                     # consumable liquidity per tape fill
        self.resting: list[RestingOrder] = []
        self.fills: list[Fill] = []
        self.cash = 0.0                                # $ (negative = spent)
        self.pos = 0.0                                 # signed contracts, home-YES units
        self.fees = 0.0
        self._cursor = 0                               # tape index processed for resting orders

    # ------------------------------------------------------------------ market data (what the app sees)
    def _i(self, t):
        return bisect.bisect_right(self.T, t)

    def quote(self, t: float, lookback: float = 60.0) -> dict:
        """Best estimate of the home-YES book at t from the tape: ask = last buyer-initiated fill,
        bid = last seller-initiated fill, last = last fill."""
        i = self._i(t) - 1
        ask = bid = last = None
        while i >= 0 and self.T[i] >= t - lookback and (ask is None or bid is None or last is None):
            if last is None:
                last = float(self.P[i])
            if self.D[i] == 1 and ask is None:
                ask = float(self.P[i])
            if self.D[i] == -1 and bid is None:
                bid = float(self.P[i])
            i -= 1
        if ask is not None and bid is not None and bid > ask:
            bid, ask = ask, bid
        mid = (ask + bid) / 2 if ask is not None and bid is not None else last
        return {"t": t, "bid": bid, "ask": ask, "last": last, "mid": mid}

    def side_quote(self, t, side):
        q = self.quote(t)
        if side == 1:
            return q["bid"], q["ask"]
        return (None if q["ask"] is None else 1 - q["ask"]), (None if q["bid"] is None else 1 - q["bid"])

    # ------------------------------------------------------------------ order entry
    def _book_side(self, side, action):
        # buying side s consumes asks of s = fills where taker bought s (D == s)
        return side if action == "buy" else -side

    def ioc(self, t: float, side: int, action: str, limit: float, qty: float | None = None,
            max_cost: float | None = None) -> list[Fill]:
        """Immediate-or-cancel limit order arriving at the matching engine at time t."""
        self.advance(t)
        oid = next(_ids)
        d = self._book_side(side, action)
        lo, hi = self._i(t), self._i(t + self.ioc_window)
        BP = self.P if side == 1 else 1.0 - self.P
        idx, worst = [], None                     # worst = most aggressive same-direction price so far
        for j in range(lo, hi):
            if self.D[j] != d:
                continue
            p = BP[j]
            stale_ok = True
            if self.strict and worst is not None:
                stale_ok = (p >= worst - 1e-9) if action == "buy" else (p <= worst + 1e-9)
            if worst is None or (p > worst if action == "buy" else p < worst):
                worst = p
            if stale_ok and self.left[j] > 1e-9 and \
                    ((p <= limit + 1e-9) if action == "buy" else (p >= limit - 1e-9)):
                idx.append(j)
        idx.sort(key=lambda j: BP[j] if action == "buy" else -BP[j])
        got, cost = [], 0.0
        want = qty if qty is not None else float("inf")
        for j in idx:
            if want <= 1e-9:
                break
            take = min(self.left[j], want)
            if max_cost is not None and action == "buy":
                take = min(take, (max_cost - cost) / BP[j])
            take = float(np.floor(take))                     # whole contracts
            if take <= 0:
                break
            self.left[j] -= take
            want -= take
            cost += take * BP[j]
            got.append((take, float(BP[j])))
        fee = _fee(self.taker_rate, got)
        out = []
        for k, (q, p) in enumerate(got):
            f = Fill(t, side, action, p, q, "taker", fee if k == 0 else 0.0, oid)
            self._book(f)
            out.append(f)
        return out

    def market_sell(self, t: float, side: int, qty: float, spread: float = 0.01,
                    impact_per_k: float = 0.005) -> list[Fill]:
        """Aggressive exit that always completes (resting bids exist that the tape never shows).
        Price = min(last trade, last seller-hit bid within 10 s) for `side`, minus `spread`, minus
        impact of `impact_per_k` per $1,000 sold. Never uses a bid older than 10 s, so a stale pre-score
        bid can't be sold into after the market has moved."""
        self.advance(t)
        if qty <= 0:
            return []
        i = self._i(t) - 1
        if i < 0:
            return []
        BP = self.P if side == 1 else 1.0 - self.P
        last = float(BP[i])
        recent_bid = None
        j = i
        while j >= 0 and self.T[j] >= t - 10.0:
            if self.D[j] == -side:
                recent_bid = float(BP[j])
                break
            j -= 1
        ref = min(last, recent_bid) if recent_bid is not None else last
        px = ref - spread - impact_per_k * (qty * ref / 1000.0)
        px = max(0.01, math.floor(round(px * 100, 6)) / 100)
        oid = next(_ids)
        f = Fill(t, side, "sell", px, float(qty), "taker", _fee(self.taker_rate, [(qty, px)]), oid)
        self._book(f)
        return [f]

    def place_resting(self, t: float, side: int, action: str, price: float, qty: float) -> RestingOrder:
        self.advance(t)
        o = RestingOrder(next(_ids), t, side, action, price, qty)
        self.resting.append(o)
        return o

    def cancel(self, t: float, order: RestingOrder):
        self.advance(t)
        order.cancelled = True

    # ------------------------------------------------------------------ time evolution
    def advance(self, t: float):
        """Process tape fills up to t against our resting orders."""
        hi = self._i(t)
        live = [o for o in self.resting if o.remaining > 0]
        if not live:
            self._cursor = hi
            return
        for j in range(self._cursor, hi):
            for o in live:
                if o.remaining <= 0 or self.T[j] <= o.t_placed:
                    continue
                bp = self.P[j] if o.side == 1 else 1.0 - self.P[j]
                # resting SELL of side s is hit by takers BUYING s; resting BUY by takers SELLING s
                need = o.side if o.action == "sell" else -o.side
                if self.D[j] != need or self.left[j] <= 1e-9:
                    continue
                if o.action == "sell":
                    through, at = bp > o.price + 1e-9, abs(bp - o.price) < 1e-9
                else:
                    through, at = bp < o.price - 1e-9, abs(bp - o.price) < 1e-9
                if not (through or at) or (self.strict and not through):
                    continue
                avail = self.left[j] * (self.queue if (self.strict or not through) else 1.0)
                take = float(np.floor(min(avail, o.remaining)))
                if take <= 0:
                    continue
                self.left[j] -= take
                o.filled += take
                f = Fill(float(self.T[j]), o.side, o.action, o.price, take, "maker",
                         _fee(self.maker_rate, [(take, o.price)]), o.order_id)
                o.fills.append(f)
                self._book(f)
        self._cursor = hi
        self.resting = [o for o in self.resting if o.remaining > 0]

    # ------------------------------------------------------------------ accounting
    def _book(self, f: Fill):
        # Book in home-YES units: buying away (NO) at p == selling home at 1-p. Because Kalshi nets
        # YES/NO in one market (each YES+NO pair pays $1), this is P&L-identical and nets automatically.
        sign = 1 if f.action == "buy" else -1
        q_home = sign * f.side * f.qty
        p_home = f.price if f.side == 1 else 1.0 - f.price
        self.cash -= q_home * p_home + f.fee
        self.pos += q_home
        self.fees += f.fee
        self.fills.append(f)

    def position_side(self):
        """(side, contracts) of the open position."""
        if abs(self.pos) < 1e-9:
            return 0, 0.0
        return (1 if self.pos > 0 else -1), abs(self.pos)

    def equity(self, t: float) -> float:
        """Mark-to-market P&L at t (home mid)."""
        q = self.quote(t)
        px = q["mid"] if q["mid"] is not None else q["last"]
        return self.cash + self.pos * px

    def settle(self) -> float:
        return self.cash + self.pos * (1.0 if self.g.home_won else 0.0)
