"""Kalshi V2 order bodies (POST /trade-api/v2/portfolio/events/orders).

V1 order writes are gone (410 deprecated_v1_order_endpoint), so there is no `action`, `yes_price` or
`buy_max_cost`. The V2 body has a single YES-book `side`:
    bid = buy YES,  ask = sell YES (= buy NO at 1 - price).
A price cap is an immediate_or_cancel limit: it fills against resting orders at THEIR prices, never
worse than `price`, and the remainder is cancelled. Worst-case cost = count*cap + taker fee.

Everything trades on the HOME team's ticker:
    buy home YES at <= L      -> {side: bid, price: L}
    buy home NO  at <= L      -> {side: ask, price: 1-L}      (sell YES at >= 1-L)
    sell home YES at >= L     -> {side: ask, price: L}
    sell home NO  at >= L     -> {side: bid, price: 1-L}
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

from .pricing import fmt_count, fmt_price

_COID_OK = re.compile(r"^[A-Za-z0-9_\-:+=/]{1,64}$")


def yes_book(side: int, action: str, price: float) -> tuple[str, float]:
    """Map (side +1/-1, buy/sell, price of that side) -> (V2 book side, YES price)."""
    if action not in ("buy", "sell"):
        raise ValueError(action)
    direction = side if action == "buy" else -side          # +1 = adds home-YES exposure
    yes_price = price if side == 1 else round(1 - price, 4)
    return ("bid" if direction == 1 else "ask"), yes_price


def make_coid(session: str, seq: int | str, tag: str = "e") -> str:
    coid = f"cs-{session}-{tag}{seq}"
    if not _COID_OK.match(coid):
        raise ValueError(f"bad client_order_id {coid!r}")
    return coid


@dataclass(frozen=True)
class OrderTemplate:
    """Pre-built order skeleton; a press fills in price / count / client_order_id only."""
    ticker: str
    side: int                    # +1 home YES, -1 home NO
    action: str = "buy"
    time_in_force: str = "immediate_or_cancel"
    stp: str = "maker"           # cancel our own resting exit instead of our new entry
    reduce_only: bool = False
    post_only: bool = False

    def body(self, price: float, count: float, coid: str, expiration_time: int | None = None) -> dict:
        book_side, yes_px = yes_book(self.side, self.action, price)
        b = {"ticker": self.ticker, "side": book_side, "count": fmt_count(count),
             "price": fmt_price(yes_px), "time_in_force": self.time_in_force,
             "self_trade_prevention_type": self.stp, "client_order_id": coid}
        if self.reduce_only:
            if self.time_in_force != "immediate_or_cancel":
                raise ValueError("reduce_only is only accepted with immediate_or_cancel")
            b["reduce_only"] = True
        if self.post_only:
            b["post_only"] = True
        if self.time_in_force == "good_till_canceled":
            b["cancel_order_on_pause"] = True
            if expiration_time is not None:
                b["expiration_time"] = int(expiration_time)
        return b


def entry_template(home_ticker: str, side: int) -> OrderTemplate:
    return OrderTemplate(home_ticker, side, "buy", "immediate_or_cancel", "maker")


def exit_template(home_ticker: str, side: int) -> OrderTemplate:
    """Passive exit of a `side` position: post-only GTC sell, cancelled on pause, with an expiry."""
    return OrderTemplate(home_ticker, side, "sell", "good_till_canceled", "maker", post_only=True)


def rest_template(home_ticker: str, side: int) -> OrderTemplate:
    """Passive entry for the unspent budget after the IOC: post-only GTC BUY of `side`, cancelled on
    pause, short expiry (the engine also cancels it after rest_s or on the next tap / UNDO)."""
    return OrderTemplate(home_ticker, side, "buy", "good_till_canceled", "maker", post_only=True)


def flatten_template(home_ticker: str, buy_side: int) -> OrderTemplate:
    """Aggressive reduce-only IOC that buys `buy_side` to reduce the opposite position.
    STP 'maker': if it would cross one of our own resting orders, Kalshi cancels the RESTING order and
    the flatten still executes ('taker_at_cross' would cancel the flatten itself)."""
    return OrderTemplate(home_ticker, buy_side, "buy", "immediate_or_cancel", "maker",
                         reduce_only=True)


def build_templates(home_ticker: str) -> dict:
    return {"entry": {s: entry_template(home_ticker, s) for s in (1, -1)},
            "exit": {s: exit_template(home_ticker, s) for s in (1, -1)},
            "rest": {s: rest_template(home_ticker, s) for s in (1, -1)},
            "flatten": {s: flatten_template(home_ticker, s) for s in (1, -1)}}


def expiry(seconds_from_now: float, now: float | None = None) -> int:
    return int((now or time.time()) + seconds_from_now) + 1
