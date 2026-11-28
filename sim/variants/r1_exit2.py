"""Round 1, EXIT lens, variant 2: ExitV1 (undo-last + merged same-side exit at fair-1c) plus
  * ladder: split the resting exit into two clips, at tgt and tgt + ladder_step (0 = one clip).
  * late_rest_H: in the last `late_T` seconds of regulation / OT, work the exit for this long instead.
  * opp_rest: if an opposite entry only partly nets an existing position, rest the leftover of the
    old side at its post-score fair + exit_off (instead of just carrying it).
"""
from __future__ import annotations

from dataclasses import dataclass

from model.fair_value import parse_clock
from sim.strategy_ref import ceil_c
from sim.variants.r1_exit import ExitV1, Params as _P1


@dataclass
class Params(_P1):
    merge_same: bool = True
    exit_off: float = -0.01
    ladder_step: float = 0.0
    ladder_frac: float = 0.5        # fraction of qty in the first (cheaper) clip
    late_rest_H: float = 0.0        # 0 = same as rest_H
    late_T: float = 360.0
    opp_rest: bool = False


class _Multi:
    """Several resting orders presented as one (filled / remaining / cancel)."""
    def __init__(self, orders):
        self.orders = orders

    @property
    def filled(self):
        return sum(o.filled for o in self.orders)

    @property
    def remaining(self):
        return sum(o.remaining for o in self.orders)


class ExitV2(ExitV1):
    def _cancel_rest(self, now, bx, lat, tr):
        r = tr.get("rest")
        if r is None:
            return
        for o in (r.orders if isinstance(r, _Multi) else [r]):
            if o.remaining > 0:
                bx.cancel(now + lat, o)

    def on_press(self, now, press, bx, lat):
        self._press = press
        n0 = len(self.trades)
        side0, held0 = bx.position_side()
        super().on_press(now, press, bx, lat)
        p = self.p
        if (press.action != "score" or not self.trades or self.trades[-1] is not self.last_trade
                or self.last_trade["t"] != now):
            return
        tr = self.trades[-1]
        # ---- ladder: replace the single clip with two
        r = tr.get("rest")
        if r is not None and not isinstance(r, _Multi) and p.ladder_step > 0 and r.qty >= 2:
            bx.cancel(now + lat, r)
            q1 = float(int(r.qty * p.ladder_frac))
            q2 = r.qty - q1
            o1 = bx.place_resting(now + lat, tr["side"], "sell", r.price, q1) if q1 > 0 else None
            o2 = bx.place_resting(now + lat, tr["side"], "sell", min(0.99, ceil_c(r.price + p.ladder_step)), q2)
            tr["rest"] = _Multi([o for o in (o1, o2) if o is not None])
        # ---- opposite leftover
        side1, held1 = bx.position_side()
        if p.opp_rest and side1 != 0 and side1 != tr["side"] and held1 > 0:
            old_fair = 1 - tr["fair"]
            px = min(0.99, max(0.01, ceil_c(old_fair + p.exit_off)))
            tr["rest"] = bx.place_resting(now + lat, side1, "sell", px, held1)
        # ---- phase-adaptive rest time
        if p.late_rest_H > 0:
            T = parse_clock(press.clock)
            late = press.period >= 5 or (press.period == 4 and T <= p.late_T)
            if late:
                self.timers = [(t, k, pl) if pl is not tr else (now + p.late_rest_H, k, pl)
                               for (t, k, pl) in self.timers]
