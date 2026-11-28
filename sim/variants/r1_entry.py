"""Round 1, entry & pricing lens: a configurable entry engine on top of RefStrategy.

Knobs (all default to the reference behaviour, so Params() == RefStrategy):
  ref_lag / ref_mode   reference price for the fair-value jump: the mid `ref_lag` s BEFORE the press
                       ('pre'), the current mid ('now'), or the more conservative of the two ('min').
  jump_k               multiply the model's expected jump (calibration shrink).
  max_premove          skip when the scorer side already moved more than this fraction of the jump.
  size_e0 / size_e1    edge-proportional size: budget = cap * clip((edge - e0) / (e1 - e0), floor, 1),
                       edge = fair - fee - ask at the decision time (size_e1 <= 0 disables).
  ladder               split the entry into IOC tranches with a cumulative budget that shrinks as the
                       price climbs towards fair: at level L the cumulative spend is capped at
                       cap * clip((fair - fee(L) - L - e0) / (e1 - e0), floor, 1).
  rest_s / rest_off    rest the unfilled remainder as a bid at limit - rest_off for rest_s seconds.
Everything uses only the press, the guarded quotes (t <= now) and our own position.
"""
from __future__ import annotations

from dataclasses import dataclass

from model.fair_value import expected_price_after, parse_clock
from sim.strategy_ref import Params as _BaseParams, RefStrategy, fee_per_contract, floor_c, ceil_c


@dataclass
class Params(_BaseParams):
    ref_lag: float = 0.0
    ref_mode: str = "now"          # now | pre | min
    jump_k: float = 1.0
    max_premove: float = 9.0       # fraction of expected move
    size_e0: float = 0.0
    size_e1: float = 0.0           # <= 0: flat sizing
    size_floor: float = 0.0
    size_px: float = 0.0           # >0: also scale budget by min(1, price/size_px) (cheap-side haircut)
    ladder: bool = False
    ladder_step: float = 0.01
    rest_s: float = 0.0
    rest_off: float = 0.0
    rest_frac: float = 1.0         # fraction of unspent budget to rest
    gate_lag: float = 0.0          # >0: staleness gate - how far the scorer side moved over the last gate_lag s
    gate_frac: float = 9.0         # skip if that move > gate_frac * expected move ...
    gate_rest_only: bool = False   # ... or only drop the resting remainder
    rest_improve: float = -1.0     # >=0: only rest if the bid price is >= current best bid + rest_improve
    rest_cap_ask: float = 9.0      # rest price <= current ask + rest_cap_ask
    rest_min_over: float = -9.0    # only rest if the rest price >= current ask + rest_min_over
    exit_ref: str = "model"        # exit target from: model (unscaled fair off the current mid) | entry


