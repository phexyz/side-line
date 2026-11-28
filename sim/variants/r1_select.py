"""Round 1, play-selection & risk lens.

On top of RefStrategy:
  * Targeted UNDO: the reference flattens the WHOLE position on any UNDO (market sell, spread + impact +
    taker fee), even when the undone tap never traded and the inventory came from earlier, good trades.
    Here an UNDO only unwinds the entry made on the most recent score tap (if it traded and is recent):
      undo_mode = "all"     reference behaviour (flatten everything)
                  "trade"   market-sell only that tap's contracts
                  "scratch" cancel its exit, rest a sell at its entry price (scratch) for undo_rest_s,
                            then keep whatever is left (the next opposite tap nets it for free)
                  "none"    cancel its exit and keep the contracts (EV-neutral after the market reprices)
  * Play filters: min_period, min_tl / max_tl (seconds of regulation left), max_abs_margin,
    per-period trade cap, cooldown between entries, max uplink age.
Only press fields, guarded quotes (t <= now) and our own position/log are used.
"""
from __future__ import annotations

from dataclasses import dataclass

from model.fair_value import expected_price_after, parse_clock
from sim.strategy_ref import Params as _BaseParams, RefStrategy, ceil_c


@dataclass
class Params(_BaseParams):
    undo_mode: str = "trade"        # all | trade | scratch | none
    undo_window: float = 10.0       # only unwind an entry made within this many seconds of the UNDO
    undo_rest_s: float = 20.0
    min_period: int = 1
    min_tl: float = -1.0            # seconds of regulation left (OT counts as 0 + clock)
    max_tl: float = 1e9
    max_abs_margin: float = 1e9     # skip blowouts (score margin before the play)
    max_per_period: int = 1000
    cooldown_s: float = 0.0
    max_age: float = 1e9            # skip if now - t_press exceeds this (slow uplink)
    end_s: float = 0.0              # >0: in Q4/OT with <= end_s on the clock, skip a basket that leaves
                                    # the scorer still behind (the game is over; the model's jump is bogus)
    premove_max: float = 9.0        # skip if the scorer side already moved >= premove_max * expected move
    premove_L: float = 5.0          # ... over the last premove_L s (the market has priced it: we're late)


def _tl(press):
    clk = parse_clock(press.clock)
    return max(0, 4 - press.period) * 720 + clk


class SelectStrategy(RefStrategy):
    def __init__(self, params: Params | None = None, log=None):
        super().__init__(params or Params(), log)
        self.last_score = None          # (t, entry record or None) of the most recent score tap
        self.per_period = {}
        self.last_entry_t = -1e18
        self.scratch = []

    def _premove(self, now, press, bx):
        q1, q0 = bx.quote(now), bx.quote(now - self.p.premove_L)
        if q1["mid"] is None or q0["mid"] is None:
            return 0.0
        s = 1 if press.team == "home" else -1
        _, jump = expected_price_after(q0["mid"], s == 1, press.points, press.period, parse_clock(press.clock))
        return s * (q1["mid"] - q0["mid"]) / max(1e-6, abs(jump))

    def _filter(self, now, press, bx=None):
        p = self.p
        if press.period < p.min_period:
            return "period"
        tl = _tl(press)
        if tl < p.min_tl or tl > p.max_tl:
            return "tl"
        if abs(press.home_score_before - press.away_score_before) > p.max_abs_margin:
            return "margin"
        if self.per_period.get(press.period, 0) >= p.max_per_period:
            return "per_period"
        if now - self.last_entry_t < p.cooldown_s:
            return "cooldown"
        if now - press.t_press > p.max_age:
            return "age"
        if p.end_s > 0 and press.period >= 4 and parse_clock(press.clock) <= p.end_s:
            sm = press.home_score_before - press.away_score_before
            sm = sm if press.team == "home" else -sm
            if sm + press.points < 0:
                return "game_over"
        if p.premove_max < 9.0 and bx is not None and self._premove(now, press, bx) >= p.premove_max:
            return "premove"
        return None

    def on_press(self, now, press, bx, lat):
        if press.action == "undo":
            return self._undo(now, bx, lat)
        why = self._filter(now, press, bx)
        if why:
            is_double = now - self.last_press.get((press.team, press.points), -1e9) < self.p.dedupe_s
            if not is_double:
                self.last_score = (now, None)
            return self.log.append({"t": now, "ev": "skip_" + why, "play": press.play_id})
        n0 = len(self.log)
        super().on_press(now, press, bx, lat)
        ent = next((r for r in self.log[n0:] if r.get("ev") == "entry"), None)
        dedupe = any(r.get("ev") == "dedupe" for r in self.log[n0:])
        if dedupe and self.last_score is not None:
            return                       # a double tap: keep pointing at the original tap's entry
        if ent is not None and ent["qty"] > 0:
            self.per_period[press.period] = self.per_period.get(press.period, 0) + 1
            self.last_entry_t = now
            self.last_score = (now, ent, self.open)
        else:
            self.last_score = (now, None)

    def _undo(self, now, bx, lat):
        p = self.p
        if p.undo_mode == "all":
            return self._flatten(now, bx, lat, reason="undo")
        ls, self.last_score = self.last_score, None
        if not ls or ls[1] is None or now - ls[0] > p.undo_window:
            return self.log.append({"t": now, "ev": "undo_noop"})
        _, ent, op = ls
        if op is not None and op is self.open:
            self._cancel_exit(now, bx, lat)
        side, held = bx.position_side()
        if side != ent["side"] or held <= 0:
            return self.log.append({"t": now, "ev": "undo_netted"})
        u = min(held, ent["qty"])
        if p.undo_mode == "trade":
            fills = bx.market_sell(now + lat, side, u)
            self.log.append({"t": now, "ev": "flatten", "reason": "undo_trade", "side": side, "held": u,
                             "sold": sum(f.qty for f in fills), "px": fills[0].price if fills else None})
        elif p.undo_mode == "scratch":
            px = min(0.99, ceil_c(ent["vwap"]))
            o = bx.place_resting(now + lat, side, "sell", px, u)
            self.timers.append((now + p.undo_rest_s, "scratch_end", o))
            self.log.append({"t": now, "ev": "undo_scratch", "px": px, "qty": u})
        else:
            self.log.append({"t": now, "ev": "undo_keep", "qty": u})

    def on_timer(self, now, kind, payload, bx, lat):
        if kind == "scratch_end":
            if payload.remaining > 0:
                bx.cancel(now + lat, payload)
            return
        return super().on_timer(now, kind, payload, bx, lat)
