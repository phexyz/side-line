"""Kalshi Trade API v2 client: async REST (warm HTTP/2 keep-alive) and WebSocket.

Public reads need no key. Private calls (orders, fills, positions) and EVERY WebSocket connection need
a KalshiSigner, which exists only when the user supplies KALSHI_KEY_ID + KALSHI_PRIVATE_KEY_PATH.
Order writes use the V2 endpoints only (/portfolio/events/orders); V1 writes return 410.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from urllib.parse import urlsplit

import httpx

from .kalshi_auth import KalshiSigner

log = logging.getLogger("relay.kalshi")

SERIES = "KXNBAGAME"


class KalshiError(Exception):
    def __init__(self, status: int, data, path: str):
        super().__init__(f"{status} {path}: {data}")
        self.status, self.data, self.path = status, data, path


class TokenBucket:
    """Client-side mirror of Kalshi's write bucket so we never burn a press on a 429."""

    def __init__(self, rate: float = 100.0, capacity: float = 100.0):
        self.rate, self.capacity, self.tokens, self.t = rate, capacity, capacity, time.monotonic()

    def take(self, cost: float) -> bool:
        now = time.monotonic()
        self.tokens = min(self.capacity, self.tokens + (now - self.t) * self.rate)
        self.t = now
        if self.tokens >= cost:
            self.tokens -= cost
            return True
        return False


class KalshiREST:
    def __init__(self, base_url: str, signer: KalshiSigner | None = None, timeout: float = 2.0,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.base = base_url.rstrip("/")
        self.prefix = urlsplit(self.base).path            # '/trade-api/v2' (signed with the path)
        self.signer = signer
        kw = dict(timeout=timeout, headers={"User-Agent": "courtside-relay/1.0", "Accept": "application/json"},
                  limits=httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=300))
        if transport is not None:
            kw["transport"] = transport
        else:
            try:
                import h2  # noqa: F401
                kw["http2"] = True
            except ImportError:
                pass
        self.client = httpx.AsyncClient(**kw)
        self.write_bucket = TokenBucket(100.0, 100.0)
        self.last_rtt_ms: float | None = None

    async def close(self):
        await self.client.aclose()

    async def request(self, method: str, path: str, *, params: dict | None = None, body: dict | None = None,
                      auth: bool = False) -> tuple[int, dict, float]:
        headers = {}
        if auth:
            if self.signer is None:
                raise PermissionError("this call needs Kalshi API keys (KALSHI_KEY_ID / KALSHI_PRIVATE_KEY_PATH)")
            headers.update(self.signer.headers(method, self.prefix + path))
        if body is not None:
            headers["Content-Type"] = "application/json"
        t0 = time.perf_counter()
        r = await self.client.request(method, self.base + path, params=params, headers=headers,
                                      content=None if body is None else json.dumps(body, separators=(",", ":")))
        ms = (time.perf_counter() - t0) * 1000
        self.last_rtt_ms = ms
        try:
            data = r.json() if r.content else {}
        except ValueError:
            data = {"raw": r.text[:300]}
        return r.status_code, data, ms

    async def _ok(self, method, path, retries: int = 2, **kw) -> dict:
        """Request that must succeed. GETs back off and retry on 429 (never used for order writes)."""
        for attempt in range(retries + 1):
            st, data, _ = await self.request(method, path, **kw)
            if st == 429 and method == "GET" and attempt < retries:
                await asyncio.sleep(1.0 * 2 ** attempt + random.random() * 0.3)
                continue
            if st >= 300:
                raise KalshiError(st, data, path)
            return data
        raise KalshiError(st, data, path)

    # ------------------------------------------------------------ public
    async def warm(self) -> float | None:
        """Cheap public GET that keeps the TLS/HTTP2 connection hot. Returns RTT ms."""
        try:
            await self.request("GET", "/exchange/status")
            return self.last_rtt_ms
        except httpx.HTTPError as e:
            log.warning("warm failed: %s", e)
            return None

    async def orderbook(self, ticker: str, depth: int = 20) -> dict:
        # no internal retry: the poller owns the backoff
        return await self._ok("GET", f"/markets/{ticker}/orderbook", retries=0, params={"depth": depth})

    async def market(self, ticker: str) -> dict:
        return await self._ok("GET", f"/markets/{ticker}")

    async def open_events(self, series: str = SERIES, pages: int = 3) -> list[dict]:
        out, cursor = [], None
        for _ in range(pages):
            params = {"series_ticker": series, "status": "open", "with_nested_markets": "true", "limit": 100}
            if cursor:
                params["cursor"] = cursor
            data = await self._ok("GET", "/events", params=params)
            out.extend(data.get("events", []))
            cursor = data.get("cursor")
            if not cursor or not data.get("events"):
                break
        return out

    # ------------------------------------------------------------ private (keys required)
    async def create_order(self, body: dict) -> tuple[int, dict, float]:
        if not self.write_bucket.take(10):
            return 429, {"error": {"code": "local_rate_limit"}}, 0.0
        return await self.request("POST", "/portfolio/events/orders", body=body, auth=True)

    async def cancel_order(self, order_id: str, ticker: str) -> tuple[int, dict, float]:
        self.write_bucket.take(2)
        return await self.request("DELETE", f"/portfolio/events/orders/{order_id}",
                                  params={"market_ticker": ticker}, auth=True)

    async def cancel_all(self) -> tuple[int, dict, float]:
        return await self.request("DELETE", "/portfolio/events/orders", auth=True)

    async def fills(self, *, order_id: str | None = None, ticker: str | None = None,
                    min_ts: int | None = None, limit: int = 100) -> list[dict]:
        params = {"limit": limit}
        if order_id:
            params["order_id"] = order_id
        if ticker:
            params["ticker"] = ticker
        if min_ts:
            params["min_ts"] = min_ts
        return (await self._ok("GET", "/portfolio/fills", params=params, auth=True)).get("fills", [])

    async def positions(self, ticker: str | None = None) -> dict:
        return await self._ok("GET", "/portfolio/positions", params={"ticker": ticker} if ticker else None, auth=True)

    async def balance(self) -> dict:
        return await self._ok("GET", "/portfolio/balance", auth=True)


