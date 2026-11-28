import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.server.config import Settings
from app.server.main import create_app

from .conftest import DATA, needs_data


@pytest.fixture()
def client(tmp_path):
    s = Settings.from_env({"MODE": "replay", "APP_TOKEN": "secret-token"})
    s.data_dir, s.log_dir = DATA, tmp_path
    with TestClient(create_app(s)) as c:
        yield c


def test_auth_required(client):
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/state").status_code == 401
    assert client.get("/api/state?token=nope").status_code == 401
    assert client.get("/api/state", headers={"X-App-Token": "secret-token"}).status_code == 200
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws?token=bad") as ws:
            ws.receive_json()


def test_ui_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "pointerdown" not in r.text and "app.js" in r.text
    js = client.get("/static/app.js").text
    assert "pointerdown" in js and "wakeLock" in js and "vibrate" in js


@needs_data
def test_ws_flow(client):
    with client.websocket_connect("/ws?token=secret-token") as ws:
        hello = ws.receive_json()
        assert hello["t"] == "hello" and hello["mode"] == "replay"
        st = ws.receive_json()
        assert st["t"] == "state" and st["selected"]["home_code"] == "SAS"
        ws.send_json({"t": "fire", "btn": "HOME3", "seq": "w-1", "tc": time.time() * 1000})
        ack = None
        for _ in range(50):
            m = ws.receive_json()
            if m["t"] == "ping":
                ws.send_json({"t": "pong", "ts": m["ts"], "tc": time.time() * 1000})
            if m["t"] == "ack":
                ack = m
                break
        assert ack and ack["reason"] == "disarmed"
        ws.send_json({"t": "set_cap", "usd": 100})
        ws.send_json({"t": "arm"})
        got_state = False
        for _ in range(50):
            m = ws.receive_json()
            if m["t"] == "state" and m["risk"]["armed"]:
                got_state = m["risk"]["phone_cap_usd"] == 100
                break
        assert got_state
    s = client.get("/api/summary?token=secret-token").json()
    assert s["presses"] >= 1 and s["mode"] == "replay"
