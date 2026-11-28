"""Round 2, EXIT & INVENTORY lens, built on the round-1 champion (r1_entry_rest.RestEntry).

The entry (IOC sweep + gated resting remainder bid) is unchanged. What changes is how the position
bought by a tap is offered back:

  exit_off     resting exit target = fair_after + exit_off (champion: fair, i.e. 0).
  merge        one exit for the WHOLE same-side position (old carried contracts are re-offered at the
               new fair) instead of only this tap's contracts.
  exit_delay   post the exit d seconds after the entry instead of immediately ...
  ask_off      ... and never below the side's current ask + ask_off (the last buyer-initiated print):
               if the market has already repriced past our fair, a sell at fair would just be lifted
               below the market (adverse); offer at the market instead. (<= -1 disables.)
  reprice_s    re-check the exit every reprice_s seconds until H and raise it to ask + ask_off if the
               market traded higher (never lowers below fair + exit_off). 0 = off.
  H_late/late_s   exit window in the last late_s seconds of Q4/OT (game-phase aware H; <=0 off).
  undo_mode    all (champion: taker-dump the whole inventory) | last (dump only what the undone
               tap bought and still holds).
  exit_on_skip a same-side tap that produced no entry (no edge / inv_cap / FT) still re-offers the
               held same-side position at the NEW fair for H seconds (the jump is coming).
  exit_skew/skew_c   inventory-skewed target: += exit_skew * (skew_c - held / inv_cap), i.e. ask more
               when inventory is light, less when it is close to inv_cap (frees entry capacity).
  ratchet      reprices never lower the offer;  net_boost  bigger budget on opposite taps (netting).
An unchanged exit (same price and size) is left in place rather than cancel/re-posted.
Uses only the press, guarded quotes at t <= now and our own orders/position.

Best (round 2):  python -m sim.evaluate --strategy sim.variants.r2_exit:ExitR2 --seeds 12 --params \
  '{"chase":0.4,"min_edge":0.01,"rest_s":6,"rest_off":0.01,"rest_frac":1,"rest_min_over":0.02,
    "merge":true,"exit_on_skip":true,"ask_off":0,"H":60,"reprice_s":1,"exit_skew":0.03,"skew_c":0.5}'
"""
from __future__ import annotations

from dataclasses import dataclass

from model.fair_value import expected_price_after, parse_clock
from sim.strategy_ref import ceil_c
from sim.variants.r1_entry_rest import RestEntry, Params as _RP


@dataclass
class Params(_RP):
    exit_off: float = 0.0
    merge: bool = False
    exit_delay: float = 0.0
    ask_off: float = -9.0
    reprice_s: float = 0.0
    H_late: float = 0.0
    late_s: float = 0.0
    undo_mode: str = "all"
    init_ask: bool = True          # apply the ask floor to the first post too (else only to reprices)
    ratchet: bool = False          # a reprice never lowers the exit below its previous price
    exit_skew: float = 0.0         # inventory-skewed target: += exit_skew * (skew_c - held / inv_cap)
    skew_c: float = 0.0
    exit_on_skip: bool = False     # same-side tap without an entry: re-offer the held position at the new fair
    net_boost: float = 0.0         # opposite-side tap while holding: budget += net_boost * held * ask (closing part)


