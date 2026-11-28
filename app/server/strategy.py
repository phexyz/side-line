"""Strategy decision: pure functions, no I/O (so it is unit-testable and identical in every mode).

On a press (team, points):
    pre    = home-YES quote just BEFORE the basket (quote at press time - reaction)
    fair   = model.fair_value.expected_price_after(mid_pre, ...)  -> fair price of the scorer's side
    move   = |expected jump|
    limit  = floor_cent(min(fair - taker_fee(limit) - min_edge,  ask_pre + chase*move,  pmax))
    size   = min(cap_usd / limit, room under the net inventory cap)        (whole contracts)
    order  = ONE immediate-or-cancel limit buy of the scorer's side (never pays above `limit`)
Exit (after the fill): rest a post-only maker sell at vwap + target_frac*(fair - vwap) for H seconds,
then HOLD the rest (maker_hold, the default): a later tap for the other team nets it for free because a
YES and a NO in one market pay exactly $1, and anything left settles at the final buzzer.

Sides: +1 = home YES, -1 = home NO (economically "away wins"). Everything trades on the HOME ticker
so opposite-team taps net against each other inside one Kalshi market.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, asdict

from .config import StrategyParams
from .fairvalue import expected_price_after
from .pricing import floor_c, ceil_c, taker_fee, fee_per_contract, PMIN, PMAX

BUTTONS = {
    "HOME2": ("home", 2), "HOME3": ("home", 3), "HOME1": ("home", 1),
    "AWAY2": ("away", 2), "AWAY3": ("away", 3), "AWAY1": ("away", 1),
}


@dataclass
class Quote:
    """Home-YES top of book. Any field may be None if unknown."""
    t: float
    bid: float | None
    ask: float | None
    last: float | None = None

    @property
    def mid(self) -> float | None:
        if self.bid is not None and self.ask is not None:
            return (self.bid + self.ask) / 2
        if self.last is not None:
            return self.last
        return self.bid if self.ask is None else self.ask

    def side_ask(self, side: int) -> float | None:
        """Best price at which we can BUY `side` (+1 home YES, -1 home NO)."""
        if side == 1:
            return self.ask
        return None if self.bid is None else round(1 - self.bid, 4)

    def side_bid(self, side: int) -> float | None:
        if side == 1:
            return self.bid
        return None if self.ask is None else round(1 - self.ask, 4)


@dataclass
class GameClock:
    period: int | None = None
    seconds_left: float | None = None      # in the current period
    source: str = "none"                  # espn | replay | manual | none
    home_score: int | None = None
    away_score: int | None = None

    def known(self) -> bool:
        return self.period is not None and self.seconds_left is not None


@dataclass
class Decision:
    go: bool
    reason: str
    btn: str
    side: int = 0                  # +1 buy home YES, -1 buy home NO
    points: int = 0
    mid_pre: float | None = None
    ask_pre: float | None = None   # price of the scorer's side
    fair: float | None = None      # fair price of the scorer's side after the basket
    move: float | None = None
    limit: float | None = None     # IOC limit, price of the scorer's side
    count: int = 0
    worst_cost: float = 0.0        # count*limit + taker fee
    edge_c: float | None = None    # fair - limit - fee/contract, cents (worst case: all at limit)
    period: int | None = None
    seconds_left: float | None = None
    clock_source: str = "none"
    late: bool = False             # period >= late_period: sizes scaled by late_mult
    rest_ok: bool = False          # post the unspent budget as a resting bid after the IOC
    rest_price: float | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def compute_limit(ask: float, fair: float, move: float, p: StrategyParams) -> float | None:
    """Highest cent price satisfying both the chase cap and the edge floor; None if below the ask."""
    lim = floor_c(min(ask + p.chase * move, fair - fee_per_contract(fair) - p.min_edge, p.pmax, PMAX))
    # tighten until the edge holds at the actual (rounded-up) fee for a single contract-equivalent
    while lim >= PMIN and fair - lim - fee_per_contract(lim) < p.min_edge - 1e-9:
        lim = round(lim - 0.01, 2)
    if lim < max(PMIN, p.pmin) - 1e-9 or lim < ask - 1e-9:
        return None
    return lim


def room_contracts(position: float, side: int, inv_cap: float) -> float:
    """How many contracts of `side` we may buy under the net inventory cap.
    position is signed home-YES contracts. Buying the opposite of what we hold nets first."""
    if position == 0 or (position > 0) == (side > 0):
        return max(0.0, inv_cap - abs(position))
    return inv_cap + abs(position)


def is_late(period: int | None, p: StrategyParams) -> bool:
    return period is not None and period >= p.late_period


def dead_game(team: str, pts: int, clock: GameClock, p: StrategyParams) -> bool:
    """Q4/OT with <= end_s left and the basket still leaves the scorer behind: the market barely moves,
    but the score-blind fair-value model predicts a big jump (simulator round-2 finding)."""
    if p.end_s <= 0 or not clock.known() or clock.period < 4 or clock.seconds_left > p.end_s:
        return False
    if clock.home_score is None or clock.away_score is None:
        return False
    margin = clock.home_score - clock.away_score
    margin = margin if team == "home" else -margin
    return margin + pts < 0


def decide(btn: str, quote_pre: Quote | None, clock: GameClock, position: float, budget_usd: float,
           p: StrategyParams, mid_lag: float | None = None) -> Decision:
    """Pure entry decision for one button press.

    budget_usd: dollars the risk manager allows for this play (already min of per-play cap,
    phone cap and exposure room, and already scaled by late_mult for late plays).
    position: signed home-YES contracts INCLUDING our own pending resting bids (inventory cap).
    mid_lag: home mid fresh_lag_s before quote_pre (freshness test for late taps); None = unknown.
    """
    if btn not in BUTTONS:
        return Decision(False, "bad_button", btn)
    team, pts = BUTTONS[btn]
    side = 1 if team == "home" else -1
    d = Decision(False, "", btn, side=side, points=pts)
    if pts == 1 and not p.trade_ft:
        d.reason = "ft_disabled"
        return d
    mid = quote_pre.mid if quote_pre else None
    if mid is None:
        d.reason = "no_quote"
        return d
    d.mid_pre = round(mid, 4)
    if not (p.mid_min <= mid <= p.mid_max):
        d.reason = "price_out_of_range"
        return d
    if not clock.known() and clock.source in ("espn:pre", "espn:post"):
        d.reason = "game_not_live"              # ESPN says the game has not started / is over
        return d
    if clock.known():
        period, secs, src = clock.period, clock.seconds_left, clock.source
    else:
        period, secs, src = p.fallback_period, p.fallback_clock_s, "fallback"
    d.period, d.seconds_left, d.clock_source = period, secs, src
    if dead_game(team, pts, clock, p):
        d.reason = "dead_game"
        return d
    d.late = is_late(period, p)
    mult = p.late_mult if d.late else 1.0
    fair_home, jump = expected_price_after(mid, side == 1, pts, period, secs)
    fair = fair_home if side == 1 else 1 - fair_home
    move = abs(jump)
    ask = quote_pre.side_ask(side)
    if ask is None:                         # one-sided book: assume a 1c spread around the mid
        ask = ceil_c((mid if side == 1 else 1 - mid) + 0.005)
    d.fair, d.move, d.ask_pre = round(fair, 4), round(move, 4), round(ask, 4)
    if move < p.min_move:
        d.reason = "move_too_small"
        return d
    lim = compute_limit(ask, fair, move, p)
    if lim is None:
        d.reason = "no_edge"
        return d
    d.limit = lim
    room = room_contracts(position, side, p.inv_cap * mult)
    budget = min(budget_usd, p.cap_usd * mult)
    count = int(math.floor(min(budget / lim, room) + 1e-9))
    # keep worst-case cash (incl. fee) inside the budget
    while count > 0 and count * lim + taker_fee(count, lim) > budget + 1e-9:
        count -= 1
    if count < 1:
        d.reason = "no_room" if room < 1 else "budget"
        return d
    d.count = count
    d.worst_cost = round(count * lim + taker_fee(count, lim), 2)
    d.edge_c = round((fair - lim - taker_fee(count, lim) / count) * 100, 2)
    d.go, d.reason = True, "go"
    if p.rest_s > 0:
        rp = round(lim - p.rest_off, 2)
        d.rest_price = rp
        gate = p.rest_min_over
        if d.late and mid_lag is not None:
            premove = (mid - mid_lag) * (1 if side == 1 else -1)     # how far the scorer side already moved
            if premove <= p.fresh_max_premove * move + 1e-9:          # market hasn't repriced yet: fresh tap
                gate = p.late_rest_min_over
        d.rest_ok = lim >= ask + gate - 1e-9 and rp >= max(PMIN, p.pmin) - 1e-9
    return d


def rest_count(budget_usd: float, spent_usd: float, rest_price: float, room_left: float,
               p: StrategyParams) -> int:
    """Contracts for the resting bid: the unspent budget (x rest_frac) at rest_price, within the
    remaining inventory room, keeping worst-case cash incl. the (maker) fee inside the budget."""
    left = max(0.0, budget_usd - spent_usd) * p.rest_frac
    n = int(math.floor(min(left / rest_price, room_left) + 1e-9)) if rest_price > 0 else 0
    while n > 0 and n * rest_price + taker_fee(n, rest_price) > left + 1e-9:
        n -= 1
    return max(0, n)


def merged_exit_price(fair: float, side_ask: float | None, p: StrategyParams) -> float:
    """Merged exit: fair + exit_off, but never below the side's current ask + ask_off (if the market has
    already repriced past our fair, selling at fair would be lifted below the market)."""
    px = fair + p.exit_off
    if p.ask_off > -1 and side_ask is not None:
        px = max(px, side_ask + p.ask_off)
    return min(PMAX, max(PMIN, ceil_c(px - 1e-9)))


def exit_target(vwap: float, fair: float, p: StrategyParams) -> float:
    """Resting maker exit price for the scorer's side."""
    return min(PMAX, max(PMIN, ceil_c(vwap + max(0.01, p.target_frac * (fair - vwap)))))


def flatten_limit(position: float, quote: Quote, slip: float) -> tuple[int, float] | None:
    """(side_to_buy, limit) for an aggressive IOC reduce-only exit of a signed home-YES position.
    Long home YES -> buy NO (= sell YES); short -> buy YES."""
    if abs(position) < 0.01:
        return None
    side = -1 if position > 0 else 1
    ask = quote.side_ask(side)
    mid = quote.mid
    if ask is None:
        if mid is None:
            return None
        ask = mid if side == 1 else 1 - mid
    return side, min(PMAX, max(PMIN, ceil_c(ask + slip)))
