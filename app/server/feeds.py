"""Live feeds for paper / live mode: Kalshi order book (REST polling or authenticated WS) and the ESPN
scoreboard game clock (period + clock feed the fair-value model; a few seconds of lag is harmless).
"""
from __future__ import annotations

import asyncio
import logging
import random
import time

import httpx

from .book import OrderBook, QuoteHistory
from .kalshi_client import KalshiError, KalshiREST
from .strategy import GameClock

log = logging.getLogger("relay.feeds")

# Kalshi team code -> ESPN abbreviation where they differ
KALSHI_TO_ESPN = {"SAS": "SA", "GSW": "GS", "NOP": "NO", "NYK": "NY", "UTA": "UTAH", "WAS": "WSH",
                  "PHO": "PHX", "BRK": "BKN"}
ESPN_SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"


def espn_code(kalshi_code: str) -> str:
    return KALSHI_TO_ESPN.get(kalshi_code.upper(), kalshi_code.upper())


def parse_scoreboard(data: dict, home_code: str, away_code: str) -> GameClock | None:
    h, a = espn_code(home_code), espn_code(away_code)
    for ev in data.get("events", []):
        comp = (ev.get("competitions") or [{}])[0]
        teams = {c.get("homeAway"): c for c in comp.get("competitors", [])}
        th = teams.get("home", {}).get("team", {}).get("abbreviation", "").upper()
        ta = teams.get("away", {}).get("team", {}).get("abbreviation", "").upper()
        if th == h and ta == a:
            st = ev.get("status", {})
            state = st.get("type", {}).get("state")
            if state != "in":
                return GameClock(None, None, f"espn:{state}",
                                 int(teams["home"].get("score") or 0), int(teams["away"].get("score") or 0))
            return GameClock(int(st.get("period") or 1), float(st.get("clock") or 0.0), "espn",
                             int(teams["home"].get("score") or 0), int(teams["away"].get("score") or 0))
    return None


class ESPNClock:
    def __init__(self, home_code: str, away_code: str, interval: float = 2.0):
        self.home_code, self.away_code, self.interval = home_code, away_code, interval
        self.clock = GameClock()
        self.t_update: float | None = None
        self._stop = False

    def stop(self):
        self._stop = True

    async def run(self):
        async with httpx.AsyncClient(timeout=3.0, headers={"User-Agent": "courtside-relay/1.0"}) as c:
            while not self._stop:
                try:
                    r = await c.get(ESPN_SCOREBOARD)
                    gc = parse_scoreboard(r.json(), self.home_code, self.away_code)
                    if gc is not None:
                        self.clock, self.t_update = gc, time.time()
                except Exception as e:  # noqa: BLE001
                    log.warning("espn poll: %s", e)
                await asyncio.sleep(self.interval)


class RestBookPoller:
    """Public REST order-book polling (no key needed). Backs off on 429."""

    def __init__(self, rest: KalshiREST, ticker: str, book: OrderBook, hist: QuoteHistory, hz: float = 4.0):
        self.rest, self.ticker, self.book, self.hist, self.hz = rest, ticker, book, hist, hz
        self._stop = False
        self.errors = 0

    def stop(self):
        self._stop = True

    async def run(self):
        delay = 1.0 / self.hz
        while not self._stop:
            try:
                data = await self.rest.orderbook(self.ticker, depth=20)
                ob = data.get("orderbook_fp") or data.get("orderbook") or {}
                now = time.time()
                self.book.apply_snapshot(ob.get("yes_dollars") or [], ob.get("no_dollars") or [], now)
                self.hist.push(self.book.quote(now))
                delay, self.errors = 1.0 / self.hz, 0
            except KalshiError as e:
                self.errors += 1
                delay = min(10.0, max(delay * 2, 1.0)) if e.status == 429 else 1.0
                log.warning("orderbook poll %s; next in %.1fs", e.status, delay)
            except Exception as e:  # noqa: BLE001
                self.errors += 1
                delay = 1.0
                log.warning("orderbook poll: %s", e)
            await asyncio.sleep(delay + random.random() * 0.02)


def ws_book_handler(ticker: str, book: OrderBook, hist: QuoteHistory, on_fill=None, on_trade=None):
    """Returns an on_message callback for KalshiWS that maintains `book` and dispatches fills."""

    def handle(m: dict):
        typ, msg = m.get("type"), m.get("msg") or {}
        now = time.time()
        if typ == "orderbook_snapshot" and msg.get("market_ticker") == ticker:
            book.apply_snapshot(msg.get("yes_dollars_fp") or [], msg.get("no_dollars_fp") or [], now, m.get("seq"))
            hist.push(book.quote(now))
        elif typ == "orderbook_delta" and msg.get("market_ticker") == ticker:
            book.apply_delta(msg.get("side"), msg.get("price_dollars"), float(msg.get("delta_fp") or 0), now, m.get("seq"))
            hist.push(book.quote(now))
        elif typ == "fill" and on_fill is not None:
            on_fill(msg)
        elif typ == "trade" and on_trade is not None and msg.get("market_ticker") == ticker:
            on_trade(msg)
    return handle
