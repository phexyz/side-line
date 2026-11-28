"""Round 1, play-selection & risk lens, variant 3: SelectStrategy + passive inventory unwind.

The champion (maker_hold) stops working the exit after H s and carries whatever is left. That carry is
zero-EV but it (a) piles up inventory that blocks later good entries via inv_cap and (b) drives the
realized variance. Here, when a trade's exit window ends, the unfilled remainder is offered passively
(maker fee only) at side_mid + unload_off for unload_s seconds; anything left is then carried as before.
All unwind orders are cancelled when a new score entry arrives (so an opposite tap never turns them
into a short), and an UNDO only unwinds the undone tap's entry (targeted undo from SelectStrategy).
"""
from __future__ import annotations

from dataclasses import dataclass

from sim.strategy_ref import ceil_c
from sim.variants.r1_select import Params as _P1, SelectStrategy


@dataclass
class Params(_P1):
    unload_off: float = 0.01
    unload_s: float = 60.0
    unload_min_px: float = 0.0       # only unwind sides priced at least this


class UnwindStrategy(SelectStrategy):
    def __init__(self, params: Params | None = None, log=None):
        super().__init__(params or Params(), log)
        self.unload = []

    def _cancel_unload(self, now, bx, lat):
        for o in self.unload:
            if o.remaining > 0:
                bx.cancel(now + lat, o)
        self.unload = []

    def on_press(self, now, press, bx, lat):
        if press.action == "score":
            self._cancel_unload(now, bx, lat)
        return super().on_press(now, press, bx, lat)

    def on_timer(self, now, kind, payload, bx, lat):
        if kind == "unload_end":
            if payload.remaining > 0:
                bx.cancel(now + lat, payload)
            return
        if kind == "exit" and payload is self.open:
            op = self.open
            rest = op.get("rest")
            left = op["qty"] - (rest.filled if rest is not None else 0.0)
            self._cancel_exit(now, bx, lat)
            side, held = bx.position_side()
            u = min(held, left) if side == op["side"] else 0.0
            if u >= 1:
                bid, ask = bx.side_quote(now, side)
                q = bx.quote(now)
                if q["mid"] is None:
                    return
                m = q["mid"] if side == 1 else 1 - q["mid"]
                if m < self.p.unload_min_px:
                    return
                px = min(0.99, ceil_c(m + self.p.unload_off))
                o = bx.place_resting(now + lat, side, "sell", px, u)
                self.unload.append(o)
                self.timers.append((now + self.p.unload_s, "unload_end", o))
                self.log.append({"t": now, "ev": "unload", "px": px, "qty": u})
            return
        return super().on_timer(now, kind, payload, bx, lat)
