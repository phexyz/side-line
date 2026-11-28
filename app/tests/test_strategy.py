import pytest

from app.server.config import StrategyParams
from app.server.fairvalue import expected_price_after
from app.server.pricing import taker_fee
from app.server.strategy import (GameClock, Quote, compute_limit, decide, exit_target, flatten_limit,
                                 room_contracts)

P = StrategyParams()
LATE = GameClock(4, 150.0, "test")
EARLY = GameClock(1, 700.0, "test")


def q(bid, ask):
    return Quote(0.0, bid, ask)


def test_home_three_late_goes_and_respects_caps():
    d = decide("HOME3", q(0.49, 0.50), LATE, 0, 1000.0, P)
    assert d.go and d.side == 1 and d.points == 3
    fair_home, jump = expected_price_after(0.495, True, 3, 4, 150.0)
    assert d.fair == pytest.approx(fair_home, abs=1e-4)
    assert d.limit <= 0.50 + P.chase * abs(jump) + 1e-9            # chase cap
    assert d.fair - d.limit - 0.07 * d.limit * (1 - d.limit) >= P.min_edge - 1e-9   # edge floor
    assert d.limit >= 0.50                                         # never below the ask
    assert d.count * d.limit + taker_fee(d.count, d.limit) <= 1000.0 + 1e-9
    assert d.worst_cost <= 1000.0 and d.edge_c > 0


def test_away_is_mirror_of_home():
    h = decide("HOME2", q(0.39, 0.40), LATE, 0, 500.0, P)
    a = decide("AWAY2", q(0.60, 0.61), LATE, 0, 500.0, P)       # away side priced 1-0.61 / 1-0.60
    assert h.go and a.go and a.side == -1
    assert a.ask_pre == pytest.approx(0.40) and a.limit == pytest.approx(h.limit)
    assert a.fair == pytest.approx(h.fair, abs=1e-6) and a.count == h.count


def test_skips():
    assert decide("HOME1", q(0.49, 0.50), LATE, 0, 1000, P).reason == "ft_disabled"
    assert decide("HOME2", None, LATE, 0, 1000, P).reason == "no_quote"
    assert decide("HOME2", q(0.97, 0.98), LATE, 0, 1000, P).reason == "price_out_of_range"
    assert decide("HOME2", q(0.49, 0.50), EARLY, 0, 1000, P).reason == "move_too_small"   # Q1 2-pointer ~3c < 4c
    assert decide("NOPE", q(0.49, 0.50), LATE, 0, 1000, P).reason == "bad_button"
    assert decide("HOME3", q(0.49, 0.50), GameClock(source="espn:pre"), 0, 1000, P).reason == "game_not_live"
    assert decide("HOME3", q(0.49, 0.50), LATE, 0, 0.3, P).reason == "budget"
    wide = decide("HOME3", q(0.30, 0.62), LATE, 0, 1000, P)          # ask already above fair-edge
    assert not wide.go and wide.reason == "no_edge"


def test_free_throws_when_enabled():
    p = StrategyParams(trade_ft=True, min_move=0.0, min_edge=0.0)
    d = decide("AWAY1", q(0.49, 0.50), GameClock(4, 30.0, "t"), 0, 100, p)
    assert d.reason in ("go", "no_edge")


def test_inventory_cap_and_netting():
    assert room_contracts(0, 1, 2000) == 2000
    assert room_contracts(1500, 1, 2000) == 500          # same direction shrinks
    assert room_contracts(1500, -1, 2000) == 3500        # opposite direction nets first
    assert room_contracts(-2500, -1, 2000) == 0
    d = decide("HOME3", q(0.49, 0.50), LATE, 1990, 1000, P)
    assert d.go and d.count == 10
    assert decide("HOME3", q(0.49, 0.50), LATE, 2000, 1000, P).reason == "no_room"


def test_fallback_clock_is_conservative_and_flagged():
    d = decide("HOME3", q(0.49, 0.50), GameClock(), 0, 1000, P)
    assert d.clock_source == "fallback" and d.period == P.fallback_period
    late = decide("HOME3", q(0.49, 0.50), LATE, 0, 1000, P)
    assert (d.move or 0) < late.move


def test_compute_limit_edges():
    assert compute_limit(0.50, 0.60, 0.10, StrategyParams(chase=0.3, min_edge=0.02)) == 0.53
    assert compute_limit(0.50, 0.53, 0.03, StrategyParams(chase=1.0, min_edge=0.02)) is None   # fee+edge eat it
    assert compute_limit(0.95, 0.99, 0.04, StrategyParams(pmax=0.96)) is not None


def test_exit_target_and_flatten():
    assert exit_target(0.50, 0.58, StrategyParams(target_frac=1.0)) == 0.58
    assert exit_target(0.50, 0.58, StrategyParams(target_frac=0.5)) == 0.54
    assert exit_target(0.50, 0.50, P) == 0.51            # at least 1c
    assert exit_target(0.985, 1.2, P) == 0.99
    assert flatten_limit(0, q(0.5, 0.51), 0.05) is None
    side, lim = flatten_limit(300, q(0.50, 0.51), 0.05)   # long YES: buy NO at <= (1-.50)+.05
    assert side == -1 and lim == pytest.approx(0.55)
    side, lim = flatten_limit(-300, q(0.50, 0.51), 0.05)
    assert side == 1 and lim == pytest.approx(0.56)
