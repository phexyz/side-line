import asyncio
import json

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from app.server.brokers import LiveBroker
from app.server.config import RiskLimits, Settings, StrategyParams
from app.server.engine import Engine
from app.server.jsonlog import JsonlLog
from app.server.kalshi_auth import KalshiSigner, verify
from app.server.kalshi_client import KalshiREST
from app.server.ledger import Fill, Ledger
from app.server.orders import entry_template
from app.server.rehearse import ManualClock, run_game

from .conftest import DATA, GAME, needs_data


def settings(tmp_path, **env):
    s = Settings.from_env({"MODE": "replay", "APP_TOKEN": "t", **env})
    s.data_dir, s.log_dir = DATA, tmp_path
    return s


async def engine_at_basket(tmp_path, cue_idx=None, params=None):
    s = settings(tmp_path)
    e = Engine(s, params or StrategyParams(), RiskLimits(), jlog=JsonlLog(tmp_path))
    await e.select(GAME, start="Q4")
    g = e.game
    cue = next(c for c in g.cues if c.period == 4 and c.points >= 2) if cue_idx is None else g.cues[cue_idx]
    e.clock = ManualClock(cue.t_event + 0.3)
    return e, cue


def run(coro):
    return asyncio.run(coro)


@needs_data
def test_press_requires_arm_then_fills(tmp_path):
    async def go():
        e, cue = await engine_at_basket(tmp_path)
        btn = f"{cue.team.upper()}{cue.points}"
        t = e.clock.now()
        a = await e.on_fire(None, btn, "s-1", None, recv_wall=t)
        assert not a["go"] and a["reason"] == "disarmed"
        e.risk.arm()
        a = await e.on_fire(None, btn, "s-2", None, recv_wall=t + 0.01)
        assert a["go"], a
        assert a["filled"] > 0 and a["vwap"] <= a["limit"] + 1e-9
        side = 1 if cue.team == "home" else -1
        assert e.ledger.position == pytest.approx(side * a["filled"])
        # idempotent retry of the same seq returns the same answer and sends nothing new
        n = e.ledger.n_fills
        a2 = await e.on_fire(None, btn, "s-2", None, recv_wall=t + 0.02)
        assert a2["dup"] and e.ledger.n_fills == n
        # double tap (new seq, same button, within dedupe window)
        a3 = await e.on_fire(None, btn, "s-3", None, recv_wall=t + 0.2)
        assert a3["reason"] == "double_tap"
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert any(p.exit_oid for p in e.plays.values())        # maker exit posted
        e.log.close()
    run(go())


@needs_data
def test_undo_flattens_last_play_and_kill_blocks(tmp_path):
    async def go():
        e, cue = await engine_at_basket(tmp_path)
        e.risk.arm()
        btn = f"{cue.team.upper()}{cue.points}"
        a = await e.on_fire(None, btn, "u-1", None, recv_wall=e.clock.now())
        assert a["filled"] > 0
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        u = await e.undo()
        assert u["ok"] and u["qty"] == pytest.approx(a["filled"])
        assert e.ledger.position == pytest.approx(0)
        assert all(p.exit_oid is None for p in e.plays.values())
        await e.kill("test")
        b = await e.on_fire(None, "HOME3", "u-2", None, recv_wall=e.clock.now() + 5)
        assert b["reason"].startswith("killed")
        e.log.close()
    run(go())


@needs_data
def test_exit_timeout_holds_inventory_for_maker_hold(tmp_path):
    async def go():
        e, cue = await engine_at_basket(tmp_path, params=StrategyParams(H=5.0))
        e.risk.arm()
        await e.on_fire(None, f"{cue.team.upper()}{cue.points}", "h-1", None, recv_wall=e.clock.now())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        pos0 = e.ledger.position
        for _ in range(40):
            e.clock.t += 0.25
            await e._tick()
        assert all(p.exit_oid is None for p in e.plays.values())        # exit cancelled after H
        assert all(p.rest_oid is None for p in e.plays.values())        # resting bid gone after rest_s
        rest_added = sum(f.qty for f in e.ledger.fills if f.kind == "entry_rest")
        # only the resting entry bid may add; nothing is ever taker-sold
        assert abs(e.ledger.position) <= abs(pos0) + rest_added + 1e-9
        assert not any(f.kind == "timeout_exit" for f in e.ledger.fills)
        e.log.close()
    run(go())


