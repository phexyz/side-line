"""Round 2, entry & pricing lens: the champion (r1_entry_rest RestEntry: IOC at limit + gated maker
remainder bid) with the resting bid priced, sized and laid out independently of the IOC.

New knobs (defaults reproduce RestEntry exactly):
  rest_chase   >= 0: the rest bid is priced at ask + rest_chase * move instead of limit - rest_off
  rest_edge    >  -1: rest price also capped at fair - maker_fee(fair) - rest_edge (maker fee is 1/4 of
               the taker fee, so a maker bid can be priced closer to fair than the IOC limit)
  rest_ref     'now' | 'min': fair used for the rest cap: current mid, or the more conservative of the
               current mid and the mid rest_lag s before the press (no stacking on a moved market)
  rest_levels / rest_step   split the rest quantity over N bids: rp, rp - step, rp - 2*step, ...
  rest_w       weight of the top level (the remaining weight is spread evenly over the lower ones)
  rest2_s / rest2_step      after rest_s, the unfilled rest is re-posted rest2_step lower for rest2_s s
  ioc_on       False: skip the IOC and only rest (pure maker entry)
  rest_gate    'ask' (champion: rest price >= ask + rest_min_over) | 'move' (rest price >= ask +
               rest_min_frac * move)
  rest_pow     rest budget *= (unspent/budget)**rest_pow: rest less when the IOC already swept a lot
  rest_usd / rest_plus      fixed rest budget independent of the IOC fill (tested: bad)
  gate_lag / gate_frac / gate_rest_only   staleness gate (scorer side moved > frac*move over lag s)
Everything uses only the press, guarded quotes (t <= now) and our own orders/position.

Best (round 2): same posting gate as the champion (limit >= ask + 0.03) but the bid sits deeper, split
over two levels (limit-0.03, limit-0.04), and is shrunk after a big IOC fill:
  python -m sim.evaluate --strategy sim.variants.r2_entry:R2Entry --seeds 12 --params \
   '{"chase":0.4,"min_edge":0.01,"rest_s":6,"rest_off":0.03,"rest_frac":1,"rest_min_over":0.0,
     "rest_levels":2,"rest_step":0.01,"rest_pow":1}'
"""
from __future__ import annotations

from dataclasses import dataclass

from model.fair_value import expected_price_after, parse_clock
from sim.strategy_ref import fee_per_contract, floor_c, ceil_c
from sim.variants.r1_entry_rest import RestEntry, Params as _RP

MAKER = 0.0175


@dataclass
class Params(_RP):
    rest_chase: float = -1.0
    rest_edge: float = -1.0
    rest_ref: str = "now"
    rest_lag: float = 2.0
    rest_levels: int = 1
    rest_step: float = 0.01
    rest_w: float = 0.0            # 0 -> equal weights
    rest2_s: float = 0.0
    rest2_step: float = 0.01
    ioc_on: bool = True
    rest_gate: str = "ask"
    rest_min_frac: float = 0.0
    rest_usd: float = 0.0          # >0: rest budget = rest_usd (+ rest_plus * unspent IOC budget), not just the unspent part
    rest_plus: float = 0.0
    rest_pow: float = 0.0          # >0: rest budget *= (unspent / budget) ** rest_pow (rest less after a big IOC fill)
    rest_size_e: float = 0.0       # >0: rest qty scaled by clip((fair - fee - rp) / rest_size_e, 0, 1)


