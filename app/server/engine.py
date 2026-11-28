"""Trading engine: phone press -> risk gates -> decide() -> pre-built IOC order -> exit management.

Mode-agnostic: replay / paper use SimBroker (simulated fills), live uses LiveBroker (real V2 orders).
Time: every market-side timestamp is "market time" (= unix time in paper/live, simulated tape time in
replay). Wall time is used for phone latency, heartbeats and risk dedupe.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import secrets
import statistics
import time
from collections import deque
from dataclasses import dataclass, field

from .book import OrderBook, QuoteHistory
from .brokers import LiveBroker, OrderResult, SimBroker
from .config import RiskLimits, Settings, StrategyParams
from .jsonlog import JsonlLog
from .ledger import Fill, Ledger
from .orders import build_templates, expiry, make_coid
from .paper import PaperMarket
from .replay import ReplayGame, ReplayMarket, list_games
from .risk import RiskManager
from .fairvalue import expected_price_after
from .strategy import (BUTTONS, Decision, GameClock, Quote, decide, exit_target, flatten_limit, is_late,
                       merged_exit_price, rest_count, room_contracts)

log = logging.getLogger("relay.engine")


# ---------------------------------------------------------------- clocks
class WallClock:
    speed = 1.0

    def now(self) -> float:
        return time.time()

    def wall_to_mkt(self, wall: float) -> float:
        return wall


class ReplayClock:
    def __init__(self, start_mkt: float, speed: float = 1.0):
        self.restart(start_mkt, speed)

    def restart(self, start_mkt: float, speed: float = 1.0):
        self.start, self.speed, self.wall0 = start_mkt, max(0.1, float(speed)), time.time()

    def now(self) -> float:
        return self.wall_to_mkt(time.time())

    def wall_to_mkt(self, wall: float) -> float:
        return self.start + (wall - self.wall0) * self.speed


# ---------------------------------------------------------------- per-phone connection state
@dataclass
class ClientState:
    cid: str
    send: object = None                       # async callable(dict)
    last_hb: float | None = None
    rtts: deque = field(default_factory=lambda: deque(maxlen=60))
    samples: deque = field(default_factory=lambda: deque(maxlen=40))   # (rtt_ms, offset_ms)

    def on_pong(self, ts_ms: float, tc_ms: float | None, now_ms: float):
        rtt = now_ms - ts_ms
        if rtt < 0 or rtt > 10000:
            return
        self.last_hb = now_ms / 1000
        self.rtts.append(rtt)
        if tc_ms is not None:
            self.samples.append((rtt, tc_ms - (ts_ms + now_ms) / 2))

    @property
    def offset_ms(self) -> float | None:
        """phone clock - server clock, from the minimum-RTT sample (NTP style)."""
        return min(self.samples)[1] if self.samples else None

    def rtt_stats(self) -> dict:
        if not self.rtts:
            return {"med": None, "p95": None}
        xs = sorted(self.rtts)
        return {"med": round(statistics.median(xs), 1), "p95": round(xs[min(len(xs) - 1, int(0.95 * len(xs)))], 1)}


@dataclass
class Play:
    id: int
    btn: str
    side: int
    t_mkt: float
    qty: float
    vwap: float
    fair: float
    exit_oid: str | None = None
    exit_price: float | None = None
    exit_deadline: float | None = None
    exit_filled: float = 0.0
    undone: float = 0.0
    eval_at: float = 0.0
    evaluated: bool = False
    closed: bool = False
    rest_oid: str | None = None        # resting entry bid for the unspent budget (rest_s seconds)
    rest_price: float | None = None
    rest_left: float = 0.0             # contracts still working on the resting bid
    rest_deadline: float | None = None
    exit_qty: float = 0.0              # size of the CURRENT resting exit order (merged: whole side position)
    exit_cur_filled: float = 0.0       # fills on the current exit order
    next_reprice: float | None = None
    skip: bool = False                 # pseudo-play created by exit_on_skip (re-offer only, bought nothing)


class Engine:
    def __init__(self, settings: Settings, params: StrategyParams, limits: RiskLimits,
                 jlog: JsonlLog | None = None, rest=None, signer=None):
        self.s, self.p = settings, params
        self.risk = RiskManager(limits)
        self.mode = settings.mode
        self.live_ok, self.live_reason = settings.live_check()
        if self.mode == "live" and not self.live_ok:
            raise RuntimeError(f"live mode refused: {self.live_reason}")
        self.log = jlog or JsonlLog(settings.log_dir, prefix=self.mode)
        self.rest, self.signer = rest, signer
        self.session = secrets.token_hex(3)
        self.ledger = Ledger()
        self.clients: dict[str, ClientState] = {}
        self.plays: dict[int, Play] = {}
        self.order_play: dict[str, tuple[int | None, str]] = {}
        self._play_ids = itertools.count(1)
        self.lock = asyncio.Lock()          # exits / undo / flatten / select
        self.entry_lock = asyncio.Lock()    # entries only: never wait behind an exit cancel's network call
        self.selected: dict | None = None
        self.market = self.broker = self.game = None
        self.clock = WallClock()
        self.book: OrderBook | None = None
        self.hist: QuoteHistory | None = None
        self.espn = None
        self.manual_clock: tuple[GameClock, float] | None = None
        self.templates: dict | None = None
        self.last_latency: dict = {}
        self.last_ack: dict | None = None
        self._feed_tasks: list[asyncio.Task] = []
        self._loop_task: asyncio.Task | None = None
        self._cue_t: float | None = None
        self.show_cues = True
        self._markets_cache: tuple[float, list] | None = None
        self.log.write("session", mode=self.mode, session=self.session, params=self.p.__dict__,
                       risk=self.risk.lim.__dict__, live_ok=self.live_ok, live_reason=self.live_reason,
                       settings=settings.public())

    # ================================================================ lifecycle
    async def start(self):
        if self._loop_task is None:
            self._loop_task = asyncio.create_task(self._loop())
        if self.mode == "replay" and self.selected is None:
            games = list_games(self.s.data_dir)
            if games:
                names = [g["game"] for g in games]
                await self.select(self.s.replay_game if self.s.replay_game in names else names[0])

    async def stop(self):
        for t in self._feed_tasks + ([self._loop_task] if self._loop_task else []):
            t.cancel()
        self._feed_tasks, self._loop_task = [], None
        self.log.close()

    # ================================================================ markets
    async def list_markets(self) -> list[dict]:
        if self.mode == "replay":
            return [{"id": g["game"], "title": g["title"], "kind": "replay"} for g in list_games(self.s.data_dir)]
        from .kalshi_client import parse_events
        if self._markets_cache and time.time() - self._markets_cache[0] < 30:
            return self._markets_cache[1]
        games = parse_events(await self.rest.open_events())
        now = time.time()
        from datetime import datetime

        def ts(g):
            try:
                return datetime.fromisoformat(g["start"].replace("Z", "+00:00")).timestamp()
            except (AttributeError, ValueError):
                return now
        today = [g for g in games if -8 * 3600 <= ts(g) - now <= 30 * 3600] or games
        out = [{"id": g["event_ticker"], "title": f'{g["away_code"]} @ {g["home_code"]}', "kind": "kalshi", **g}
               for g in today]
        self._markets_cache = (time.time(), out)
        return out

    async def select(self, target: str, start: str | None = None, speed: float | None = None):
        async with self.lock:
            for t in self._feed_tasks:
                t.cancel()
            self._feed_tasks = []
            if self.espn:
                self.espn.stop()
                self.espn = None
            self.plays, self.order_play, self.ledger = {}, {}, Ledger()
            self.manual_clock = None
            if self.mode == "replay":
                await self._select_replay(target, start or self.s.replay_start, speed or self.s.replay_speed)
            else:
                await self._select_live(target)
            self.templates = build_templates(self.selected["home_ticker"])
            if hasattr(self.broker, "ticker"):
                self.broker.ticker = self.selected["home_ticker"]
            self.log.write("select", self.clock.now(), **self.selected)

    async def _select_replay(self, game: str, start: str, speed: float):
        gdir = self.s.data_dir / game
        if self.game is None or self.game.name != game:
            self.game = ReplayGame(gdir, self.s.stamp_lag)
        g = self.game
        self.market = ReplayMarket(g, share=self.s.replay_share, strict=self.s.replay_strict)
        self.broker = SimBroker(self.market)
        self.clock = ReplayClock(g.start_time(start), speed)
        self._cue_t = self.clock.now()
        self.selected = {"id": game, "event_ticker": g.event_ticker, "home_ticker": g.home_ticker,
                         "home_code": g.home_code, "away_code": g.away_code,
                         "home_name": g.home_name, "away_name": g.away_name,
                         "title": f"{g.away_code} @ {g.home_code} (replay)", "replay_start": start,
                         "replay_speed": speed}

    async def _select_live(self, event_ticker: str):
        from .feeds import ESPNClock, RestBookPoller, ws_book_handler
        from .kalshi_client import KalshiWS
        games = {m["id"]: m for m in await self.list_markets()}
        if event_ticker not in games:
            raise ValueError(f"unknown/closed event {event_ticker}")
        g = games[event_ticker]
        self.selected = {k: g[k] for k in ("event_ticker", "home_ticker", "away_ticker", "home_code",
                                           "away_code", "home_name", "away_name", "title", "start")}
        self.selected["id"] = event_ticker
        self.clock = WallClock()
        self.book, self.hist = OrderBook(g["home_ticker"]), QuoteHistory()
        self.market = PaperMarket(self.book, self.hist, share=self.s.paper_share)
        if self.mode == "live":
            self.broker = LiveBroker(self.rest, g["home_ticker"])
        else:
            self.broker = SimBroker(self.market)
        on_fill = self.broker.on_ws_fill if isinstance(self.broker, LiveBroker) else None
        if self.signer is not None:
            ws = KalshiWS(self.s.ws_url, self.signer, [g["home_ticker"]],
                          ws_book_handler(g["home_ticker"], self.book, self.hist, on_fill=on_fill),
                          private=("fill",) if self.mode == "live" else ())
            self._feed_tasks.append(asyncio.create_task(ws.run()))
            self.market.liveness = lambda: ws.connected
        else:
            poller = RestBookPoller(self.rest, g["home_ticker"], self.book, self.hist, self.s.poll_hz)
            self._feed_tasks.append(asyncio.create_task(poller.run()))
        self.espn = ESPNClock(g["home_code"], g["away_code"])
        self._feed_tasks.append(asyncio.create_task(self.espn.run()))
        self._feed_tasks.append(asyncio.create_task(self._warm_loop()))

    async def _warm_loop(self):
        while True:
            if self.rest is not None:
                rtt = await self.rest.warm()
                if rtt is not None:
                    self.last_latency["kalshi_rtt_ms"] = round(rtt, 1)
            if isinstance(self.broker, LiveBroker) and self.broker.pending_reconcile:
                for f in await self.broker.reconcile():
                    self._apply_fill(f)
            await asyncio.sleep(5.0)

    # ================================================================ state helpers
    def quote_at(self, t: float) -> Quote | None:
        return self.market.quote(t) if self.market else None

    def book_age(self) -> float | None:
        if self.market is None:
            return None
        return self.market.book_age(self.clock.now())

    def game_clock(self, t: float) -> GameClock:
        if self.mode == "replay" and self.game is not None:
            gc = self.game.clock(t)
        else:
            gc = GameClock()
            if self.espn is not None and self.espn.t_update and time.time() - self.espn.t_update < 15:
                gc = self.espn.clock
        if self.manual_clock is not None:
            mc, set_wall = self.manual_clock
            espn_newer = gc.known() and gc.source == "espn" and self.espn and self.espn.t_update and self.espn.t_update > set_wall
            if not espn_newer:
                return mc
        return gc

    def set_manual_clock(self, period: int, seconds_left: float):
        self.manual_clock = (GameClock(int(period), float(seconds_left), "manual"), time.time())
        self.log.write("manual_clock", self.clock.now(), period=period, seconds_left=seconds_left)

    def hb_age(self) -> float | None:
        ts = [c.last_hb for c in self.clients.values() if c.last_hb]
        return (time.time() - max(ts)) if ts else None

    def mid_now(self) -> float | None:
        q = self.quote_at(self.clock.now())
        return q.mid if q else None

    def pending_rest(self) -> float:
        """Signed home-YES contracts still working on our resting entry bids (count against inv_cap)."""
        return sum(pl.side * pl.rest_left for pl in self.plays.values() if pl.rest_oid)

    def budget_preview(self, side: int) -> float:
        mid = self.mid_now()
        pos = self.ledger.position
        reduces = pos != 0 and (pos > 0) != (side > 0)
        b = self.risk.lim.max_usd_per_play
        if self.risk.phone_cap_usd is not None:
            b = min(b, self.risk.phone_cap_usd)
        if not reduces:
            b = min(b, max(0.0, self.risk.lim.max_open_exposure_usd - self.ledger.exposure_usd(mid)))
        return b

    # ================================================================ hot path
    async def on_fire(self, client: ClientState | None, btn: str, seq, tc_ms: float | None,
                      recv_wall: float | None = None) -> dict:
        recv_wall = recv_wall or time.time()
        dup = self.risk.duplicate(seq) if seq is not None else None
        if dup is not None:
            return {**dup, "dup": True}
        if btn not in BUTTONS or self.market is None:
            return {"t": "ack", "seq": seq, "btn": btn, "go": False, "reason": "no_market" if self.market is None else "bad_button"}
        off = client.offset_ms if client else None
        if tc_ms is not None and off is not None:
            tap_wall = (tc_ms - off) / 1000
        else:                                     # no clock sync yet: assume half the RTT
            rtt = (client.rtt_stats()["med"] if client else None) or 0.0
            tap_wall = recv_wall - rtt / 2000
        tap_age = max(0.0, recv_wall - tap_wall)
        t_mkt_now = self.clock.now()
        pre_t = self.clock.wall_to_mkt(tap_wall - self.p.reaction_s)
        q_pre = self.quote_at(pre_t)
        gc = self.game_clock(pre_t)
        side = 1 if BUTTONS[btn][0] == "home" else -1
        pos = self.ledger.position + self.pending_rest()
        mid = self.mid_now()
        reduces = pos != 0 and (pos > 0) != (side > 0)
        mult = self.p.late_mult if is_late(gc.period, self.p) else 1.0
        ok, reason, budget = self.risk.check_entry(
            btn=btn, now_wall=recv_wall, tap_age_s=tap_age, hb_age_s=self.hb_age() if self.clients else None,
            book_age_s=self.book_age(), pnl=self.ledger.pnl(mid), exposure_usd=self.ledger.exposure_usd(mid),
            adds_exposure=not reduces, size_mult=mult)
        q_lag = self.quote_at(pre_t - self.p.fresh_lag_s) if ok else None
        dec = decide(btn, q_pre, gc, pos, budget, self.p, q_lag.mid if q_lag else None) if ok else \
            Decision(False, reason, btn, side=side, points=BUTTONS[btn][1])
        t_decided = time.time()
        play_id = next(self._play_ids)
        ack = {"t": "ack", "seq": seq, "btn": btn, "play": play_id, "go": dec.go, "reason": dec.reason,
               "limit": dec.limit, "fair": dec.fair, "move": dec.move, "count": dec.count, "filled": 0,
               "vwap": None, "edge_c": dec.edge_c}
        if dec.go:
            async with self.entry_lock:
                tmpl = self.templates["entry"][dec.side]
                try:
                    coid = make_coid(self.session, seq if seq is not None else play_id)
                except ValueError:                 # odd seq from the phone: fall back to the play id
                    coid = make_coid(self.session, play_id)
                self.risk.note_order(recv_wall)
                res = await self.broker.entry(tmpl, dec.limit, dec.count, coid, self.clock.now(), play_id)
                # logging happens AFTER the order is on the wire (keeps the hot path minimal)
                self._log_press(play_id, btn, seq, tc_ms, off, tap_wall, recv_wall, tap_age, pre_t, q_pre,
                                t_mkt_now, gc, pos, budget, dec)
                self.log.write("order_send", self.clock.now(), play=play_id, body=res.body, send_wall=round(res.send_wall, 4))
                self.log.write("order_ack", self.clock.now(), play=play_id, ok=res.ok, order_id=res.order_id,
                               status=res.status, error=res.error, filled=res.filled, vwap=res.vwap, fee=res.fee,
                               ack_ms=res.ack_ms, ts_ms=res.ts_ms)
                if res.order_id:
                    self.order_play[res.order_id] = (play_id, "entry")
                for f in res.fills:
                    f.play = play_id
                    self._apply_fill(f)
                ack.update(filled=res.filled, vwap=None if res.vwap is None else round(res.vwap, 4),
                           error=res.error, ack_ms=res.ack_ms)
                n_rest = 0
                if dec.rest_ok and self.p.rest_s > 0 and res.ok:
                    spent = res.filled * (res.vwap or dec.limit) + res.fee
                    room_left = room_contracts(pos, dec.side, self.p.inv_cap * mult) - res.filled
                    n_rest = rest_count(budget, spent, dec.rest_price, room_left, self.p)
                if res.filled > 0 or n_rest > 0:
                    pl = Play(play_id, btn, dec.side, self.clock.now(), res.filled, res.vwap or dec.limit, dec.fair,
                              eval_at=self.clock.now() + self.risk.lim.loss_eval_s * 1.0)
                    self.plays[play_id] = pl
                    asyncio.create_task(self._after_entry(pl, n_rest, dec.rest_price))
                ack.update(rest=n_rest, rest_price=dec.rest_price if n_rest else None)
        else:
            self._log_press(play_id, btn, seq, tc_ms, off, tap_wall, recv_wall, tap_age, pre_t, q_pre,
                            t_mkt_now, gc, pos, budget, dec)
            if (self.p.exit_on_skip and ok and dec.reason in ("no_edge", "no_room", "budget", "move_too_small",
                                                             "ft_disabled", "dead_game", "price_out_of_range")):
                asyncio.create_task(self._skip_reoffer(side, BUTTONS[btn][1], gc))
        lat = {"tap_to_recv_ms": round(tap_age * 1000, 1), "decide_ms": round((t_decided - recv_wall) * 1000, 2),
               "ack_ms": ack.get("ack_ms"), "tap_to_ack_ms": round((time.time() - tap_wall) * 1000, 1)}
        ack["lat"] = lat
        self.last_latency.update(lat)
        self.last_ack = ack
        self.risk.remember(seq, ack)
        return ack

    def _log_press(self, play_id, btn, seq, tc_ms, off, tap_wall, recv_wall, tap_age, pre_t, q_pre, t_mkt_now,
                   gc, pos, budget, dec):
        q_now = self.quote_at(t_mkt_now)
        self.log.write("press", t_mkt_now, play=play_id, btn=btn, seq=seq, tc_ms=tc_ms, offset_ms=off,
                       tap_wall=round(tap_wall, 4), recv_wall=round(recv_wall, 4), tap_age_ms=round(tap_age * 1000, 1),
                       pre_t=round(pre_t, 3), quote_pre=q_pre.__dict__ if q_pre else None,
                       quote_now=q_now.__dict__ if q_now else None, clock=gc.__dict__, position=pos, budget=budget)
        self.log.write("decision", t_mkt_now, play=play_id, **dec.as_dict())

    async def _after_entry(self, pl: Play, n_rest: int = 0, rest_price: float | None = None):
        """Off the hot path: stop managing older exits and resting bids, post this play's exit (if the
        IOC filled anything), then post the resting bid for the unspent budget (if any)."""
        async with self.lock:
            for other in self.plays.values():
                if other.id != pl.id:
                    await self._cancel_rest(other, "superseded")
                if other.id != pl.id and other.exit_oid and not other.closed:
                    await self._cancel_exit(other, "superseded")
            if n_rest > 0 and rest_price is not None:
                coid = make_coid(self.session, pl.id, "b")
                res = await self.broker.place_exit(self.templates["rest"][pl.side], rest_price, n_rest, coid,
                                                   self.clock.now(), expiry(self.p.rest_s / self.clock.speed + 5),
                                                   play=pl.id, kind="entry_rest")
                self.log.write("rest_post", self.clock.now(), play=pl.id, ok=res.ok, order_id=res.order_id,
                               price=rest_price, qty=n_rest, error=res.error, body=res.body)
                if res.ok and res.order_id:
                    pl.rest_oid, pl.rest_price, pl.rest_left = res.order_id, rest_price, float(n_rest)
                    pl.rest_deadline = self.clock.now() + self.p.rest_s
                    self.order_play[res.order_id] = (pl.id, "entry_rest")
                    for f in res.fills:
                        f.play, f.kind = pl.id, "entry_rest"
                        self._apply_fill(f)
            if pl.qty <= 0:
                return
            await self._post_exit(pl)

    async def _post_exit(self, pl: Play, reprice: bool = False):
        """(Re)post the resting maker exit (caller holds self.lock).
        exit_merge: one order for the WHOLE same-side position at max(fair + exit_off, ask + ask_off),
        left untouched if price and size are unchanged (keeps queue position).
        Otherwise: this play's remaining contracts at vwap + target_frac*(fair - vwap)."""
        hs, held_side = self.ledger.side_qty()
        held_side = held_side if hs == pl.side else 0.0
        if self.p.exit_merge:
            qty = float(int(held_side + 1e-9))
            q = self.quote_at(self.clock.now())
            price = merged_exit_price(pl.fair, q.side_ask(pl.side) if q else None, self.p)
        else:
            qty = float(int(min(pl.qty - pl.exit_filled - pl.undone, held_side) + 1e-9))
            price = exit_target(pl.vwap, pl.fair, self.p)
        if self.p.exit not in ("maker_hold", "maker_taker"):
            return
        if pl.exit_oid and pl.exit_price is not None and abs(pl.exit_price - price) < 1e-9 and \
                abs((pl.exit_qty - pl.exit_cur_filled) - qty) < 0.5:
            return                                           # unchanged
        if pl.exit_oid:
            await self._cancel_exit(pl, "reprice" if reprice else "repost")
        if qty < 1:
            return
        coid = make_coid(self.session, f"{pl.id}q{int(qty)}p{int(round(price * 100))}", "x")
        res = await self.broker.place_exit(self.templates["exit"][pl.side], price, qty, coid,
                                           self.clock.now(), expiry(self.p.H / self.clock.speed + 5),
                                           play=pl.id, kind="exit")
        self.log.write("exit_post", self.clock.now(), play=pl.id, ok=res.ok, order_id=res.order_id,
                       price=price, qty=qty, error=res.error, body=res.body, reprice=reprice)
        if res.ok and res.order_id:
            pl.exit_oid, pl.exit_price, pl.exit_qty, pl.exit_cur_filled = res.order_id, price, qty, 0.0
            self.order_play[res.order_id] = (pl.id, "exit")
            for f in res.fills:
                self._apply_fill(f)
        if not reprice:
            if self.p.exit != "hold":
                pl.exit_deadline = self.clock.now() + self.p.H
            if self.p.reprice_s > 0:
                pl.next_reprice = self.clock.now() + self.p.reprice_s

    async def _skip_reoffer(self, side: int, pts: int, gc: GameClock):
        """exit_on_skip: a same-side tap that did not trade still means our side just scored, so re-offer
        the held position at the NEW fair (the jump is coming)."""
        async with self.lock:
            hs, held = self.ledger.side_qty()
            if hs != side or held < 1:
                return
            q = self.quote_at(self.clock.now())
            mid = q.mid if q else None
            if mid is None:
                return
            period = gc.period if gc.known() else self.p.fallback_period
            secs = gc.seconds_left if gc.known() else self.p.fallback_clock_s
            fh, _ = expected_price_after(mid, side == 1, pts, period, secs)
            fair = fh if side == 1 else 1 - fh
            for other in self.plays.values():
                await self._cancel_rest(other, "superseded")
                if other.exit_oid:
                    await self._cancel_exit(other, "superseded")
            pid = next(self._play_ids)
            pl = Play(pid, f"skip{'HOME' if side == 1 else 'AWAY'}{pts}", side, self.clock.now(), 0.0, fair, fair,
                      evaluated=True, skip=True)
            self.plays[pid] = pl
            self.log.write("skip_reoffer", self.clock.now(), play=pid, side=side, held=held, fair=round(fair, 4))
            await self._post_exit(pl)

    async def _cancel_rest(self, pl: Play, why: str):
        if pl.rest_oid:
            rem = await self.broker.cancel(pl.rest_oid)
            self.log.write("rest_cancel", self.clock.now(), play=pl.id, order_id=pl.rest_oid, why=why, remaining=rem)
            pl.rest_oid, pl.rest_left, pl.rest_deadline = None, 0.0, None

    async def _rest_filled(self, pl: Play):
        async with self.lock:
            await self._post_exit(pl)

    async def _cancel_exit(self, pl: Play, why: str):
        if pl.exit_oid:
            rem = await self.broker.cancel(pl.exit_oid)
            self.log.write("exit_cancel", self.clock.now(), play=pl.id, order_id=pl.exit_oid, why=why, remaining=rem)
            pl.exit_oid = None
            pl.next_reprice = None

    def _apply_fill(self, f: Fill):
        if self.ledger.apply(f):
            pl = self.plays.get(f.play) if f.play is not None else None
            if pl and f.kind == "entry_rest":
                tot = pl.qty + f.qty
                pl.vwap = (pl.vwap * pl.qty + f.price * f.qty) / tot if tot else f.price
                pl.qty = tot
                pl.rest_left = max(0.0, pl.rest_left - f.qty)
                pl.closed = False
                if pl.rest_left < 1:
                    pl.rest_oid, pl.rest_deadline = None, None
                try:
                    asyncio.get_running_loop().create_task(self._rest_filled(pl))
                except RuntimeError:          # no loop (pure unit tests): caller posts the exit
                    pass
            if pl and f.kind == "exit":
                pl.exit_filled += f.qty
                pl.exit_cur_filled += f.qty
                if pl.exit_oid and pl.exit_cur_filled >= pl.exit_qty - 1e-9:
                    pl.exit_oid = None                 # current exit order fully done
                if pl.exit_oid is None and pl.exit_filled + pl.undone >= pl.qty - 1e-9:
                    pl.closed = True
            self.log.write("fill", self.clock.now(), **f.as_dict(), position=self.ledger.position,
                           pnl=round(self.ledger.pnl(self.mid_now()), 2))

    # ================================================================ undo / flatten / kill
    async def undo(self, seq=None) -> dict:
        """Reverse the most recent filled play (wrong tap): cancel its exit, IOC-reduce what is left."""
        async with self.lock:
            live = [p for p in self.plays.values() if (not p.closed or p.rest_oid) and not p.skip]
            if not live:
                return {"t": "undo", "ok": False, "reason": "nothing_to_undo"}
            pl = max(live, key=lambda p: p.id)
            await self._cancel_rest(pl, "undo")
            await self._cancel_exit(pl, "undo")
            if getattr(self.broker, "live", False):
                # live fills reach the ledger asynchronously (REST fetch / WS `fill`, ~1 RTT after the
                # ack): give them up to 0.5 s so an instant UNDO does not see a stale, flat ledger
                for _ in range(10):
                    for f in self.broker.poll(self.clock.now(), self.order_play):
                        self._apply_fill(f)
                    if self.ledger.position * pl.side >= pl.qty - pl.exit_filled - pl.undone - 1e-9:
                        break
                    await asyncio.sleep(0.05)
            pos_side, held = self.ledger.side_qty()
            qty = min(pl.qty - pl.exit_filled - pl.undone, held if pos_side == pl.side else 0.0)
            pl.closed = True
            if qty < 1:
                return {"t": "undo", "ok": True, "play": pl.id, "qty": 0, "reason": "already_netted"}
            res = await self._reduce(-pl.side, qty, pl.id, "undo")
            pl.undone += res.filled
            return {"t": "undo", "ok": res.ok, "play": pl.id, "qty": res.filled, "vwap": res.vwap, "error": res.error}

    async def flatten_all(self, why: str = "flatten") -> dict:
        async with self.lock:
            for pl in self.plays.values():
                await self._cancel_rest(pl, why)
                await self._cancel_exit(pl, why)
                pl.closed = True
            side, held = self.ledger.side_qty()
            if held < 0.01:
                return {"t": "flatten", "ok": True, "qty": 0}
            res = await self._reduce(-side, held, None, why)
            return {"t": "flatten", "ok": res.ok, "qty": res.filled, "vwap": res.vwap, "error": res.error}

    async def _reduce(self, buy_side: int, qty: float, play: int | None, kind: str) -> OrderResult:
        q = self.quote_at(self.clock.now())
        pos = self.ledger.position
        fl = flatten_limit(pos, q, self.p.flatten_slip) if q else None
        if fl is None:
            return OrderResult(False, error="no_quote")
        side, limit = fl
        assert side == buy_side
        coid = make_coid(self.session, f"{kind[0]}{int(time.time() * 1000) % 10 ** 9}", "r")
        res = await self.broker.flatten(self.templates["flatten"][side], limit, int(qty) if qty >= 1 else qty,
                                        coid, self.clock.now(), play, kind)
        self.log.write(kind, self.clock.now(), play=play, ok=res.ok, filled=res.filled, vwap=res.vwap,
                       limit=limit, error=res.error, body=res.body, ack_ms=res.ack_ms)
        if res.order_id:
            self.order_play[res.order_id] = (play, kind)
        for f in res.fills:
            f.play, f.kind = play, kind
            self._apply_fill(f)
        return res

    async def kill(self, reason: str = "manual", flatten: bool = False) -> dict:
        self.risk.kill(reason)
        self.log.write("kill", self.clock.now(), reason=reason, flatten=flatten)
        async with self.lock:
            for pl in self.plays.values():
                pl.exit_oid = None
                pl.rest_oid, pl.rest_left, pl.rest_deadline = None, 0.0, None
            try:
                await self.broker.cancel_all() if self.broker else None
            except Exception as e:  # noqa: BLE001
                log.error("cancel_all failed: %s", e)
        out = {"t": "kill", "ok": True, "reason": reason}
        if flatten:
            out["flatten"] = await self.flatten_all("kill_flatten")
        return out

    # ================================================================ background loop
    async def _loop(self):
        last_state = 0.0
        last_ping = 0.0
        while True:
            try:
                await self._tick()
                now = time.time()
                if now - last_ping >= 0.25:
                    last_ping = now
                    await self.broadcast({"t": "ping", "ts": round(now * 1000, 1)})
                if now - last_state >= 0.25:
                    last_state = now
                    await self.broadcast(self.state())
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("engine tick failed")
            await asyncio.sleep(0.05)

    async def _tick(self):
        if self.broker is None:
            return
        t = self.clock.now()
        for f in self.broker.poll(t, self.order_play):
            self._apply_fill(f)
        mid = self.mid_now()
        for pl in list(self.plays.values()):
            if pl.rest_oid and pl.rest_deadline is not None and t >= pl.rest_deadline:
                async with self.lock:
                    await self._cancel_rest(pl, "timeout")
            if (pl.exit_oid and pl.next_reprice is not None and t >= pl.next_reprice and
                    (pl.exit_deadline is None or t < pl.exit_deadline)):
                pl.next_reprice = t + self.p.reprice_s
                async with self.lock:
                    if pl.exit_oid:
                        await self._post_exit(pl, reprice=True)
            if pl.exit_deadline is not None and t >= pl.exit_deadline and not pl.closed:
                pl.exit_deadline = None
                async with self.lock:
                    await self._cancel_exit(pl, "timeout")
                if self.p.exit in ("maker_taker", "taker"):
                    side, held = self.ledger.side_qty()
                    qty = min(pl.qty - pl.exit_filled - pl.undone, held if side == pl.side else 0.0)
                    if qty >= 1:
                        async with self.lock:
                            await self._reduce(-pl.side, qty, pl.id, "timeout_exit")
                pl.closed = pl.closed or self.p.exit != "maker_hold"
            if not pl.evaluated and t >= pl.eval_at:
                pl.evaluated = True
                pnl = self.ledger.play_pnl(pl.id, mid)
                trip = self.risk.record_play_result(pnl)
                self.log.write("play_eval", t, play=pl.id, pnl=round(pnl, 2))
                if trip:
                    self.log.write("trip", t, reason=trip)
                    await self.broadcast({"t": "toast", "level": "bad", "msg": f"DISARMED: {trip}"})
        if time.time() - getattr(self, "_last_mark", 0.0) >= 10.0:
            self._last_mark = time.time()
            self.log.write("mark", t, mid=mid, position=self.ledger.position, cash=round(self.ledger.cash, 4),
                           pnl=round(self.ledger.pnl(mid), 2), fees=round(self.ledger.fees, 2))
        trip = self.risk.check_loss(self.ledger.pnl(mid))
        if trip:
            self.log.write("trip", t, reason=trip)
            await self.kill(trip)
            await self.broadcast({"t": "toast", "level": "bad", "msg": f"KILLED: {trip}"})
        hb = self.hb_age()
        if self.risk.s.armed and self.clients and hb is not None and hb > self.risk.lim.hb_timeout_s:
            self.risk.disarm("heartbeat_lost")
            self.log.write("trip", t, reason="heartbeat_lost", hb_age=round(hb, 2))
        if self.mode == "replay" and self.game is not None and self._cue_t is not None:
            for c in self.game.cues_between(self._cue_t, t):
                self.log.write("cue", t, team=c.team, points=c.points, text=c.text, t_event=c.t_event)
                if self.show_cues:
                    await self.broadcast({"t": "cue", "team": c.team, "points": c.points, "text": c.text,
                                          "score": c.score, "clock": f"Q{c.period} {c.clock}"})
            self._cue_t = t

    # ================================================================ phone I/O
    async def broadcast(self, msg: dict):
        dead = []
        for cid, c in list(self.clients.items()):
            try:
                await c.send(msg)
            except Exception:  # noqa: BLE001
                dead.append(cid)
        for cid in dead:
            self.clients.pop(cid, None)

    def state(self) -> dict:
        t = self.clock.now()
        q = self.quote_at(t)
        mid = q.mid if q else None
        gc = self.game_clock(t)
        side, held = self.ledger.side_qty()
        buttons = {}
        if q is not None and self.market is not None:
            for b in BUTTONS:
                s = 1 if BUTTONS[b][0] == "home" else -1
                d = decide(b, q, gc, self.ledger.position, self.budget_preview(s), self.p)
                buttons[b] = {"go": d.go, "reason": d.reason, "limit": d.limit, "fair": d.fair,
                              "move": d.move, "count": d.count}
        rtt = {"med": None, "p95": None}
        if self.clients:
            best = min(self.clients.values(), key=lambda c: (c.rtt_stats()["med"] or 1e9))
            rtt = best.rtt_stats()
        st = {"t": "state", "mode": self.mode, "live": self.mode == "live", "session": self.session,
              "selected": self.selected, "mkt_t": round(t, 3),
              "quote": None if q is None else {"bid": q.bid, "ask": q.ask, "mid": None if mid is None else round(mid, 4), "last": q.last},
              "book_age": None if self.book_age() is None else round(self.book_age(), 2),
              "game": {"period": gc.period, "clock": gc.seconds_left, "src": gc.source,
                       "home": gc.home_score, "away": gc.away_score},
              "position": self.ledger.position, "pos_side": {1: "home", -1: "away", 0: None}[side], "pos_qty": held,
              "exposure": round(self.ledger.exposure_usd(mid), 2), "pnl": round(self.ledger.pnl(mid), 2),
              "fees": round(self.ledger.fees, 2), "fills": self.ledger.n_fills,
              "plays": len(self.plays), "open_exits": sum(1 for p in self.plays.values() if p.exit_oid),
              "risk": self.risk.status(), "rtt": rtt, "lat": self.last_latency, "buttons": buttons,
              "exit_policy": self.p.exit, "trade_ft": self.p.trade_ft}
        if self.mode == "replay" and self.game is not None:
            st["replay"] = {"game": self.game.name, "speed": self.clock.speed,
                            "t_rel": round(t - self.game.t_start, 1), "ended": t > self.game.t_end}
            st["book"] = self.game.synthetic_book(t)
        elif self.book is not None:
            st["book"] = self.book.top(3)
        return st
