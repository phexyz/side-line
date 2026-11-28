"""Order routing. SimBroker (replay / paper: simulated fills, nothing sent) and LiveBroker (real V2
orders, only constructed when every live gate is open). Same interface, so the engine is mode-agnostic.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections import deque
from dataclasses import dataclass, field

from .ledger import Fill
from .orders import OrderTemplate
from .pricing import taker_fee_lots

log = logging.getLogger("relay.broker")
_trade_ids = itertools.count(1)


@dataclass
class OrderResult:
    ok: bool
    order_id: str | None = None
    fills: list = field(default_factory=list)
    filled: float = 0.0
    vwap: float | None = None          # price of the side bought
    fee: float = 0.0
    send_wall: float = 0.0
    ack_wall: float = 0.0
    ts_ms: int | None = None           # matching-engine time (live only)
    status: int | None = None
    error: str | None = None
    body: dict | None = None

    @property
    def ack_ms(self) -> float:
        return round((self.ack_wall - self.send_wall) * 1000, 2)


def _summarize(lots) -> tuple[float, float | None]:
    q = sum(x for x, _ in lots)
    return q, (sum(x * p for x, p in lots) / q if q else None)


class SimBroker:
    """Replay / paper broker. `market` is a ReplayMarket or PaperMarket. t arguments are market time."""

    live = False

    def __init__(self, market, exchange_latency_s: float = 0.03):
        self.m = market
        self.lat = exchange_latency_s
        self.ticker = ""

    def _fills(self, lots, side, action, oid, t, play, kind, liquidity="taker") -> list[Fill]:
        fee = taker_fee_lots(lots) if liquidity == "taker" else 0.0
        return [Fill(t, side, action, p, q, fee if i == 0 else 0.0, liquidity, oid,
                     f"sim-t{next(_trade_ids)}", play, kind) for i, (q, p) in enumerate(lots)]

    async def entry(self, tmpl: OrderTemplate, price: float, count: float, coid: str, t: float,
                    play: int | None) -> OrderResult:
        body = tmpl.body(price, count, coid)          # validates exactly what live would send
        send = time.time()
        lots = self.m.ioc_buy(t + self.lat, tmpl.side, price, count)
        q, vwap = _summarize(lots)
        fills = self._fills(lots, tmpl.side, "buy", coid, t + self.lat, play, "entry")
        return OrderResult(True, coid, fills, q, vwap, sum(f.fee for f in fills), send, time.time(),
                           None, 201, None, body)

    async def flatten(self, tmpl: OrderTemplate, limit: float, count: float, coid: str, t: float,
                      play: int | None, kind: str = "flatten") -> OrderResult:
        body = tmpl.body(limit, count, coid)
        send = time.time()
        lots = self.m.aggressive_buy(t + self.lat, tmpl.side, limit, count)
        q, vwap = _summarize(lots)
        fills = self._fills(lots, tmpl.side, "buy", coid, t + self.lat, play, kind)
        return OrderResult(True, coid, fills, q, vwap, sum(f.fee for f in fills), send, time.time(),
                           None, 201, None, body)

    async def place_exit(self, tmpl: OrderTemplate, price: float, qty: float, coid: str, t: float,
                         expiration_time: int | None = None, play: int | None = None,
                         kind: str = "exit") -> OrderResult:
        """Any resting post-only GTC order: an exit (sell) or a resting entry bid (buy), per tmpl.action."""
        body = tmpl.body(price, qty, coid, expiration_time)
        send = time.time()
        oid = self.m.place_resting(t + self.lat, tmpl.side, price, qty, tmpl.action)
        return OrderResult(True, oid, [], 0, None, 0, send, time.time(), None, 201, None, body)

    async def cancel(self, order_id: str) -> float:
        return self.m.cancel(order_id)

    async def cancel_all(self):
        for oid in list(getattr(self.m, "resting", {})):
            self.m.cancel(oid)

    def poll(self, t: float, plays: dict) -> list[Fill]:
        """Resting-order fills since the last call. plays maps order_id -> (play, kind)."""
        out = []
        for oid, side, q, p, fee, action in self.m.advance(t):
            play, kind = plays.get(oid, (None, "exit"))
            out.append(Fill(t, side, action, p, q, fee, "maker", oid, f"sim-t{next(_trade_ids)}", play, kind))
        return out


class LiveBroker:
    """Real Kalshi orders via KalshiREST. Only built by the engine after Settings.live_check() passes."""

    live = True

    def __init__(self, rest, home_ticker: str):
        self.rest, self.ticker = rest, home_ticker
        self.orders: dict[str, dict] = {}           # order_id / coid -> {side, action, play, kind}
        self.queue: deque = deque()
        self.pending_reconcile: set = set()
        self._bg: list[asyncio.Task] = []           # background fill fetches (keep references)

    def _register(self, oid, coid, tmpl: OrderTemplate, play, kind):
        meta = {"side": tmpl.side, "action": tmpl.action, "play": play, "kind": kind}
        for k in (oid, coid):
            if k:
                self.orders[k] = meta

    def to_fill(self, f: dict) -> Fill:
        """Kalshi fill (REST /portfolio/fills or WS `fill`) -> Fill in our side convention."""
        meta = self.orders.get(f.get("order_id")) or self.orders.get(f.get("client_order_id") or "") or {}
        yes = float(f.get("yes_price_dollars") or f.get("yes_price") or 0)
        q = float(f.get("count_fp") or f.get("count") or 0)
        book_side = f.get("book_side") or ("bid" if (f.get("action"), f.get("side")) in (("buy", "yes"), ("sell", "no")) else "ask")
        if meta:
            side, action = meta["side"], meta["action"]
        else:
            side, action = 1, ("buy" if book_side == "bid" else "sell")
        price = yes if side == 1 else round(1 - yes, 4)
        ts = f.get("ts_ms")
        t = ts / 1000 if ts else time.time()
        return Fill(t, side, action, price, q, float(f.get("fee_cost") or 0), "taker" if f.get("is_taker") else "maker",
                    f.get("order_id", ""), f.get("trade_id") or f.get("fill_id") or "", meta.get("play"),
                    meta.get("kind", "entry"))

    async def _send(self, tmpl: OrderTemplate, body: dict, play, kind) -> OrderResult:
        send = time.time()
        try:
            st, data, _ = await self.rest.create_order(body)
        except Exception as e:  # noqa: BLE001 - unknown state: never blindly retry an order
            self.pending_reconcile.add(body["client_order_id"])
            return OrderResult(False, None, send_wall=send, ack_wall=time.time(), error=f"send_failed:{e!r}", body=body)
        ack = time.time()
        if st not in (200, 201):
            err = (data.get("error") or {}).get("code") if isinstance(data, dict) else None
            return OrderResult(False, None, status=st, send_wall=send, ack_wall=ack, error=err or str(data)[:200], body=body)
        oid = data.get("order_id")
        self._register(oid, body["client_order_id"], tmpl, play, kind)
        filled = float(data.get("fill_count") or data.get("fill_count_fp") or 0)
        avg = data.get("average_fill_price")
        vwap = None
        if avg is not None:
            vwap = float(avg) if tmpl.side == 1 else 1 - float(avg)
        if filled > 0:
            # Fetch the per-price fills OFF the hot path: awaiting the GET here would hold the engine's
            # entry lock for another round trip (or seconds of 429 backoff) and delay the next tap.
            # Fills land in self.queue (engine polls every 50 ms); the WS `fill` channel delivers the
            # same trades and the ledger dedupes by trade_id.
            self._bg.append(asyncio.create_task(self._fetch_fills(oid)))
        if vwap is None and filled > 0:
            vwap = float(body["price"]) if tmpl.side == 1 else 1 - float(body["price"])   # conservative
        return OrderResult(True, oid, [], filled, vwap, 0.0, send, ack, data.get("ts_ms"), st, None, body)

    async def _fetch_fills(self, oid: str):
        try:
            for f in await self.rest.fills(order_id=oid):
                self.queue.append(self.to_fill(f))
        except Exception as e:  # noqa: BLE001
            log.warning("fills fetch failed for %s: %s (will reconcile)", oid, e)
            self.pending_reconcile.add(oid)
        finally:
            self._bg[:] = [t for t in self._bg if not t.done()]

    async def entry(self, tmpl, price, count, coid, t, play) -> OrderResult:
        return await self._send(tmpl, tmpl.body(price, count, coid), play, "entry")

    async def flatten(self, tmpl, limit, count, coid, t, play, kind="flatten") -> OrderResult:
        return await self._send(tmpl, tmpl.body(limit, count, coid), play, kind)

    async def place_exit(self, tmpl, price, qty, coid, t, expiration_time=None, play=None,
                         kind="exit") -> OrderResult:
        return await self._send(tmpl, tmpl.body(price, qty, coid, expiration_time), play, kind)

    async def cancel(self, order_id: str) -> float:
        st, data, _ = await self.rest.cancel_order(order_id, self.ticker)
        if st >= 300:
            log.warning("cancel %s -> %s %s", order_id, st, data)
            return 0.0
        return float(data.get("reduced_by") or data.get("reduced_by_fp") or 0)

    async def cancel_all(self):
        await self.rest.cancel_all()

    def on_ws_fill(self, msg: dict):
        self.queue.append(self.to_fill(msg))

    def poll(self, t: float, plays: dict) -> list[Fill]:
        out = []
        while self.queue:
            f = self.queue.popleft()
            if f.play is None and f.order_id in plays:
                f.play, f.kind = plays[f.order_id]
            out.append(f)
        return out

    async def reconcile(self) -> list[Fill]:
        """Fetch fills for orders whose outcome is unknown (timeouts) — ledger dedupes by trade_id."""
        out = []
        for key in list(self.pending_reconcile):
            try:
                if key.startswith("cs-"):     # no order id known: pull recent fills on the ticker
                    fs = await self.rest.fills(ticker=self.ticker, min_ts=int(time.time()) - 600, limit=200)
                else:
                    fs = await self.rest.fills(order_id=key)
                out += [self.to_fill(f) for f in fs]
                self.pending_reconcile.discard(key)
            except Exception as e:  # noqa: BLE001
                log.warning("reconcile %s: %s", key, e)
            await asyncio.sleep(0.2)
        return out