class R2Entry(RestEntry):
    def __init__(self, params: Params | None = None, log=None):
        super().__init__(params or Params(), log)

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
        fair, move = self._fair_side(q["mid"], s, press)
        fh0, _ = expected_price_after(q["mid"], s == 1, press.points, press.period, parse_clock(press.clock))
        fair_exit = fh0 if s == 1 else 1 - fh0
        fair_rest = fair
        if p.rest_ref == "min":
            q0 = bx.quote(now - p.rest_lag)
            if q0["mid"] is not None:
                fpre, _ = self._fair_side(q0["mid"], s, press)
                fair_rest = min(fair, fpre)
        bid_s, ask = bx.side_quote(now, s)
        if ask is None or move < p.min_move:
            return
        allow_rest = True
        if p.gate_lag > 0:      # staleness: scorer side already moved a lot over the last gate_lag s
            qg = bx.quote(now - p.gate_lag)
            if qg["mid"] is not None and side_px(q["mid"]) - side_px(qg["mid"]) > p.gate_frac * move:
                if not p.gate_rest_only:
                    return
                allow_rest = False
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
        if budget < limit:
            return
        fills = bx.ioc(now + lat, s, "buy", limit, max_cost=budget) if p.ioc_on else []
        qty = sum(f.qty for f in fills)
        cost = sum(f.qty * f.price for f in fills)
        rec = {"t": now, "ev": "entry", "play": press.play_id, "_view": id(press), "side": s,
               "pts": press.points, "ask": ask, "fair": round(fair, 4), "limit": limit, "qty": qty,
               "vwap": (cost / qty) if qty else None}
        self.log.append(rec)

        # ---------------------------------------------------------------- resting remainder
        rests = []
        if p.rest_s > 0 and allow_rest:
            left = budget - cost
            if p.rest_pow > 0 and budget > 0:
                left *= max(0.0, left / budget) ** p.rest_pow
            if p.rest_usd > 0:
                left = p.rest_usd + p.rest_plus * left
            if p.rest_chase >= 0:
                rp = ask + p.rest_chase * move
            else:
                rp = limit - p.rest_off
            if p.rest_edge > -1:
                rp = min(rp, fair_rest - MAKER * fair_rest * (1 - fair_rest) - p.rest_edge)
            rp = floor_c(min(rp, ask + p.rest_cap_ask, p.pmax))
            if p.rest_gate == "move":
                ok = rp >= ask + p.rest_min_frac * move - 1e-9
            else:
                ok = rp >= ask + p.rest_min_over - 1e-9
            # if the IOC ran, no ask <= limit exists, so a bid at rp <= limit is not crossing; a bid
            # above the limit could cross a later ask - cap at the limit when the IOC ran
            if p.ioc_on:
                rp = min(rp, limit)
            frac = 1.0
            if p.rest_size_e > 0:
                frac = max(0.0, min(1.0, (fair_rest - MAKER * fair_rest * (1 - fair_rest) - rp) / p.rest_size_e))
            n_tot = int(left * p.rest_frac * frac / max(rp, 0.01))
            if ok and n_tot >= 1 and rp >= max(p.pmin, 0.01):
                L = max(1, int(p.rest_levels))
                if L == 1:
                    w = [1.0]
                elif p.rest_w > 0:
                    w = [p.rest_w] + [(1 - p.rest_w) / (L - 1)] * (L - 1)
                else:
                    w = [1.0 / L] * L
                for k in range(L):
                    px = round(rp - k * p.rest_step, 2)
                    n = int(n_tot * w[k])
                    if n >= 1 and px >= max(p.pmin, 0.01):
                        rests.append(bx.place_resting(now + lat, s, "buy", px, n))
        if qty <= 0 and not rests:
            return
        self.open = {"side": s, "qty": qty, "vwap": rec["vwap"], "fair": fair_exit, "rest": None, "t": now}
        for o in rests:
            self.extra.append(o)
            self.timers.append((now + p.rest_s, "rest_end", (self.open, o)))
        if p.exit == "hold":
            return
        if qty > 0 and p.exit in ("maker_taker", "maker_hold"):
            tgt = ceil_c(rec["vwap"] + max(0.01, p.target_frac * (fair_exit - rec["vwap"])))
            self.open["rest"] = bx.place_resting(now + lat, s, "sell", min(tgt, 0.99), qty)
        self.timers.append((now + p.H, "exit", self.open))

    def on_timer(self, now, kind, payload, bx, lat):
        p = self.p
        if kind == "rest_end" and p.rest2_s > 0 and payload[0] is self.open:
            op, o = payload
            rem = o.remaining
            super().on_timer(now, kind, payload, bx, lat)     # cancels + exits the filled part
            if rem >= 1 and op is self.open:
                px = round(o.price - p.rest2_step, 2)
                if px >= max(p.pmin, 0.01):
                    o2 = bx.place_resting(now + lat, op["side"], "buy", px, int(rem))
                    self.extra.append(o2)
                    self.timers.append((now + p.rest2_s, "rest_end2", (op, o2)))
            return
        if kind == "rest_end2":
            return super().on_timer(now, "rest_end", payload, bx, lat)
        return super().on_timer(now, kind, payload, bx, lat)