class EntryStrategy(RefStrategy):
    def __init__(self, params: Params | None = None, log=None):
        super().__init__(params or Params(), log)
        self.extra = []            # extra resting orders (entry bids / their exits)

    # ------------------------------------------------------------------ helpers
    def _fair_side(self, mid, s, press):
        fh, jump = expected_price_after(mid, s == 1, press.points, press.period, parse_clock(press.clock))
        k = self.p.jump_k
        fh = mid + k * (fh - mid)
        return (fh if s == 1 else 1 - fh), abs(jump) * k

    def _frac(self, edge):
        p = self.p
        if p.size_e1 <= 0:
            return 1.0
        x = (edge - p.size_e0) / max(1e-9, p.size_e1 - p.size_e0)
        return max(p.size_floor, min(1.0, x))

    def _cancel_exit(self, now, bx, lat):
        for o in self.extra:
            if o.remaining > 0:
                bx.cancel(now + lat, o)
        self.extra = []
        super()._cancel_exit(now, bx, lat)

    # ------------------------------------------------------------------ events
    def on_press(self, now, press, bx, lat):
        p = self.p
        if press.action == "undo":
            return self._flatten(now, bx, lat, reason="undo")
        if now - press.t_press > p.stale_s:
            return
        key = (press.team, press.points)
        if now - self.last_press.get(key, -1e9) < p.dedupe_s:
            return
        self.last_press[key] = now
        if press.points == 1 and not p.trade_ft:
            return
        s = 1 if press.team == "home" else -1
        q = bx.quote(now)
        if q["mid"] is None:
            return
        side_px = lambda m: m if s == 1 else 1 - m
        fair_now, move_now = self._fair_side(q["mid"], s, press)
        fh0, _ = expected_price_after(q["mid"], s == 1, press.points, press.period, parse_clock(press.clock))
        fair_exit = fh0 if s == 1 else 1 - fh0
        fair, move = fair_now, move_now
        premove = 0.0
        if p.ref_lag > 0:
            # reference from before the press (server clock; phone clocks are not trusted)
            t_ref = now - p.ref_lag
            q0 = bx.quote(t_ref)
            if q0["mid"] is not None:
                premove = side_px(q["mid"]) - side_px(q0["mid"])
                fair_pre, move_pre = self._fair_side(q0["mid"], s, press)
                if p.ref_mode == "pre":
                    fair, move = fair_pre, move_pre
                elif p.ref_mode == "min":
                    if fair_pre < fair_now:
                        fair, move = fair_pre, move_pre
        bid_s, ask = bx.side_quote(now, s)
        if ask is None or move < p.min_move:
            return
        allow_rest = True
        if p.gate_lag > 0:
            qg = bx.quote(now - p.gate_lag)
            if qg["mid"] is not None and side_px(q["mid"]) - side_px(qg["mid"]) > p.gate_frac * move:
                if not p.gate_rest_only:
                    return self.log.append({"t": now, "ev": "skip_stale_mkt", "play": press.play_id})
                allow_rest = False
        if premove > p.max_premove * move:
            return self.log.append({"t": now, "ev": "skip_premove", "play": press.play_id})
        lim_edge = fair - fee_per_contract(fair) - p.min_edge
        lim_chase = ask + p.chase * move
        limit = floor_c(min(lim_edge, lim_chase, p.pmax))
        if limit < max(p.pmin, 0.01) or limit < ask - 0.005:
            return
        if self.open:
            self._cancel_exit(now, bx, lat)
        side_now, held = bx.position_side()
        exposure = held * (q["mid"] if side_now == 1 else 1 - q["mid"]) if held else 0.0
        budget = min(p.cap_usd, max(0.0, p.max_exposure_usd - (exposure if side_now == s else 0.0)))
        room = p.inv_cap - held if side_now == s else p.inv_cap + held
        budget = min(budget, max(0.0, room) * limit)
        full_budget = budget
        if not p.ladder:
            edge = fair - fee_per_contract(ask) - ask
            budget *= self._frac(edge)
        if p.size_px > 0:
            budget *= min(1.0, ask / p.size_px)
        if budget < limit:
            return
        fills = []
        if p.ladder:
            spent = 0.0
            L = floor_c(max(ask, 0.01))
            levels = []
            while L <= limit + 1e-9:
                levels.append(L)
                L = round(L + p.ladder_step, 2)
            if not levels or abs(levels[-1] - limit) > 1e-9:
                levels.append(limit)
            for L in levels:
                cum = budget * self._frac(fair - fee_per_contract(L) - L)
                b = cum - spent
                if b < L:
                    continue
                got = bx.ioc(now + lat, s, "buy", L, max_cost=b)
                spent += sum(f.qty * f.price for f in got)
                fills += got
        else:
            fills = bx.ioc(now + lat, s, "buy", limit, max_cost=budget)
        qty = sum(f.qty for f in fills)
        cost = sum(f.qty * f.price for f in fills)
        rec = {"t": now, "ev": "entry", "play": press.play_id, "_view": id(press), "side": s,
               "pts": press.points, "ask": ask, "fair": round(fair, 4), "limit": limit, "qty": qty,
               "vwap": (cost / qty) if qty else None}
        self.log.append(rec)
        rest_order = None
        if p.rest_s > 0 and allow_rest:
            left = (full_budget if p.ladder else budget) - cost
            rp = floor_c(min(limit - p.rest_off, ask + p.rest_cap_ask))
            n = int(left * p.rest_frac / max(rp, 0.01))
            ok_bid = p.rest_improve < 0 or bid_s is None or rp >= bid_s + p.rest_improve - 1e-9
            ok_over = rp >= ask + p.rest_min_over - 1e-9
            if n >= 1 and rp >= max(p.pmin, 0.01) and ok_bid and ok_over:
                rest_order = bx.place_resting(now + lat, s, "buy", rp, n)
        if qty <= 0 and rest_order is None:
            return
        if p.exit_ref == "entry":
            fair_exit = fair
        self.open = {"side": s, "qty": qty, "vwap": rec["vwap"], "fair": fair_exit, "rest": None, "t": now}
        if rest_order is not None:
            self.extra.append(rest_order)
            self.timers.append((now + p.rest_s, "rest_end", (self.open, rest_order)))
        if p.exit == "hold":
            return
        if qty > 0 and p.exit in ("maker_taker", "maker_hold"):
            tgt = ceil_c(rec["vwap"] + max(0.01, p.target_frac * (fair_exit - rec["vwap"])))
            self.open["rest"] = bx.place_resting(now + lat, s, "sell", min(tgt, 0.99), qty)
        self.timers.append((now + p.H, "exit", self.open))

    def on_timer(self, now, kind, payload, bx, lat):
        if kind == "rest_end":
            op, o = payload
            if o.remaining > 0:
                bx.cancel(now + lat, o)
            if op is self.open and o.filled > 0 and self.p.exit in ("maker_taker", "maker_hold"):
                tgt = ceil_c(max(o.price + 0.01, o.price + self.p.target_frac * (op["fair"] - o.price)))
                self.extra.append(bx.place_resting(now + lat, op["side"], "sell", min(tgt, 0.99), o.filled))
            return
        if kind == "exit" and payload is self.open:
            if self.p.exit == "maker_hold":
                self._cancel_exit(now, bx, lat)
            else:
                self._flatten(now, bx, lat, reason="timeout")
        elif kind == "retry" and self.open is None:
            self._flatten(now, bx, lat, reason="retry", tries=payload)
