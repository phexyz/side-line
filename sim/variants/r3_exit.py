"""Round 3, EXIT & INVENTORY lens, built on the round-2 champion (r2_select.SelectRest).

The round-2 exit work (r2_exit.ExitR2) was done on the round-1 base. Here its exit machinery is put on
top of the round-2 champion's play selection (dead-game filter, undo-last, Q4 sizing):

  merge / exit_on_skip / reprice_s / ask_off / H / exit_skew / skew_c   as in r2_exit.
  skew_eff     the inventory skew is measured against the inv_cap that applied to the last entry
               (q4_cap in Q4) instead of the base inv_cap (otherwise Q4 inventories of 3-6k contracts
               push the offer several cents below fair).
New exit knobs (round 3):
  take_edge    on every reprice, if the held side's best bid (last seller-hit print) is >= fair +
               take_edge + taker fee, IOC-sell up to take_frac of the position into it (the market has
               overshot our post-score fair). <0 off.
  lazy_off     at H, instead of dropping the offer, leave the whole position resting at fair + lazy_off
               until the next tap (<0 off).
  opp_exit     opposite-side tap that produced no entry: cancel our (now stale-high) offer and re-offer
               the held position at the post-score fair of OUR side from the model (the price falls).
  ent_skew     entry budget shrinks with same-side inventory.   decay_*  time-shaped exit offset.
  split        ladder exit (part of the position offered higher).  exit_lag  exit fair off an earlier mid.
Uses only press fields, guarded quotes at t <= now and our own orders/position.

Best (round 3) = plain port of the r2 exit stack, FULL run --seeds 12:
  python -m sim.evaluate --strategy sim.variants.r3_exit:ExitSel --seeds 12 --params \
   '{"chase":0.4,"min_edge":0.01,"rest_s":6,"rest_off":0.01,"rest_frac":1,"rest_min_over":0.02,
     "end_s":24,"undo_mode":"last","q4_cap":6000,"q4_usd":3000,"q4_exp":8000,
     "merge":true,"exit_on_skip":true,"reprice_s":1,"H":60,"ask_off":0}'
  ev_train 490.6 / ev_valid 338.5 -> ev_robust 338.5 (champion 280.0); realized robust 215.0 (champion 330.7),
  p10 -27.3 (champion -473.9), placebo EV wrongteam -870 / late10 -100.6 / early30 -171.7.
  Fresh seeds 48-95 (sw script): 326.2 vs champion 261.2. CAVEAT: --strict mode ev_robust 109.0 vs the
  champion's ~135-146: the gain leans on the default at-price (queue 0.5) fill rule for resting exits.
None of the new round-3 knobs beat it without trading train for valid (see the round-3 report).
"""
from __future__ import annotations

from dataclasses import dataclass

from model.fair_value import expected_price_after, parse_clock
from sim.strategy_ref import ceil_c, floor_c, fee_per_contract
from sim.variants.r2_exit import ExitR2, Params as _XP
from sim.variants.r2_select import SelectRest, Params as _SP


@dataclass
class Params(_XP, _SP):
    skew_eff: bool = True
    take_edge: float = -1.0
    take_frac: float = 1.0
    lazy_off: float = -1.0
    opp_exit: bool = False
    ent_skew: float = 0.0          # entry budget *= max(ent_floor, 1 - ent_skew * held_same_side / cap)
    ent_floor: float = 0.25
    decay_hi: float = 0.0          # time-shaped exit offset: decay_hi at the entry, moving linearly to
    decay_lo: float = 0.0          # decay_lo after decay_t seconds (added to exit_off)
    decay_t: float = 0.0           # <=0 off
    split: float = 0.0             # ladder exit: this fraction of the merged position rests at
    split_off: float = 0.02        # fair + split_off (+ ask floor), the rest at the normal target
    exit_lag: float = 0.0          # >0: exit fair = min(model off the current mid, model off the mid
                                   # exit_lag s before the press reached us) -> no double-counted jump


