"""Simulator-champion logic ported into the app: resting entry bid, dead-game filter, late sizing,
pending bids counted against the inventory cap."""
import asyncio

from app.server.config import StrategyParams
from app.server.strategy import GameClock, Quote, decide, dead_game, rest_count

from .test_engine import engine_at_basket, needs_data, run

Q = Quote(0.0, 0.54, 0.55, 0.55)


def clock(period=2, secs=300.0, home=50, away=50):
    return GameClock(period, secs, "replay", home, away)


def test_rest_bid_planned_only_for_big_jumps():
    p = StrategyParams()
    big = decide("HOME3", Q, clock(4, 60.0), 0.0, 1000.0, p)          # late three: large expected jump
    assert big.go and big.rest_ok and big.rest_price == round(big.limit - p.rest_off, 2)
    assert big.limit >= big.ask_pre + p.rest_min_over - 1e-9
    small = decide("HOME2", Q, clock(1, 700.0), 0.0, 1000.0, p)       # early two: small jump
    assert not small.go or not small.rest_ok
    off = decide("HOME3", Q, clock(4, 60.0), 0.0, 1000.0, StrategyParams(rest_s=0))
    assert off.go and not off.rest_ok


def test_dead_game_filter():
    p = StrategyParams()
    # home down 4 with 10 s left, scores a 3: still behind -> dead
    assert dead_game("home", 3, clock(4, 10.0, 96, 100), p)
    d = decide("HOME3", Q, clock(4, 10.0, 96, 100), 0.0, 1000.0, p)
    assert not d.go and d.reason == "dead_game"
    # same basket ties or leads -> live
    assert not dead_game("home", 3, clock(4, 10.0, 98, 100), p)
    # more time left -> not filtered
    assert not dead_game("home", 3, clock(4, 60.0, 96, 100), p)
    # score unknown -> never filter
    assert not dead_game("home", 3, GameClock(4, 10.0, "espn"), p)
    assert not dead_game("home", 3, clock(4, 10.0, 96, 100), StrategyParams(end_s=0))


def test_late_multiplier_scales_size_and_inventory():
    p1, p3 = StrategyParams(late_mult=1.0), StrategyParams(late_mult=3.0)
    d1 = decide("HOME3", Q, clock(4, 300.0), 0.0, 3000.0, p1)
    d3 = decide("HOME3", Q, clock(4, 300.0), 0.0, 3000.0, p3)
    assert d1.go and d3.go and d3.late and d3.count > d1.count
    early = decide("HOME3", Q, clock(2, 300.0), 0.0, 3000.0, p3)
    assert not early.late and early.worst_cost <= 1000.0 + 1e-9        # base $ cap outside late periods
    assert d3.worst_cost > 2000.0


def test_pending_rest_counts_against_inventory():
    p = StrategyParams(inv_cap=2000.0)
    # position passed to decide includes pending resting bids: 1990 pending home -> only 10 more allowed
    d = decide("HOME3", Q, clock(4, 60.0), 1990.0, 1000.0, p)
    assert d.go and d.count <= 10


def test_rest_count_respects_budget_and_room():
    p = StrategyParams()
    assert rest_count(1000.0, 1000.0, 0.5, 5000, p) == 0              # budget spent
    n = rest_count(1000.0, 400.0, 0.5, 5000, p)
    assert 0 < n <= 1200 and n * 0.5 <= 600
    assert rest_count(1000.0, 0.0, 0.5, 30, p) == 30                   # inventory room binds


@needs_data
def test_rest_bid_lifecycle_in_replay(tmp_path):
    async def go():
        e, cue = await engine_at_basket(tmp_path, params=StrategyParams(rest_s=3.0, rest_min_over=0.0))
        e.risk.arm()
        ack = await e.on_fire(None, f"{cue.team.upper()}{cue.points}", "c-1", None, recv_wall=e.clock.now())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        pl = e.plays.get(ack["play"])
        if ack.get("rest"):
            assert pl is not None and pl.rest_price == ack["rest_price"]
            assert abs(e.pending_rest()) <= ack["rest"] + 1e-9
        for _ in range(20):                       # 5 s > rest_s: the bid must be gone
            e.clock.t += 0.25
            await e._tick()
            await asyncio.sleep(0)
        assert all(p.rest_oid is None for p in e.plays.values())
        assert e.pending_rest() == 0
        rest_fills = [f for f in e.ledger.fills if f.kind == "entry_rest"]
        assert all(f.action == "buy" and f.liquidity == "maker" for f in rest_fills)
        if rest_fills and pl is not None:
            assert pl.qty >= sum(f.qty for f in rest_fills)
        # UNDO after everything: never leaves a resting bid behind
        await e.undo()
        assert all(p.rest_oid is None for p in e.plays.values())
        e.log.close()
    run(go())


