"""Round 2, play selection & risk: SelectRest + a market-contradiction guard against wrong taps.

guard_s seconds after an entry, look at the scorer side's mid (guarded quote, t <= now). A real basket
moves it UP within ~0.5-2 s; a false make / wrong-team tap leaves it flat or moves it DOWN. If the
scorer-side mid has fallen by more than guard_drop (in $) since the decision, the tap is treated as
contradicted: the still-unfilled resting bid of that tap is cancelled (guard_mode 'cancel') and, with
guard_mode 'dump', what the tap already bought is also market-sold (same unwind as an UNDO).
"""
from __future__ import annotations

from dataclasses import dataclass

from sim.variants.r2_select import SelectRest, Params as _P


@dataclass
class Params(_P):
    guard_s: float = 0.0            # 0 disables
    guard_drop: float = 0.01
    guard_mode: str = "cancel"      # cancel | dump


class GuardSelect(SelectRest):
    def __init__(self, params: Params | None = None, log=None):
        super().__init__(params or Params(), log)

    def on_press(self, now, press, bx, lat):
        before = self.last_tap
        super().on_press(now, press, bx, lat)
        lt = self.last_tap
        if self.p.guard_s > 0 and press.action == "score" and lt is not None and lt is not before:
            q = bx.quote(now)
            if q["mid"] is not None:
                lt["mid0"] = q["mid"] if lt["side"] == 1 else 1 - q["mid"]
                self.timers.append((now + self.p.guard_s, "guard", lt))

    def on_timer(self, now, kind, payload, bx, lat):
        if kind != "guard":
            return super().on_timer(now, kind, payload, bx, lat)
        lt = payload
        if lt is not self.last_tap:
            return
        q = bx.quote(now)
        if q["mid"] is None:
            return
        m = q["mid"] if lt["side"] == 1 else 1 - q["mid"]
        if lt["mid0"] - m < self.p.guard_drop - 1e-9:
            return
        self.log.append({"t": now, "ev": "guard_trip", "drop": lt["mid0"] - m})
        if self.p.guard_mode == "dump":
            mode, self.p.undo_mode = self.p.undo_mode, "last"
            try:
                self._undo(now, None, bx, lat)
            finally:
                self.p.undo_mode = mode
            return
        for o in lt["extra"]:
            if o.action == "buy" and o.remaining > 0:
                bx.cancel(now + lat, o)
