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


def test_malformed_ws_message_keeps_socket(client):
    with client.websocket_connect("/ws?token=secret-token") as ws:
        assert ws.receive_json()["t"] == "hello"
        ws.send_text("not json")
        ws.send_json(["a", "list"])
        ws.send_json({"t": "set_clock", "period": "x"})          # KeyError/ValueError inside the handler
        toast = None
        for _ in range(50):
            m = ws.receive_json()
            if m["t"] == "toast":
                toast = m
                break
        assert toast and toast["level"] == "bad"
        ws.send_json({"t": "arm"})                                # socket still alive and serving
        for _ in range(50):
            m = ws.receive_json()
            if m["t"] == "state" and m["risk"]["armed"]:
                break
        else:
            raise AssertionError("socket died after a bad message")


def test_no_secrets_reach_phone(tmp_path):
    s = Settings.from_env({"MODE": "replay", "APP_TOKEN": "secret-token", "KALSHI_KEY_ID": "kid-should-not-leak",
                           "KALSHI_PRIVATE_KEY_PATH": "/nonexistent/key.pem"})
    s.data_dir, s.log_dir = DATA, tmp_path
    with TestClient(create_app(s)) as c:
        blobs = [c.get("/api/health").text, c.get("/api/state?token=secret-token").text,
                 c.get("/", ).text, c.get("/static/app.js").text]
        with c.websocket_connect("/ws?token=secret-token") as ws:
            blobs += [ws.receive_text(), ws.receive_text()]
    for b in blobs:
        assert "kid-should-not-leak" not in b and "key.pem" not in b and "secret-token" not in b
    for f in tmp_path.glob("*.jsonl"):
        txt = f.read_text()
        assert "kid-should-not-leak" not in txt and "secret-token" not in txt and "key.pem" not in txt