def test_merged_exit_price_floors_at_ask():
    from app.server.strategy import merged_exit_price
    p = StrategyParams()
    assert merged_exit_price(0.62, 0.58, p) == 0.62            # market below fair: offer at fair
    assert merged_exit_price(0.62, 0.66, p) == 0.66            # market already above fair: offer at the market
    assert merged_exit_price(0.62, None, p) == 0.62
    assert merged_exit_price(0.62, 0.66, StrategyParams(ask_off=-9)) == 0.62   # floor disabled


@needs_data
def test_merged_exit_covers_whole_side_and_reprices(tmp_path):
    async def go():
        e, cue = await engine_at_basket(tmp_path, params=StrategyParams(rest_s=0))
        e.risk.arm()
        await e.on_fire(None, f"{cue.team.upper()}{cue.points}", "m-1", None, recv_wall=e.clock.now())
        for _ in range(3):
            await asyncio.sleep(0)
        open_exits = [p for p in e.plays.values() if p.exit_oid]
        assert len(open_exits) <= 1                                  # never more than one resting exit
        if open_exits:
            pl = open_exits[0]
            side, held = e.ledger.side_qty()
            assert side == pl.side and abs(pl.exit_qty - int(held)) < 1  # sized to the whole side position
            assert pl.next_reprice is not None
        for _ in range(12):                                          # reprice ticks keep <= 1 exit alive
            e.clock.t += 0.5
            await e._tick()
            await asyncio.sleep(0)
            assert sum(1 for p in e.plays.values() if p.exit_oid) <= 1
        e.log.close()
    run(go())


@needs_data
def test_undo_ignores_reoffer_pseudo_plays(tmp_path):
    async def go():
        e, cue = await engine_at_basket(tmp_path, params=StrategyParams(rest_s=0))
        e.risk.arm()
        btn = f"{cue.team.upper()}{cue.points}"
        await e.on_fire(None, btn, "u-1", None, recv_wall=e.clock.now())
        for _ in range(3):
            await asyncio.sleep(0)
        real = [p for p in e.plays.values() if not p.skip]
        side = real[0].side if real else None
        # simulate a skip re-offer after the real play
        if side is not None and e.ledger.side_qty()[1] >= 1:
            await e._skip_reoffer(side, 2, e.game_clock(e.clock.now()))
            assert any(p.skip for p in e.plays.values())
            r = await e.undo()
            assert r.get("play") == real[-1].id                     # undo targets the real tap
        e.log.close()
    run(go())


def test_fresh_late_tap_relaxes_rest_gate():
    p = StrategyParams()
    q = Quote(0.0, 0.54, 0.55, 0.55)
    # find a late play whose limit sits between ask+1c and ask+2c so only the relaxed gate posts the bid
    for secs in range(700, 0, -20):
        d_unknown = decide("HOME2", q, clock(4, float(secs)), 0.0, 1000.0, p, mid_lag=None)
        if d_unknown.go and d_unknown.ask_pre + 0.01 - 1e-9 <= d_unknown.limit < d_unknown.ask_pre + 0.02 - 1e-9:
            break
    else:
        return                                     # model never lands in the band for this quote
    assert not d_unknown.rest_ok                               # unknown freshness: base 2c gate
    fresh = decide("HOME2", q, clock(4, float(secs)), 0.0, 1000.0, p, mid_lag=0.545)   # no pre-move
    assert fresh.rest_ok                                       # fresh late tap: 1c gate
    stale = decide("HOME2", q, clock(4, float(secs)), 0.0, 1000.0, p, mid_lag=0.40)    # already repriced
    assert not stale.rest_ok
    early = decide("HOME2", q, clock(2, float(secs)), 0.0, 1000.0, p, mid_lag=0.545)
    assert not early.late