def test_live_mode_refused_without_all_gates(tmp_path):
    with pytest.raises(RuntimeError, match="LIVE_TRADING"):
        Engine(settings(tmp_path, MODE="live"), StrategyParams(), RiskLimits(), jlog=JsonlLog(tmp_path))
    s = settings(tmp_path, MODE="live", LIVE_TRADING="1")
    with pytest.raises(RuntimeError, match="KALSHI_ENV"):
        Engine(s, StrategyParams(), RiskLimits(), jlog=JsonlLog(tmp_path))
    s = settings(tmp_path, MODE="live", LIVE_TRADING="1", KALSHI_ENV="demo")
    with pytest.raises(RuntimeError, match="KALSHI_KEY_ID"):
        Engine(s, StrategyParams(), RiskLimits(), jlog=JsonlLog(tmp_path))
    s = settings(tmp_path, MODE="live", LIVE_TRADING="1", KALSHI_ENV="prod", KALSHI_KEY_ID="k",
                 KALSHI_PRIVATE_KEY_PATH=str(tmp_path / "missing.pem"))
    assert s.live_check() == (False, "KALSHI_PRIVATE_KEY_PATH does not point to a file")
    pem = tmp_path / "k.pem"
    pem.write_bytes(ed25519.Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    s = settings(tmp_path, MODE="live", LIVE_TRADING="1", KALSHI_ENV="prod", KALSHI_KEY_ID="k",
                 KALSHI_PRIVATE_KEY_PATH=str(pem), KALSHI_REST_BASE="https://demo-api.kalshi.co/trade-api/v2")
    assert s.live_check()[0] is False                       # prod env + demo host mismatch
    s = settings(tmp_path, MODE="live", LIVE_TRADING="1", KALSHI_ENV="demo", KALSHI_KEY_ID="k",
                 KALSHI_PRIVATE_KEY_PATH=str(pem))
    assert s.live_check() == (True, "ok")


def test_paper_mode_rest_client_cannot_sign(tmp_path, monkeypatch):
    from app.server.main import build_engine
    s = settings(tmp_path, MODE="paper")
    e = build_engine(s)
    assert e.rest is not None and e.rest.signer is None and e.mode == "paper"
    with pytest.raises(PermissionError):
        run(e.rest.create_order({"ticker": "X"}))
    e.log.close()


def test_ledger_no_side_equivalence():
    a, b = Ledger(), Ledger()
    a.apply(Fill(0, -1, "buy", 0.40, 100, 0.0, "taker", "o", "t1"))     # buy home NO at .40
    b.apply(Fill(0, 1, "sell", 0.60, 100, 0.0, "taker", "o", "t1"))     # = sell home YES at .60
    assert a.position == b.position == -100
    for mid in (0.0, 0.3, 1.0):
        assert a.pnl(mid) == pytest.approx(b.pnl(mid))
    assert a.pnl(0.0) == pytest.approx(60.0)       # away wins: NO pays 100, cost 40
    assert not a.apply(Fill(0, -1, "buy", 0.40, 100, 0.0, "taker", "o", "t1"))   # dedupe by trade_id
    assert a.exposure_usd(0.6) == pytest.approx(40.0)


def test_live_broker_sends_signed_v2_order():
    key = ed25519.Ed25519PrivateKey.generate()
    signer = KalshiSigner("kid", key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                   serialization.NoEncryption()))
    seen = {}

    def handler(req: httpx.Request):
        if req.method == "POST":
            seen["path"], seen["body"], seen["h"] = req.url.path, json.loads(req.content), req.headers
            return httpx.Response(201, json={"order_id": "oid-1", "client_order_id": seen["body"]["client_order_id"],
                                             "fill_count": "7.00", "remaining_count": "3.00", "ts_ms": 1})
        assert req.url.path == "/trade-api/v2/portfolio/fills" and req.url.params["order_id"] == "oid-1"
        seen["path_fills"] = True
        return httpx.Response(200, json={"fills": [
            {"trade_id": "tr1", "order_id": "oid-1", "yes_price_dollars": "0.6200", "count_fp": "4.00",
             "book_side": "ask", "outcome_side": "no", "fee_cost": "0.0700", "is_taker": True, "ts_ms": 5},
            {"trade_id": "tr2", "order_id": "oid-1", "yes_price_dollars": "0.6100", "count_fp": "3.00",
             "book_side": "ask", "outcome_side": "no", "fee_cost": "0", "is_taker": True, "ts_ms": 5}]})

    async def go():
        rest = KalshiREST("https://demo-api.kalshi.co/trade-api/v2", signer, transport=httpx.MockTransport(handler))
        b = LiveBroker(rest, "KXNBAGAME-26NOV27LALSAS-SAS")
        tmpl = entry_template("KXNBAGAME-26NOV27LALSAS-SAS", -1)        # away scored: buy home NO
        res = await b.entry(tmpl, 0.40, 10, "cs-test-e1", 0.0, 1)
        assert res.fills == [] and "path_fills" not in seen      # the fills GET is off the hot path
        await asyncio.gather(*b._bg)
        res.fills = b.poll(0.0, {})
        await rest.close()
        return res
    res = run(go())
    assert seen["path"] == "/trade-api/v2/portfolio/events/orders"
    assert seen["body"]["side"] == "ask" and seen["body"]["price"] == "0.60" and seen["body"]["count"] == "10.00"
    h = seen["h"]
    assert verify(signer.public_key(), h["kalshi-access-timestamp"], "POST",
                  "/trade-api/v2/portfolio/events/orders", h["kalshi-access-signature"])
    assert res.ok and res.filled == 7 and len(res.fills) == 2
    f = res.fills[0]
    assert f.side == -1 and f.action == "buy" and f.price == pytest.approx(0.38) and f.play == 1
    assert res.vwap == pytest.approx(0.40)        # conservative (limit) until the real fills arrive
    led = Ledger()
    for x in res.fills:
        led.apply(x)
    assert led.position == -7