# ---------------------------------------------------------------- market discovery
def parse_events(events: list[dict]) -> list[dict]:
    """KXNBAGAME events -> [{event_ticker, title, home/away ticker+code+name, start, yes bid/ask}]."""
    out = []
    for e in events:
        et = e.get("event_ticker", "")
        code = et.split("-", 1)[1] if "-" in et else ""
        mk = e.get("markets") or []
        if len(mk) != 2:
            continue
        home = next((m for m in mk if code.endswith(m["ticker"].rsplit("-", 1)[1])), None)
        away = next((m for m in mk if m is not home), None)
        if home is None or away is None:
            continue
        hc, ac = home["ticker"].rsplit("-", 1)[1], away["ticker"].rsplit("-", 1)[1]
        out.append({"event_ticker": et, "title": e.get("title"), "sub_title": e.get("sub_title"),
                    "home_ticker": home["ticker"], "away_ticker": away["ticker"],
                    "home_code": hc, "away_code": ac,
                    "home_name": home.get("yes_sub_title"), "away_name": away.get("yes_sub_title"),
                    "start": home.get("occurrence_datetime") or home.get("expected_expiration_time"),
                    "status": home.get("status"),
                    "home_bid": home.get("yes_bid_dollars"), "home_ask": home.get("yes_ask_dollars")})
    out.sort(key=lambda g: g["start"] or "")
    return out


# ---------------------------------------------------------------- websocket
class KalshiWS:
    """Authenticated WebSocket: orderbook_delta + trade (+ fill) for the selected tickers.

    on_message(msg: dict) receives every data message. Reconnects with jittered backoff; sids do not
    survive a reconnect, so it resubscribes. A sequence gap on orderbook_delta forces a reconnect
    (fresh snapshot)."""

    def __init__(self, url: str, signer: KalshiSigner, tickers: list[str], on_message,
                 channels=("orderbook_delta", "trade"), private=("fill",)):
        self.url, self.signer, self.tickers = url, signer, tickers
        self.on_message, self.channels, self.private = on_message, list(channels), list(private)
        self.connected = False
        self._stop = False
        self._seq: dict[int, int] = {}
        self.path = urlsplit(url).path or "/trade-api/ws/v2"

    def stop(self):
        self._stop = True

    async def run(self):
        import websockets
        backoff = 0.5
        mid = 0
        while not self._stop:
            try:
                hdrs = self.signer.headers("GET", self.path)
                async with websockets.connect(self.url, additional_headers=hdrs, ping_interval=10,
                                              ping_timeout=10, max_size=2 ** 22, open_timeout=5) as ws:
                    self.connected, backoff, self._seq = True, 0.5, {}
                    mid += 1
                    await ws.send(json.dumps({"id": mid, "cmd": "subscribe", "params": {
                        "channels": self.channels, "market_tickers": self.tickers}}))
                    if self.private:
                        mid += 1
                        await ws.send(json.dumps({"id": mid, "cmd": "subscribe",
                                                  "params": {"channels": self.private}}))
                    async for raw in ws:
                        m = json.loads(raw)
                        sid, seq = m.get("sid"), m.get("seq")
                        if m.get("type") in ("orderbook_snapshot", "orderbook_delta") and sid is not None and seq is not None:
                            prev = self._seq.get(sid)
                            if m["type"] == "orderbook_delta" and prev is not None and seq != prev + 1:
                                log.warning("ws seq gap sid=%s %s->%s; reconnecting", sid, prev, seq)
                                break
                            self._seq[sid] = seq
                        self.on_message(m)
                        if self._stop:
                            break
            except Exception as e:  # noqa: BLE001 - network errors of many kinds; always reconnect
                log.warning("kalshi ws error: %s", e)
            self.connected = False
            if not self._stop:
                await asyncio.sleep(backoff + random.random() * 0.3)
                backoff = min(10.0, backoff * 2)
