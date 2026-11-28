"""Round 2, PLAY SELECTION & RISK lens, built on the round-1 champion (r1_entry_rest.RestEntry).

The champion's entry (IOC sweep + gated resting remainder bid) and exit are unchanged. On top:

  end_s        dead-game filter: in Q4/OT with <= end_s seconds on the clock, a basket that still leaves
               the scorer behind cannot win the game, yet the fair-value model (smooth in time) predicts a
               big jump and the gated rest bid then buys a near-worthless longshot all the way down.
               Such taps are skipped. end_tie: also skip when the basket only ties (OT ~ coin flip).
  undo_mode    all (champion: taker-dump the whole inventory) | last (cancel the undone tap's rest bid and
               exit, market-sell only what that tap bought and still holds) | cancel (cancel the undone
               tap's rest bid / exit but keep its contracts).
  early_frac   entry budget multiplier for plays in periods < early_period (inventory bought early ties up
               inv_cap that the high-value Q4 plays need). 0 = skip early plays.
  q4_cap       inv_cap used for plays in Q4/OT (others use inv_cap). <=0: same as inv_cap.
  q4_tl        "late" = period >= 4 and clock <= q4_tl seconds (default 720 = all of Q4).
  max_age      skip taps whose uplink age (server - phone time) exceeds this (slow humans).
  min_move_late  min_move used for late plays (others use min_move); <0 = same.
  q4_usd / q4_exp   per-entry $ cap and max exposure for late plays (size up where the timing edge is).
  late_period  which periods count as "late" (default 4 = Q4 and OT).
  dead_mode / rest_pmin / rest_pmax / ft_tl   tested, not adopted (see below).
Only press fields, guarded quotes (t <= now) and our own orders/position are used.

Best (round 2), full run --seeds 12:
  python -m sim.evaluate --strategy sim.variants.r2_select:SelectRest --seeds 12 --params \
   '{"chase":0.4,"min_edge":0.01,"rest_s":6,"rest_off":0.01,"rest_frac":1,"rest_min_over":0.02,
     "end_s":24,"undo_mode":"last","q4_cap":6000,"q4_usd":3000,"q4_exp":8000}'
  ev_train 434.6 / ev_valid 280.0 -> ev_robust 280.0 (champion 216.3), realized robust 330.7, p10 -473.9,
  placebo EV wrongteam -898 / late10 -53.8 / early30 -55.7 (late10 on fresh seeds 3-11: about -39).
Why each piece:
  * end_s=24 (shot clock): removes the dead-game buys (+21 valid EV on its own).
  * undo_mode=last: stops the UNDO from taker-dumping good inventory (about +25 on both splits). On its
    own it pushes placebo_late10 EV positive (+38), because it removes a cost that late presses pay too.
  * Bigger Q4 IOC size (q4_usd 3000): the IOC only profits on fresh presses (real-press IOC EV +94/game,
    10 s-late IOC EV +3), so more size where the edge is concentrated raises train EV and makes late
    presses lose (late10 -54). Valid is liquidity-limited, so its EV is unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from model.fair_value import parse_clock
from sim.variants.r1_entry_rest import RestEntry, Params as _RP


@dataclass
class Params(_RP):
    end_s: float = 0.0
    end_tie: bool = False
    undo_mode: str = "all"          # all | last | cancel
    undo_window: float = 15.0
    early_period: int = 1
    early_frac: float = 1.0
    q4_cap: float = 0.0
    q4_tl: float = 720.0
    late_period: int = 4            # plays in periods >= late_period (and clock <= q4_tl in that period) are "late"
    q4_usd: float = 0.0             # cap_usd for late plays (<=0: same)
    q4_exp: float = 0.0             # max_exposure_usd for late plays (<=0: same)
    max_age: float = 1e9
    min_move_late: float = -1.0
    dead_mode: str = "skip"         # skip | norest (dead-game taps: IOC only, no resting bid)
    rest_pmin: float = 0.0          # no resting bid when the scorer side's ask is below this
    rest_pmax: float = 1.0          # ... or above this
    ft_tl: float = -1.0             # >=0 (needs trade_ft): trade free throws only in Q4/OT with clock <= ft_tl


class SelectRest(RestEntry):
    def __init__(self, params: Params | None = None, log=None):
        super().__init__(replace(params) if params is not None else Params(), log)
        self.base = replace(self.p)
        self.last_tap = None            # (t, open-dict, extra orders, qty bought, side)

    def _late(self, press):
        p = self.p
        return press.period > p.late_period or (press.period == p.late_period and parse_clock(press.clock) <= p.q4_tl)

    def _dead(self, press):
        p = self.p
        if p.end_s <= 0 or press.period < 4 or parse_clock(press.clock) > p.end_s:
            return False
        sm = press.home_score_before - press.away_score_before
        sm = sm if press.team == "home" else -sm
        after = sm + press.points
        return after < 0 or (p.end_tie and after == 0)

    def on_press(self, now, press, bx, lat):
        p, b = self.p, self.base
        if press.action == "undo":
            return self._undo(now, press, bx, lat)
        norest = False
        if self._dead(press):
            if p.dead_mode == "skip":
                return self.log.append({"t": now, "ev": "skip_dead", "play": press.play_id})
            norest = True
        if p.rest_pmin > 0 or p.rest_pmax < 1:
            _, a = bx.side_quote(now, 1 if press.team == "home" else -1)
            if a is not None and (a < p.rest_pmin or a > p.rest_pmax):
                norest = True
        if norest:
            p.rest_s = 0.0
        if press.points == 1 and p.ft_tl >= 0 and (press.period < 4 or parse_clock(press.clock) > p.ft_tl):
            return self.log.append({"t": now, "ev": "skip_ft", "play": press.play_id})
        if now - press.t_press > p.max_age:
            return self.log.append({"t": now, "ev": "skip_age", "play": press.play_id})
        late = self._late(press)
        if press.period < b.early_period:
            if b.early_frac <= 0:
                return self.log.append({"t": now, "ev": "skip_early", "play": press.play_id})
            p.cap_usd = b.cap_usd * b.early_frac
        if late and b.q4_cap > 0:
            p.inv_cap = b.q4_cap
        if late and b.q4_usd > 0:
            p.cap_usd = b.q4_usd
        if late and b.q4_exp > 0:
            p.max_exposure_usd = b.q4_exp
        if late and b.min_move_late >= 0:
            p.min_move = b.min_move_late
        is_double = now - self.last_press.get((press.team, press.points), -1e9) < b.dedupe_s
        n0, ex0 = len(self.log), set(id(o) for o in self.extra)
        side0, held0 = bx.position_side()
        try:
            super().on_press(now, press, bx, lat)
        finally:
            p.cap_usd, p.inv_cap, p.min_move, p.rest_s = b.cap_usd, b.inv_cap, b.min_move, b.rest_s
            p.max_exposure_usd = b.max_exposure_usd
        if is_double:
            return
        ent = next((r for r in self.log[n0:] if r.get("ev") == "entry"), None)
        if ent is None:
            self.last_tap = None
            return
        self.last_tap = {"t": now, "op": self.open, "extra": [o for o in self.extra if id(o) not in ex0],
                         "qty": ent["qty"], "side": ent["side"]}

    def _undo(self, now, press, bx, lat):
        p = self.p
        if p.undo_mode == "all":
            self.last_tap = None
            return self._flatten(now, bx, lat, reason="undo")
        lt, self.last_tap = self.last_tap, None
        if lt is None or now - lt["t"] > p.undo_window:
            return self.log.append({"t": now, "ev": "undo_noop"})
        bought = lt["qty"]
        sold = 0.0
        orders = list(lt["extra"])
        op = lt["op"]
        if op is not None and op.get("rest") is not None:
            orders.append(op["rest"])
        for o in orders:
            if o.action == "buy":
                bought += o.filled
            else:
                sold += o.filled
            if o.remaining > 0:
                bx.cancel(now + lat, o)
        if op is not None and op is self.open:
            self.open = None
        # exits for rest fills may have been posted at rest_end into self.extra after the tap
        for o in list(self.extra):
            if o not in lt["extra"] and o.action == "sell" and o.side == lt["side"] and o.t_placed >= lt["t"]:
                sold += o.filled
                if o.remaining > 0:
                    bx.cancel(now + lat, o)
        self.extra = [o for o in self.extra if o.remaining > 0]
        if p.undo_mode != "last":
            return self.log.append({"t": now, "ev": "undo_keep"})
        side, held = bx.position_side()
        left = min(bought - sold, held if side == lt["side"] else 0.0)
        if left < 1:
            return
        fills = bx.market_sell(now + lat, side, left)
        self.log.append({"t": now, "ev": "flatten", "reason": "undo_last", "side": side, "held": held,
                         "sold": sum(f.qty for f in fills), "px": fills[0].price if fills else None})