class ExitR2(RestEntry):
    def __init__(self, params: Params | None = None, log=None):
        super().__init__(params or Params(), log)
        self.last_op = None

    # ------------------------------------------------------------------ helpers
    def _held_on(self, side):
        s, h = self._bx.position_side()
        return h if s == side else 0.0

    def _own_left(self, op):
        got = op["qty"] + sum(o.filled for o in op.get("bids", []))
        sold = op.get("sold", 0.0) + (op["rest"].filled if op.get("rest") is not None else 0.0)
        return max(0.0, got - sold)

    def _post_exit(self, now, bx, lat, op, reprice=False):
        """(Re)post the single resting exit of `op`."""
        p = self.p
        s = op["side"]
        held = self._held_on(s)
        cur = op.get("rest")
        qty = float(int(held if p.merge else min(held, self._own_left(op))))
        px = op["fair"] + p.exit_off
        if p.exit_skew:
            px += p.exit_skew * (p.skew_c - held / max(1.0, p.inv_cap))
        if p.ask_off > -1 and (reprice or p.init_ask):
            _, ask = bx.side_quote(now, s)
            if ask is not None:
                px = max(px, ask + p.ask_off)
        if reprice and p.ratchet and op.get("px") is not None:
            px = max(px, op["px"])
        bids = [o.price for o in op.get("bids", []) if o.filled > 0]
        if bids and not p.merge:
            px = max(px, min(bids) + 0.01)
        px = min(ceil_c(px - 1e-9), 0.99) if qty >= 1 else None
        if cur is not None and px is not None and abs(cur.price - px) < 1e-9 and \
                abs(cur.remaining - qty) < 0.5 and cur.remaining > 0:
            return                                   # unchanged: keep queue position (live: no amend)
        if cur is not None:
            if cur.remaining > 0:
                bx.cancel(now + lat, cur)        # also brings the book up to now + lat
            op["sold"] = op.get("sold", 0.0) + cur.filled
            op["rest"] = None
            held = self._held_on(s)
            qty = float(int(held if p.merge else min(held, self._own_left(op))))
        if px is None or qty < 1:
            return
        op["rest"] = bx.place_resting(now + lat, s, "sell", px, qty)
        op["px"] = px

    def _cancel_exit(self, now, bx, lat):
        if self.open is not None and self.open.get("rest") is not None:
            self.open["sold"] = self.open.get("sold", 0.0) + self.open["rest"].filled
        super()._cancel_exit(now, bx, lat)

    def _H(self, press):
        p = self.p
        if p.late_s > 0 and p.H_late > 0 and press.period >= 4:
            left = parse_clock(press.clock)
            if press.period > 4 or left <= p.late_s:
                return p.H_late
        return p.H

    def _skip_exit(self, now, press, bx, lat, s):
        q = bx.quote(now)
        if q["mid"] is None:
            return
        fh, _ = expected_price_after(q["mid"], s == 1, press.points, press.period, parse_clock(press.clock))
        fair = fh if s == 1 else 1 - fh
        if self.open is not None:
            self._cancel_exit(now, bx, lat)
        op = {"side": s, "qty": 0.0, "vwap": None, "fair": fair, "rest": None, "t": now, "bids": [],
              "skip": True}
        self.open = op
        H = self._H(press)
        op["t_end"] = now + H
        self.timers.append((now + H, "exit", op))
        merge = self.p.merge
        self.p.merge = True
        try:
            self._post_exit(now, bx, lat, op)
        finally:
            self.p.merge = merge

    # ------------------------------------------------------------------ events
    def on_press(self, now, press, bx, lat):
        self._bx = bx
        p = self.p
        if press.action == "undo" and p.undo_mode == "last":
            op = self.last_op
            self.last_op = None
            if op is None:
                return
            left = self._own_left(op)
            if op is self.open:
                self._cancel_exit(now, bx, lat)
            for o in op.get("bids", []):
                if o.remaining > 0:
                    bx.cancel(now + lat, o)
            q = min(left, self._held_on(op["side"]))
            if q >= 1:
                bx.market_sell(now + lat, op["side"], float(int(q)))
            return
        before = self.open
        base_cap = p.cap_usd
        s_tap = 1 if press.team == "home" else -1
        if press.action == "score" and p.net_boost > 0:
            hs, hh = bx.position_side()
            if hs == -s_tap and hh > 0:
                _, ask = bx.side_quote(now, s_tap)
                if ask is not None:
                    p.cap_usd = base_cap + p.net_boost * hh * ask
        try:
            super().on_press(now, press, bx, lat)
        finally:
            p.cap_usd = base_cap
        op = self.open
        if op is None or op is before:
            if (p.exit_on_skip and press.action == "score" and op is before and p.exit != "hold"
                    and now - press.t_press <= p.stale_s and self._held_on(s_tap) >= 1):
                self._skip_exit(now, press, bx, lat, s_tap)
            return
        self.last_op = op
        # resting entry bids placed by the parent for this op (sell exits are added later)
        op["bids"] = [o for o in self.extra if o.action == "buy"]
        # replace the parent's immediate exit and exit timer
        if op.get("rest") is not None:
            bx.cancel(now + lat, op["rest"])
            op["rest"] = None
        self.timers = [t for t in self.timers if not (t[1] == "exit" and t[2] is op)]
        H = self._H(press)
        op["t_end"] = now + H
        if p.exit != "hold":
            self.timers.append((now + H, "exit", op))
            if p.exit_delay > 0:
                self.timers.append((now + p.exit_delay, "exit_post", op))
            else:
                self._post_exit(now, bx, lat, op)
            if p.reprice_s > 0:
                t = now + max(p.exit_delay, 0) + p.reprice_s
                while t < now + H - 1e-6:
                    self.timers.append((t, "exit_post", op))
                    t += p.reprice_s

    def on_timer(self, now, kind, payload, bx, lat):
        self._bx = bx
        if kind == "exit_post":
            if payload is self.open:
                self._post_exit(now, bx, lat, payload, reprice=True)
            return
        if kind == "rest_end":
            op, o = payload
            if o.remaining > 0:
                bx.cancel(now + lat, o)
            if op is self.open and o.filled > 0 and self.p.exit in ("maker_taker", "maker_hold"):
                if self.p.exit_delay <= 0 or now >= op["t_end"] - self.p.H + self.p.exit_delay:
                    self._post_exit(now, bx, lat, op)
            return
        super().on_timer(now, kind, payload, bx, lat)
