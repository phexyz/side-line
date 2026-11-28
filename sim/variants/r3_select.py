"""Round 3, PLAY SELECTION & RISK lens, built on the round-2 champion (r2_select.SelectRest).

Play-class dependent parameters: the champion prices every play with the same knobs. Here a press is
classified from information on the tap only (period, clock, score before, points, team) and the
entry knobs can be overridden per class, so aggressive pricing can be confined to the plays whose
edge is concentrated (late, close games) while the rest keep the conservative champion pricing.

  cls_over     list of [condition, overrides] pairs, applied in order (later ones win). A condition is
               a dict with any of:
                 pmin_period   period >= this
                 max_clock     clock (s left in period) <= this (applies only in the last period
                               considered, i.e. period == 4 or OT if pmin_period >= 4)
                 max_margin    |scorer margin after the basket| <= this
                 min_after / max_after   scorer margin after the basket in [min_after, max_after]
                 pts           list of point values the press must be in
                 min_jump / max_jump   model expected move (from the current mid) in this range
               overrides: any Params field (chase, jump_k, rest_min_over, rest_off, min_edge, ...).
  px_scale     names of thresholds (e.g. rest_min_over, min_move) multiplied by 4*a*(1-a), a = scorer-side
               ask: the edge / move needed scales with the fee and the remaining price range, so lopsided
               prices (where every move is small in cents) are not excluded by a flat cent threshold.
               px_floor: never scaled below this (or the base value if lower). px_late_only: Q4/OT only.
  The overrides are applied only for the duration of the entry decision; exits, timers and undo
  handling use the base parameters.
Only press fields, guarded quotes (t <= now) and our own orders/position are used.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from model.fair_value import expected_price_after, parse_clock
from sim.variants.r2_select import SelectRest, Params as _SP


@dataclass
class Params(_SP):
    cls_over: list = field(default_factory=list)
    px_scale: list = field(default_factory=list)   # names of thresholds scaled by 4*a*(1-a) (a = scorer ask)
    px_floor: float = 0.0                          # ... never below this
    px_late_only: bool = False                     # ... only for late (Q4/OT) plays


def _match(cond, press, move=None):
    per = press.period
    clock = parse_clock(press.clock)
    sm = press.home_score_before - press.away_score_before
    sm = sm if press.team == "home" else -sm
    after = sm + press.points
    if "pmin_period" in cond and per < cond["pmin_period"]:
        return False
    if "pmax_period" in cond and per > cond["pmax_period"]:
        return False
    if "max_clock" in cond and per <= 4 and clock > cond["max_clock"]:
        return False
    if "max_margin" in cond and abs(after) > cond["max_margin"]:
        return False
    if "min_after" in cond and after < cond["min_after"]:
        return False
    if "max_after" in cond and after > cond["max_after"]:
        return False
    if "pts" in cond and press.points not in cond["pts"]:
        return False
    if "min_jump" in cond and (move is None or move < cond["min_jump"]):
        return False
    if "max_jump" in cond and (move is None or move > cond["max_jump"]):
        return False
    return True


class SelectR3(SelectRest):
    def on_press(self, now, press, bx, lat):
        p = self.p
        if press.action != "score" or not (p.cls_over or p.px_scale):
            return super().on_press(now, press, bx, lat)
        move = None
        q = bx.quote(now)
        if q["mid"] is not None:
            _, j = expected_price_after(q["mid"], press.team == "home", press.points, press.period,
                                        parse_clock(press.clock))
            move = abs(j)
        ov = {}
        for cond, o in p.cls_over:
            if _match(cond, press, move):
                ov.update(o)
        if p.px_scale and (not p.px_late_only or self._late(press)):
            _, a = bx.side_quote(now, 1 if press.team == "home" else -1)
            if a is not None:
                w = 4 * a * (1 - a)
                for k in p.px_scale:
                    v = ov.get(k, getattr(p, k))
                    ov[k] = max(min(p.px_floor, v), v * w)
        if not ov:
            return super().on_press(now, press, bx, lat)
        saved_p = {k: getattr(p, k) for k in ov}
        saved_b = {k: getattr(self.base, k) for k in ov}
        for k, v in ov.items():
            setattr(p, k, v)
            setattr(self.base, k, v)
        try:
            return super().on_press(now, press, bx, lat)
        finally:
            for k, v in saved_p.items():
                setattr(p, k, v)
            for k, v in saved_b.items():
                setattr(self.base, k, v)
