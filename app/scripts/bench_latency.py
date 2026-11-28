"""Server-side decision latency: press received -> order request ready.

Replay engine on LAL@SAS, armed, clock parked just after each real scoring play so decide() says go.
  sim   : SimBroker path; 'ready' = the moment the broker is handed (template, limit, count, coid) and
          the exact V2 body has been built.
  live-*: LiveBroker + KalshiREST (signed, JSON-serialised, through httpx) against a MockTransport;
          'ready' = the moment the fully built HTTP request reaches the transport (bytes would go on
          the wire). Ed25519 and RSA-2048 keys generated on the fly. Nothing leaves the process.
usage: python bench_latency.py <repo> <n>
"""
import asyncio
import pathlib
import statistics
import sys
import tempfile
import time

repo, N = pathlib.Path(sys.argv[1]), int(sys.argv[2])
sys.path.insert(0, str(repo))

import httpx  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa  # noqa: E402

from app.server import brokers  # noqa: E402
from app.server.brokers import LiveBroker, OrderResult  # noqa: E402
from app.server.config import Settings, load_params  # noqa: E402
from app.server.engine import Engine  # noqa: E402
from app.server.kalshi_auth import KalshiSigner  # noqa: E402
from app.server.kalshi_client import KalshiREST  # noqa: E402


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def report(name, xs):
    us = [x * 1e6 for x in xs]
    print(f"{name:14s} n={len(us):5d}  med {statistics.median(us):7.1f} us  p95 {pct(us, .95):7.1f} us  "
          f"p99 {pct(us, .99):7.1f} us  max {max(us):8.1f} us")
    return {"n": len(us), "med_us": round(statistics.median(us), 1), "p95_us": round(pct(us, .95), 1),
            "p99_us": round(pct(us, .99), 1), "max_us": round(max(us), 1)}


async def make_engine(tmp):
    s = Settings.from_env({"MODE": "replay", "APP_TOKEN": "x"})
    s.data_dir, s.log_dir = repo / "data", pathlib.Path(tmp)
    p, lim = load_params()
    lim.dedupe_s, lim.max_orders_per_s = 0.0, 1e9
    e = Engine(s, p, lim)
    await e.select("lal-sas-2026-11-27", "Q1")
    e.risk.arm()
    return e


def go_cues(e):
    out = []
    for c in e.game.cues:
        if c.points < 2:
            continue
        e.clock.restart(c.t_event + 0.35)
        btn = ("HOME" if c.team == "home" else "AWAY") + str(c.points)
        from app.server.strategy import decide
        q = e.quote_at(e.clock.now() - e.p.reaction_s)
        d = decide(btn, q, e.game_clock(e.clock.now()), 0.0, 1000.0, e.p)
        if d.go:
            out.append((c, btn))
    return out


async def bench_sim(tmp):
    e = await make_engine(tmp)
    cues = go_cues(e)
    ready = {}

    class NoFillSim(brokers.SimBroker):
        async def entry(self, tmpl, price, count, coid, t, play):
            body = tmpl.body(price, count, coid)
            ready["t"] = time.perf_counter()
            return OrderResult(True, coid, [], 0, None, 0, time.time(), time.time(), None, 201, None, body)

    e.broker = NoFillSim(e.market)
    xs = []
    for i in range(N):
        c, btn = cues[i % len(cues)]
        e.clock.restart(c.t_event + 0.35)
        t0 = time.perf_counter()
        a = await e.on_fire(None, btn, f"b{i}", None, time.time())
        assert a["go"], a
        xs.append(ready["t"] - t0)
    e.log.close()
    return xs, len(cues)


async def bench_live(tmp, key):
    e = await make_engine(tmp)
    cues = go_cues(e)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    signer = KalshiSigner("bench-key", pem)
    ready = {}

    def handler(req):
        ready["t"] = time.perf_counter()
        return httpx.Response(201, json={"order_id": "o", "client_order_id": "c", "fill_count": "0.00",
                                         "remaining_count": "1.00", "ts_ms": 1})
    rest = KalshiREST("https://demo-api.kalshi.co/trade-api/v2", signer, transport=httpx.MockTransport(handler))
    rest.write_bucket.rate = rest.write_bucket.capacity = 1e12
    rest.write_bucket.tokens = 1e12
    e.broker = LiveBroker(rest, e.selected["home_ticker"])
    xs, sign = [], []
    for i in range(N):
        c, btn = cues[i % len(cues)]
        e.clock.restart(c.t_event + 0.35)
        t0 = time.perf_counter()
        a = await e.on_fire(None, btn, f"b{i}", None, time.time())
        assert a["go"] and a.get("error") is None, a
        xs.append(ready["t"] - t0)
        s0 = time.perf_counter()
        signer.headers("POST", "/trade-api/v2/portfolio/events/orders")
        sign.append(time.perf_counter() - s0)
    await rest.close()
    e.log.close()
    return xs, sign


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        sim, ncues = await bench_sim(tmp)
        print(f"go-able scoring plays used: {ncues}")
        report("sim", sim[50:])
        ed, ed_sign = await bench_live(tmp, ed25519.Ed25519PrivateKey.generate())
        report("live-ed25519", ed[50:])
        report("  sign only", ed_sign[50:])
        rs, rs_sign = await bench_live(tmp, rsa.generate_private_key(65537, 2048))
        report("live-rsa2048", rs[50:])
        report("  sign only", rs_sign[50:])

asyncio.run(main())
