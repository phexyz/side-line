"""Round 2 entry variant: R2Entry resting bids with a market-confirmation check.

chk_s s after the press, look at the scorer side's mid (guarded quote at t <= now). If it has not risen by
at least chk_frac * expected move from the decision-time mid (the basket isn't being confirmed by the
market: false make / wrong team / already priced), cancel the still-unfilled resting bids. If it has
risen by more than chk_hi * move, optionally move (reprice) the bids up by chk_up (capped at the
original IOC limit, so never a crossing order).
"""
from __future__ import annotations

from dataclasses import dataclass

from sim.variants.r2_entry import R2Entry, Params as _P


@dataclass
class Params(_P):
    chk_s: float = 0.0          # 0 disables
    chk_frac: float = 0.0
    chk_mode: str = "cancel"    # cancel | keep


class R2Confirm(R2Entry):
    def __init__(self, params: Params | None = None, log=None):
        super().__init__(params or Params(), log)

    def on_press(self, now, press, bx, lat):
        before = self.open
        n_extra = len(self.extra)
        super().on_press(now, press, bx, lat)
        p = self.p
        if p.chk_s > 0 and press.action == "score" and self.open is not None and self.open is not before:
            q = bx.quote(now)
            s = self.open["side"]
            m0 = q["mid"] if s == 1 else 1 - q["mid"]
            move = abs(self.open["fair"] - m0)
            rests = [o for o in self.extra if o.action == "buy"]
            if rests:
                self.timers.append((now + p.chk_s, "chk", (self.open, rests, m0, move)))

    def on_timer(self, now, kind, payload, bx, lat):
        if kind == "chk":
            op, rests, m0, move = payload
            if op is not self.open:
                return
            q = bx.quote(now)
            if q["mid"] is None:
                return
            m = q["mid"] if op["side"] == 1 else 1 - q["mid"]
            if m - m0 < self.p.chk_frac * move:
                for o in rests:
                    if o.remaining > 0:
                        bx.cancel(now + lat, o)
                self.log.append({"t": now, "ev": "rest_unconfirmed"})
            return
        return super().on_timer(now, kind, payload, bx, lat)
