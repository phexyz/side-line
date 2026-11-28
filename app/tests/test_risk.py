from app.server.config import RiskLimits
from app.server.risk import RiskManager

BASE = dict(tap_age_s=0.2, hb_age_s=0.3, book_age_s=0.1, pnl=0.0, exposure_usd=0.0)


def armed(**kw):
    r = RiskManager(RiskLimits(**kw))
    r.arm()
    return r


def test_disarmed_by_default_and_arm():
    r = RiskManager(RiskLimits())
    assert r.check_entry(btn="HOME2", now_wall=100, **BASE)[:2] == (False, "disarmed")
    assert r.arm()[0]
    ok, why, budget = r.check_entry(btn="HOME2", now_wall=100, **BASE)
    assert ok and budget == 1000.0


def test_double_tap_and_cooldown():
    r = armed(dedupe_s=1.0)
    assert r.check_entry(btn="HOME2", now_wall=100.0, **BASE)[0]
    assert r.check_entry(btn="HOME2", now_wall=100.2, **BASE)[1] == "double_tap"
    assert r.check_entry(btn="HOME3", now_wall=100.25, **BASE)[1] == "double_tap"   # same team, other points
    assert r.check_entry(btn="AWAY2", now_wall=100.3, **BASE)[0]        # other team is fine
    assert r.check_entry(btn="HOME2", now_wall=101.3, **BASE)[0]


def test_stale_inputs():
    r = armed()
    assert r.check_entry(btn="HOME2", now_wall=1, **{**BASE, "tap_age_s": 2.0})[1] == "stale_tap"
    assert r.check_entry(btn="HOME3", now_wall=1, **{**BASE, "book_age_s": 5.0})[1] == "book_stale"
    assert r.check_entry(btn="AWAY3", now_wall=1, **{**BASE, "book_age_s": None})[1] == "book_stale"
    assert r.check_entry(btn="AWAY2", now_wall=1, **{**BASE, "hb_age_s": 3.0})[1] == "heartbeat_lost"
    assert not r.s.armed                                     # heartbeat loss disarms


def test_daily_loss_kills_and_blocks_rearm():
    r = armed(max_daily_loss_usd=500)
    ok, why, _ = r.check_entry(btn="HOME2", now_wall=1, **{**BASE, "pnl": -501})
    assert not ok and why == "killed:daily_loss" and r.s.killed
    assert r.arm()[0] is False
    r.reset_kill()
    assert r.arm()[0]


def test_exposure_and_phone_cap_budget():
    r = armed(max_usd_per_play=1000, max_open_exposure_usd=3000)
    r.set_phone_cap(250)
    assert r.check_entry(btn="HOME2", now_wall=1, **BASE)[2] == 250
    r.set_phone_cap(5000)                                    # phone can never exceed the server max
    assert r.phone_cap_usd == 1000
    assert r.check_entry(btn="HOME3", now_wall=2, **{**BASE, "exposure_usd": 2600})[2] == 400
    assert r.check_entry(btn="AWAY3", now_wall=3, **{**BASE, "exposure_usd": 3000})[1] == "exposure_cap"
    # an entry that reduces the position is not limited by exposure
    ok, _, b = r.check_entry(btn="AWAY2", now_wall=4, adds_exposure=False, **{**BASE, "exposure_usd": 3000})
    assert ok and b == 1000


def test_kill_switch_and_order_rate():
    r = armed(max_orders_per_s=2, dedupe_s=0)
    r.note_order(10.0)
    r.note_order(10.1)
    assert r.check_entry(btn="HOME2", now_wall=10.5, **BASE)[1] == "order_rate"
    assert r.check_entry(btn="HOME3", now_wall=11.5, **BASE)[0]
    r.kill("manual")
    assert r.check_entry(btn="HOME2", now_wall=20, **BASE)[1] == "killed:manual"


def test_consecutive_losses_disarm():
    r = armed(max_consecutive_losses=3)
    assert r.record_play_result(-5) is None
    assert r.record_play_result(-1) is None
    assert r.record_play_result(-2) == "consecutive_losses"
    assert not r.s.armed
    r.arm()
    r.record_play_result(-1)
    r.record_play_result(+3)                                 # a win resets the streak
    assert r.record_play_result(-1) is None


def test_seq_idempotency_memory():
    r = armed()
    r.remember("a-1", {"go": True})
    assert r.duplicate("a-1") == {"go": True} and r.duplicate("a-2") is None
