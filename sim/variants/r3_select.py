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
                 pm_lag + max_premove  the scorer side's mid rose by <= max_premove * expected move over
                               the last pm_lag s (the market has not repriced yet)
               overrides: any Params field (chase, jump_k, rest_min_over, rest_off, min_edge, ...).
  px_scale     names of thresholds (e.g. rest_min_over, min_move) multiplied by 4*a*(1-a), a = scorer-side
               ask: the edge / move needed scales with the fee and the remaining price range, so lopsided
               prices (where every move is small in cents) are not excluded by a flat cent threshold.
               px_floor: never scaled below this (or the base value if lower). px_late_only: Q4/OT only.
  The overrides are applied only for the duration of the entry decision; exits, timers and undo
  handling use the base parameters.
Only press fields, guarded quotes (t <= now) and our own orders/position are used.

Best (round 3): relax the champion's resting-bid gate (rest_min_over 0.02 -> 0.01) only for FRESH Q4 taps,
i.e. Q4/OT presses where the scorer side's mid has risen by <= 0.3 x the expected move over the last 5 s
(the market has not repriced yet; on a real tap the fan is ~2.75 s ahead, so this almost always holds):
  python -m sim.evaluate --strategy sim.variants.r3_select:SelectR3 --seeds 12 --params \
   '{"chase":0.4,"min_edge":0.01,"rest_s":6,"rest_off":0.01,"rest_frac":1,"rest_min_over":0.02,
     "end_s":24,"undo_mode":"last","q4_cap":6000,"q4_usd":3000,"q4_exp":8000,
     "cls_over":[[{"pmin_period":4,"pm_lag":5,"max_premove":0.3},{"rest_min_over":0.01}]]}'
  ev_train 469.9 / ev_valid 348.6 -> ev_robust 348.6 (champion 280.0); realized robust 708.2 (330.7),
  p10 +170.3 (-473.9), realized_sd 548 (644); placebo EV wrongteam -1237 / late10 -51.4 / early30 -30.4.
  Fresh seeds 12-59: 317.4 vs champion 253.2. Strict mode: 152.7 vs 146.1.
  48-seed placebos: late10 -66.2 (champion -59.3), early30 -20.3 (champion -16.4; seeds 0-11 block +7.6).
Why: in Q4 the post-score repricing is large and slow enough that a resting bid only 1c above the
pre-tap ask still gets filled by stale sellers below fair (mostly lead-extending baskets on 0.8-0.9
favourites, where the flat 2c gate blocked the bid). Without the freshness condition the same Q4
relaxation gives 347.8 but late10 only -31.7 (-19 on 36 seeds): on late taps the market has already
moved and the relaxed bid then harvests generic drift. The freshness condition keeps it timing-specific.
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


def _match(cond, press, move=None, premove=None):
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
    if "max_premove" in cond and (premove is None or move is None or premove > cond["max_premove"] * move):
        return False
    return True


class ClassOverMixin:
    """Per-play-class parameter overrides around the entry decision (needs self.p, self.base, self._late)."""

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
        premove = None
        lags = [c["pm_lag"] for c, _ in p.cls_over if "pm_lag" in c]
        if lags and q["mid"] is not None:
            q0 = bx.quote(now - lags[0])
            if q0["mid"] is not None:
                premove = q["mid"] - q0["mid"]
                premove = premove if press.team == "home" else -premove
        ov = {}
        for cond, o in p.cls_over:
            if _match(cond, press, move, premove):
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


class SelectR3(ClassOverMixin, SelectRest):
    pass
