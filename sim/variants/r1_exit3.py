"""Round 1, EXIT lens, variant 3: ExitV1 (undo-last, merged same-side exit at fair-1c) plus a
trailing exit: from `trail_start` s after entry, every `trail_dt` s the unfilled resting exit is
re-posted at max(current price, side_mid + trail_gap) (and optionally lowered toward the market when
it sits far above it: `trail_down`). Late fills at the original fair are adversely selected (the
market is trending through our price), so lifting the offer once the market reaches it avoids being
picked off, while the first-seconds overshoot fills are kept.
"""
from __future__ import annotations

from dataclasses import dataclass

from sim.strategy_ref import ceil_c
from sim.variants.r1_exit import ExitV1, Params as _P1


@dataclass
class Params(_P1):
    merge_same: bool = True
    exit_off: float = -0.01
    trail_start: float = 12.0
    trail_dt: float = 2.0
    trail_gap: float = 0.01
    trail_down: float = 0.0      # >0: if price > mid + trail_down, lower it to mid + trail_down


class ExitV3(ExitV1):
    def on_press(self, now, press, bx, lat):
        super().on_press(now, press, bx, lat)
        tr = self.last_trade
        if (press.action == "score" and tr is not None and tr["t"] == now and tr.get("rest") is not None
                and self.p.trail_start < self.p.rest_H):
            self.timers.append((now + self.p.trail_start, "trail", tr))

    def on_timer(self, now, kind, payload, bx, lat):
        if kind != "trail":
            return super().on_timer(now, kind, payload, bx, lat)
        tr = payload
        p = self.p
        if tr not in self.trades or tr.get("rest") is None or tr["rest"].remaining <= 0:
            return
        q = bx.quote(now)
        if q["mid"] is None:
            return
        m = q["mid"] if tr["side"] == 1 else 1 - q["mid"]
        r = tr["rest"]
        new = r.price
        if m + p.trail_gap > r.price:
            new = ceil_c(m + p.trail_gap)
        elif p.trail_down > 0 and r.price > m + p.trail_down:
            new = max(ceil_c(tr["vwap"] + 0.01), ceil_c(m + p.trail_down))
        new = min(0.99, new)
        if abs(new - r.price) > 1e-9:
            bx.cancel(now + lat, r)
            tr["rest"] = bx.place_resting(now + lat, tr["side"], "sell", new, r.remaining)
        if now + p.trail_dt < tr["t"] + p.rest_H:
            self.timers.append((now + p.trail_dt, "trail", tr))
