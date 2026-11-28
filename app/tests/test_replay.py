import pytest

from app.server.replay import ReplayGame, ReplayMarket, list_games

from .conftest import DATA, GAME, needs_data


@pytest.fixture(scope="module")
def game():
    return ReplayGame(DATA / GAME, stamp_lag=2.75)


@needs_data
def test_load(game):
    assert game.home_code == "SAS" and game.away_code == "LAL"
    assert game.home_ticker == "KXNBAGAME-26NOV27LALSAS-SAS"
    assert len(game.T) == 54888 and game.T == sorted(game.T)
    assert all(0 < p < 1 for p in game.P[:1000])
    assert len(game.cues) > 80
    c = game.cues[0]
    assert c.team in ("home", "away") and c.points in (1, 2, 3)
    assert any(g["game"] == GAME for g in list_games(DATA))


@needs_data
def test_quote_and_clock(game):
    t = game.cues[40].t_event
    qt = game.quote(t)
    assert qt.bid is not None and qt.ask is not None and qt.bid <= qt.ask
    assert game.quote(game.t_start - 100).mid is None
    gc = game.clock(t)
    assert 1 <= gc.period <= 4 and 0 <= gc.seconds_left <= 720
    t4 = game.start_time("Q4")
    assert game.clock(t4 + 40).period == 4


def _tape_buy_after(game, t, side=1):
    """first index after t where the taker bought `side`"""
    import bisect
    j = bisect.bisect_left(game.T, t)
    while game.D[j] != side:
        j += 1
    return j


@needs_data
def test_ioc_respects_limit_share_and_consumption(game):
    m = ReplayMarket(game, share=0.5, ioc_window=3.0)
    t = game.cues[50].t_event
    lots = m.ioc_buy(t, 1, 0.99, 10 ** 6)
    assert lots, "a marketable IOC right after a basket should find proven asks"
    assert all(p <= 0.99 for _, p in lots)
    assert [p for _, p in lots] == sorted(p for _, p in lots)            # cheapest first
    import bisect
    lo, hi = bisect.bisect_left(game.T, t), bisect.bisect_right(game.T, t + 3.0)
    proven = sum(game.Q[j] for j in range(lo, hi) if game.D[j] == 1) * 0.5
    assert sum(q for q, _ in lots) <= proven + 1e-6                      # never more than share x tape
    again = m.ioc_buy(t, 1, 0.99, 10 ** 6)
    assert sum(q for q, _ in again) < sum(q for q, _ in lots)            # liquidity is consumed once
    low = ReplayMarket(game).ioc_buy(t, 1, 0.01, 100)
    assert low == []                                                     # limit below every ask


@needs_data
def test_away_side_prices_are_complements(game):
    m = ReplayMarket(game, share=1.0)
    t = game.cues[60].t_event
    lots = m.ioc_buy(t, -1, 0.99, 50)
    import bisect
    lo, hi = bisect.bisect_left(game.T, t), bisect.bisect_right(game.T, t + 3.0)
    away_prices = {round(1 - game.P[j], 4) for j in range(lo, hi) if game.D[j] == -1}
    assert all(p in away_prices for _, p in lots)


@needs_data
def test_resting_sell_fills_on_later_taker_buys(game):
    m = ReplayMarket(game, share=0.5)
    t = game.cues[30].t_event
    j = _tape_buy_after(game, t + 1)
    px = game.P[j] - 0.02                                               # rest below a later buy print
    oid = m.place_resting(t, 1, round(px, 2), 5)
    fills = m.advance(game.T[j] + 0.001)
    assert fills and fills[0][0] == oid and fills[0][3] == round(px, 2)
    assert fills[0][4] > 0                                              # maker fee charged
    assert m.cancel(oid) == pytest.approx(5 - sum(f[2] for f in fills))


@needs_data
def test_aggressive_buy_and_cancel(game):
    m = ReplayMarket(game)
    t = game.cues[10].t_event
    lots = m.aggressive_buy(t, 1, 0.99, 100)
    assert lots and lots[0][0] == 100
    assert m.aggressive_buy(t, 1, 0.02, 100) == []
    oid = m.place_resting(t, -1, 0.99, 3)
    assert m.cancel(oid) == 3 and m.cancel(oid) == 0