@needs_data
def test_rehearsal_end_to_end_is_profitable_and_placebo_loses(tmp_path):
    good = run(run_game(GAME, reaction=0.3, log_dir=tmp_path))
    bad = run(run_game(GAME, reaction=0.3, log_dir=tmp_path, wrong_team=True))
    assert good["entries"] > 5 and good["ev_30s"] > 0
    assert bad["ev_30s"] < 0 < good["ev_30s"]                 # placebo (wrong team) must lose


@needs_data
def test_live_undo_waits_for_async_fills(tmp_path):
    """Live fills arrive after the order ack (fills GET is off the hot path); an instant UNDO must still
    reverse the full play instead of seeing a flat ledger."""
    key = ed25519.Ed25519PrivateKey.generate()
    signer = KalshiSigner("kid", key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                   serialization.NoEncryption()))
    bodies = {}

    async def handler(req: httpx.Request):
        if req.method == "POST":
            b = json.loads(req.content)
            kind = "r" if b.get("reduce_only") else ("x" if b.get("post_only") else "e")
            oid = f"oid-{kind}"
            bodies[oid] = b
            n = "0.00" if kind == "x" else "50.00"
            return httpx.Response(201, json={"order_id": oid, "client_order_id": b["client_order_id"],
                                             "fill_count": n, "remaining_count": "0.00", "ts_ms": 1})
        if req.method == "DELETE":
            return httpx.Response(200, json={"order_id": "oid-x", "reduced_by": "50.00", "ts_ms": 2})
        oid = req.url.params["order_id"]
        await asyncio.sleep(0.15)                       # slow fills endpoint
        b = bodies[oid]
        return httpx.Response(200, json={"fills": [
            {"trade_id": f"t-{oid}", "order_id": oid, "yes_price_dollars": b["price"], "count_fp": "50.00",
             "book_side": b["side"], "fee_cost": "0.10", "is_taker": True, "ts_ms": 5}]})

    async def go():
        e, cue = await engine_at_basket(tmp_path)
        rest = KalshiREST("https://demo-api.kalshi.co/trade-api/v2", signer, transport=httpx.MockTransport(handler))
        e.broker = LiveBroker(rest, e.selected["home_ticker"])
        e.risk.arm()
        btn = f"{cue.team.upper()}{cue.points}"
        a = await e.on_fire(None, btn, "s-1", None, recv_wall=e.clock.now())
        assert a["go"] and a["filled"] == 50
        assert e.ledger.position == 0                   # fills not in yet: the ack did not wait for them
        u = await e.undo()
        assert u["ok"] and u["qty"] == 50, u
        assert bodies["oid-r"]["reduce_only"] is True
        await asyncio.sleep(0.3)
        for f in e.broker.poll(e.clock.now(), e.order_play):
            e._apply_fill(f)
        assert e.ledger.position == 0 and e.ledger.n_fills == 2
        await rest.close()
        e.log.close()
    run(go())
