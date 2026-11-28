"""FastAPI relay: serves the phone UI and the phone <-> server WebSocket.

    MODE=replay uvicorn app.server.main:app --host 0.0.0.0 --port 8000      (or: python -m app.server.main)

Phone auth: shared secret APP_TOKEN (query ?token= or header X-App-Token). Kalshi credentials never
leave the server; the phone only sends {t:'fire', btn, seq, tc}.
"""
from __future__ import annotations

import contextlib
import hmac
import json
import logging
import secrets
import time

from fastapi import FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import APP_DIR, Settings, load_params
from .engine import ClientState, Engine
from .summarize import summarize

log = logging.getLogger("relay")
WEB = APP_DIR / "web"


def build_engine(settings: Settings) -> Engine:
    params, limits = load_params(settings.params_path)
    rest = signer = None
    if settings.mode != "replay":
        from .kalshi_auth import signer_from_env
        from .kalshi_client import KalshiREST
        if settings.key_id and settings.key_path:
            signer = signer_from_env()                 # used for the WS feed; orders only in live mode
        # paper mode: the REST client gets NO signer, so it physically cannot place orders
        rest = KalshiREST(settings.rest_base, signer if settings.mode == "live" else None)
    return Engine(settings, params, limits, rest=rest, signer=signer)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        eng = build_engine(settings)
        app.state.engine = eng
        await eng.start()
        if settings.token_generated:
            log.warning("APP_TOKEN not set; generated one for this run: open http://<host>:%s/?token=%s",
                        settings.port, settings.app_token)
            print(f"\n  phone URL: http://<this-host>:{settings.port}/?token={settings.app_token}\n", flush=True)
        log.warning("relay mode=%s live_ok=%s (%s)", eng.mode, eng.live_ok, eng.live_reason)
        try:
            yield
        finally:
            await eng.stop()
            if eng.rest is not None:
                await eng.rest.close()

    app = FastAPI(title="courtside relay", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.settings = settings

    def check(token: str | None):
        if not token or not hmac.compare_digest(token.encode(), settings.app_token.encode()):
            raise HTTPException(401, "bad token")

    def tok(q: str | None, h: str | None) -> str | None:
        return h or q

    @app.get("/")
    async def index():
        return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})

    app.mount("/static", StaticFiles(directory=WEB), name="static")

    @app.get("/api/health")
    async def health():
        e: Engine = app.state.engine
        return {"ok": True, "mode": e.mode, "live_ok": e.live_ok, "selected": (e.selected or {}).get("id")}

    @app.get("/api/markets")
    async def markets(token: str | None = Query(None), x_app_token: str | None = Header(None)):
        check(tok(token, x_app_token))
        try:
            return {"markets": await app.state.engine.list_markets()}
        except Exception as e:  # noqa: BLE001 - e.g. Kalshi 429 / network
            raise HTTPException(503, f"market list unavailable: {e}")

    @app.post("/api/select")
    async def select(body: dict, token: str | None = Query(None), x_app_token: str | None = Header(None)):
        check(tok(token, x_app_token))
        try:
            await app.state.engine.select(body["id"], body.get("start"), body.get("speed"))
        except (KeyError, ValueError, FileNotFoundError) as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "selected": app.state.engine.selected}

    @app.get("/api/state")
    async def state(token: str | None = Query(None), x_app_token: str | None = Header(None)):
        check(tok(token, x_app_token))
        return JSONResponse(app.state.engine.state())

    @app.get("/api/summary")
    async def summary(token: str | None = Query(None), x_app_token: str | None = Header(None)):
        check(tok(token, x_app_token))
        s = summarize(app.state.engine.log.path)
        s.pop("plays", None)
        return s

    @app.post("/api/control")
    async def control(body: dict, token: str | None = Query(None), x_app_token: str | None = Header(None)):
        """Server-side controls for relayctl/curl: {"cmd": "kill"|"disarm"|"flatten"}."""
        check(tok(token, x_app_token))
        e: Engine = app.state.engine
        cmd = body.get("cmd")
        if cmd == "kill":
            return await e.kill("relayctl", flatten=bool(body.get("flatten")))
        if cmd == "disarm":
            e.risk.disarm()
            return {"ok": True}
        if cmd == "flatten":
            return await e.flatten_all("relayctl")
        raise HTTPException(400, "unknown cmd")

    @app.websocket("/ws")
    async def ws(websocket: WebSocket, token: str | None = Query(None)):
        if not token or not hmac.compare_digest(token.encode(), settings.app_token.encode()):
            await websocket.close(code=4401)
            return
        await websocket.accept()
        e: Engine = app.state.engine

        async def send(msg):
            await websocket.send_text(json.dumps(msg, separators=(",", ":"), default=str))

        c = ClientState(secrets.token_hex(4), send=send, last_hb=time.time())
        e.clients[c.cid] = c
        e.log.write("connect", e.clock.now(), cid=c.cid)
        try:
            await send({"t": "hello", "cid": c.cid, "mode": e.mode, "risk": e.risk.lim.__dict__,
                        "params": e.p.__dict__})
            await send(e.state())
            while True:
                raw = await websocket.receive_text()
                recv = time.time()
                try:
                    m = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(m, dict):
                    continue
                try:
                    await handle(e, c, m, recv, send)
                except (KeyError, ValueError, TypeError) as ex:     # malformed phone message: keep the socket
                    e.log.write("bad_msg", e.clock.now(), cid=c.cid, t=str(m.get("t"))[:20], error=repr(ex)[:200])
                    await send({"t": "toast", "level": "bad", "msg": f"bad message: {ex}"[:120]})
        except WebSocketDisconnect:
            pass
        finally:
            e.clients.pop(c.cid, None)
            e.log.write("disconnect", e.clock.now(), cid=c.cid)
            if not e.clients and e.risk.s.armed:
                e.risk.disarm("phone_disconnected")
    return app