class ExitSel(ExitR2, SelectRest):
    """MRO: ExitSel -> ExitR2 -> SelectRest -> RestEntry -> EntryStrategy -> RefStrategy."""

    def __init__(self, params: Params | None = None, log=None):
        SelectRest.__init__(self, params if params is not None else Params(), log)
        self.last_op = None
        self.cap_eff = self.p.inv_cap

    def on_press(self, now, press, bx, lat):
        self._bx = bx
        self._press = press
        if press.action == "score":
            late = self._late(press)
            self.cap_eff = self.base.q4_cap if (late and self.base.q4_cap > 0) else self.base.inv_cap
        b, p = self.base, self.p
        saved = (b.cap_usd, b.q4_usd, p.cap_usd)
        before = self.open
        if press.action == "score" and p.ent_skew > 0:
            hs, hh = bx.position_side()
            if hs == (1 if press.team == "home" else -1) and hh > 0:
                k = max(p.ent_floor, 1.0 - p.ent_skew * hh / max(1.0, self.cap_eff))
                b.cap_usd, b.q4_usd, p.cap_usd = b.cap_usd * k, b.q4_usd * k, p.cap_usd * k
        try:
            ExitR2.on_press(self, now, press, bx, lat)
        finally:
            b.cap_usd, b.q4_usd, p.cap_usd = saved
        if (p.opp_exit and press.action == "score" and self.open is before and p.exit != "hold"
                and now - press.t_press <= p.stale_s):
            s_tap = 1 if press.team == "home" else -1
            hs, hh = bx.position_side()
            if hs == -s_tap and hh >= 1:
                self._opp_exit(now, press, bx, lat, hs)

    def _opp_exit(self, now, press, bx, lat, side):
        q = bx.quote(now)
        if q["mid"] is None:
            return
        fh, _ = expected_price_after(q["mid"], press.team == "home", press.points, press.period,
                                     parse_clock(press.clock))
        fair = fh if side == 1 else 1 - fh
        if self.open is not None:
            self._cancel_exit(now, bx, lat)
        op = {"side": side, "qty": 0.0, "vwap": None, "fair": fair, "rest": None, "t": now, "bids": [],
              "skip": True}
        self.open = op
        H = self._H(press)
        op["t_end"] = now + H
        self.timers.append((now + H, "exit", op))
        merge = self.p.merge
        self.p.merge = True
        try:
            ExitR2._post_exit(self, now, bx, lat, op)
        finally:
            self.p.merge = merge
        self.log.append({"t": now, "ev": "opp_exit", "side": side, "fair": fair})

    def _post_exit(self, now, bx, lat, op, reprice=False):
        p = self.p
        if p.exit_lag > 0 and not op.get("fair_adj") and getattr(self, "_press", None) is not None:
            op["fair_adj"] = True
            pr = self._press
            q0 = bx.quote(now - p.exit_lag)
            if q0["mid"] is not None and pr.action == "score":
                fh, _ = expected_price_after(q0["mid"], pr.team == "home", pr.points, pr.period,
                                             parse_clock(pr.clock))
                op["fair"] = min(op["fair"], fh if op["side"] == 1 else 1 - fh)
        cap, off = p.inv_cap, p.exit_off
        if p.skew_eff:
            p.inv_cap = self.cap_eff
        if p.decay_t > 0:
            x = min(1.0, max(0.0, (now - op["t"]) / p.decay_t))
            p.exit_off = off + p.decay_hi + (p.decay_lo - p.decay_hi) * x
        try:
            if p.split > 0:
                self._post_split(now, bx, lat, op, reprice)
            else:
                ExitR2._post_exit(self, now, bx, lat, op, reprice)
        finally:
            p.inv_cap, p.exit_off = cap, off
        if reprice and p.take_edge >= 0:
            self._take(now, bx, lat, op)

    def _post_split(self, now, bx, lat, op, reprice):
        """Two resting offers for the merged position: (1-split) at the normal target, split higher."""
        p = self.p
        s = op["side"]
        r2 = op.get("rest2")
        held = self._held_on(s)
        n2 = float(int(held * p.split))
        px2 = None
        if n2 >= 1:
            px2 = op["fair"] + p.exit_off + p.split_off
            _, ask = bx.side_quote(now, s)
            if p.ask_off > -1 and ask is not None:
                px2 = max(px2, ask + p.ask_off + p.split_off)
            px2 = min(ceil_c(px2 - 1e-9), 0.99)
        keep2 = r2 is not None and r2.remaining > 0 and px2 is not None and abs(r2.price - px2) < 1e-9
        if r2 is not None and not keep2:
            if r2.remaining > 0:
                bx.cancel(now + lat, r2)
            op["sold"] = op.get("sold", 0.0) + r2.filled
            op["rest2"] = r2 = None
        if keep2:
            n2 = r2.remaining
        # the normal exit for the rest: temporarily hide the split part from position_side via a wrapper
        rest_qty = held - (n2 if (keep2 or px2 is not None) else 0.0)
        self._qty_override = max(0.0, rest_qty)
        try:
            ExitR2._post_exit(self, now, bx, lat, op, reprice)
        finally:
            self._qty_override = None
        if not keep2 and px2 is not None:
            n2 = float(int(min(n2, self._held_on(s) - (op["rest"].remaining if op.get("rest") is not None else 0))))
            if n2 >= 1:
                op["rest2"] = bx.place_resting(now + lat, s, "sell", px2, n2)

    def _held_on(self, side):
        q = getattr(self, "_qty_override", None)
        if q is not None:
            return q
        return ExitR2._held_on(self, side)

    def _cancel_exit(self, now, bx, lat):
        op = self.open
        if op is not None and op.get("rest2") is not None:
            r2 = op["rest2"]
            if r2.remaining > 0:
                bx.cancel(now + lat, r2)
            op["sold"] = op.get("sold", 0.0) + r2.filled
            op["rest2"] = None
        ExitR2._cancel_exit(self, now, bx, lat)

    def _take(self, now, bx, lat, op):
        p = self.p
        s = op["side"]
        held = self._held_on(s)
        if held < 1:
            return
        bid, _ = bx.side_quote(now, s)
        if bid is None:
            return
        if bid < op["fair"] + p.take_edge + fee_per_contract(bid) - 1e-9:
            return
        n = float(int(held * p.take_frac))
        if n < 1:
            return
        lim = floor_c(bid)
        # take liquidity first, then rebuild the resting offer for what is left
        cur = op.get("rest")
        fills = bx.ioc(now + lat, s, "sell", lim, qty=n)
        if fills:
            self.log.append({"t": now, "ev": "take_exit", "side": s, "qty": sum(f.qty for f in fills),
                             "px": lim, "fair": op["fair"]})
            if cur is not None and cur.remaining > 0:
                ExitR2._post_exit(self, now, bx, lat, op, reprice=True)

    def on_timer(self, now, kind, payload, bx, lat):
        self._bx = bx
        p = self.p
        if kind == "exit" and payload is self.open and p.lazy_off >= 0 and p.exit == "maker_hold":
            op = payload
            off = p.exit_off
            p.exit_off = p.lazy_off
            sk = p.exit_skew
            p.exit_skew = 0.0
            ao = p.ask_off
            p.ask_off = -9.0
            try:
                op["rest_px_force"] = True
                ExitR2._post_exit(self, now, bx, lat, op)
            finally:
                p.exit_off, p.exit_skew, p.ask_off = off, sk, ao
            return
        return ExitR2.on_timer(self, now, kind, payload, bx, lat)