async def handle(e: Engine, c: ClientState, m: dict, recv: float, send):
    t = m.get("t")
    if t == "pong":
        c.on_pong(float(m.get("ts", 0)), m.get("tc"), recv * 1000)
    elif t == "fire":
        await send(await e.on_fire(c, str(m.get("btn")), m.get("seq"), m.get("tc"), recv))
    elif t == "undo":
        await send(await e.undo(m.get("seq")))
    elif t == "flatten":
        await send(await e.flatten_all("phone_flatten"))
    elif t == "kill":
        await send(await e.kill("phone", flatten=bool(m.get("flatten"))))
    elif t == "arm":
        ok, why = e.risk.arm()
        e.log.write("arm", e.clock.now(), ok=ok, why=why)
        await send({"t": "toast", "level": "ok" if ok else "bad", "msg": why})
    elif t == "disarm":
        e.risk.disarm()
        e.log.write("disarm", e.clock.now())
    elif t == "reset_kill":
        e.risk.reset_kill()
        e.log.write("reset_kill", e.clock.now())
    elif t == "set_cap":
        e.risk.set_phone_cap(m.get("usd"))
        e.log.write("set_cap", e.clock.now(), usd=e.risk.phone_cap_usd)
    elif t == "set_clock":
        e.set_manual_clock(int(m["period"]), float(m["seconds"]))
    elif t == "cues":
        e.show_cues = bool(m.get("on", True))
    elif t == "select":
        try:
            await e.select(str(m["id"]), m.get("start"), m.get("speed"))
            await send({"t": "toast", "level": "ok", "msg": f"selected {e.selected['title']}"})
        except Exception as ex:  # noqa: BLE001
            await send({"t": "toast", "level": "bad", "msg": f"select failed: {ex}"})
    elif t == "markets":
        try:
            await send({"t": "markets", "markets": await e.list_markets()})
        except Exception as ex:  # noqa: BLE001
            await send({"t": "toast", "level": "bad", "msg": f"market list failed: {ex}"})
    await_state = t in ("arm", "disarm", "reset_kill", "set_cap", "select", "kill", "flatten", "undo", "set_clock")
    if await_state:
        await send(e.state())


def _app_or_none():
    try:
        return create_app()
    except ValueError as e:                     # bad env config: fail loudly at import under uvicorn
        raise SystemExit(f"config error: {e}")


app = _app_or_none()


if __name__ == "__main__":
    import uvicorn
    s = app.state.settings
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(app, host=s.host, port=s.port, ws_ping_interval=None, log_level="info",
                access_log=False)          # access logs would record ?token= query strings
