"""Round 3, ENTRY & PRICING lens, built on the round-2 champion (r2_select.SelectRest).

SelectRest keeps doing play selection, Q4 sizing and undo handling; this file swaps the entry core
(EntryStrategy.on_press) for one with independent pricing / sizing of the IOC and the resting bid.
All new knobs default to the champion's behaviour (Params() + champion overrides == SelectRest).

  pm_lag / pm_frac / pm_mode   pre-move gate: how far the scorer side's mid already moved over the
               pm_lag s before the press. If it moved > pm_frac * expected move the market is already
               repricing: 'skip' the play, drop only the 'rest' bid, or 'shrink' (scale the budget by
               max(0, 1 - premove / (pm_frac * move))).
  rest_chase   >= 0: rest bid priced at ask + rest_chase * move (instead of limit - rest_off), never
               above the IOC limit (so it can never cross an ask the IOC left behind).
  rest_gate_frac  >= 0: post the rest bid only if rest price >= ask + rest_gate_frac * move (in addition
               to rest_min_over), i.e. the gate scales with the jump.
  ioc_e0 / ioc_e1   edge-proportional IOC budget: ioc budget = budget * clip((edge - e0)/(e1 - e0), ioc_floor, 1),
               edge = fair - fee(ask) - ask; the part not given to the IOC goes to the resting bid.
  mv_cap       cap on the expected move used for the chase term (huge jumps are the least reliable).
  chase_px     price-dependent chase: chase *= clip(4 * a * (1 - a) / chase_px_ref, chase_px_min, 1),
               a = scorer-side ask (less chase on longshots / near-certain sides); 0 disables.
  liq_adapt    > 0: track this game's IOC fill ratio (filled $ / budget) as an EWMA, and size the IOC
               budget by clip(ratio / liq_adapt, liq_min, 1) (drop size where stale liquidity is thin).
  re_dt / re_n / re_lim / re_step / re_conf   RE-SWEEP: re_n more IOCs at re_dt, 2*re_dt, ... s after
               the press, at limit + re_lim (+ (k-1)*re_step), never above the original limit, with the
               budget the IOC, the rest bid and earlier re-sweeps left unspent, while this tap is still
               the open trade. Each re-sweep fill gets the same maker exit at fair. An UNDO unwinds them
               too (undo_mode 'last'). re_conf: only re-sweep if the scorer mid rose >= re_conf*move.
Only press fields, guarded quotes at t <= now and our own orders/fills are used.

Best (round 3): champion + re-sweep 4 x 0.5 s at limit - 0.02:
  python -m sim.evaluate --strategy sim.variants.r3_entry:EntryR3 --seeds 12 --params \
   '{"chase":0.4,"min_edge":0.01,"rest_s":6,"rest_off":0.01,"rest_frac":1,"rest_min_over":0.02,
     "end_s":24,"undo_mode":"last","q4_cap":6000,"q4_usd":3000,"q4_exp":8000,
     "re_dt":0.5,"re_n":4,"re_lim":-0.02}'
  ev_train 463.3 / ev_valid 334.0 -> ev_robust 334.0 (champion 280.0), realized robust 250.9 (330.7),
  p10 -537.3, placebo EV wrongteam -1243.8 / late10 -56.4 / early30 -29.7.
  48 seeds: 319.3 vs 257.3; fresh seeds 48-143: 325.2 vs 266.6 (late10 fresh -30.1 vs -34.6).
  Strict mode 48 seeds: 136.0 vs 129.7.
Why it works: the first IOC only sees asks lifted within its 3 s window. Stale asks at or below the
limit keep being lifted for a few more seconds while the market reprices; re-sending the IOC picks
them up. At limit - 0.02 it only takes the cheaper ones. It is timing-specific: on 10 s-late presses
it does not add EV (late10 stays at the champion's level, -56 vs -59 on seeds 3-26).
Caveat: the extra fills come from the simulator's IOC liquidity rule (a lot lifted within 3 s of
arrival counts as resting at arrival). In strict mode the gain is only about +6.
Not adopted: rest_off 0 (rest bid at the IOC limit) adds about +30 more EV, but its late10 margin is
fragile (rest_s 5 gives late10 +19).
"""
from __future__ import annotations

from dataclasses import dataclass

from model.fair_value import expected_price_after, parse_clock
from sim.strategy_ref import fee_per_contract, floor_c, ceil_c
from sim.variants.r1_entry import EntryStrategy
from sim.variants.r2_select import SelectRest, Params as _SP


@dataclass
class Params(_SP):
    pm_lag: float = 0.0
    pm_frac: float = 9.0
    pm_mode: str = "skip"          # skip | rest | shrink
    rest_chase: float = -1.0
    rest_gate_frac: float = -1.0
    ioc_e0: float = 0.0
    ioc_e1: float = 0.0
    ioc_floor: float = 0.0
    mv_cap: float = 9.0
    chase_px: float = 0.0
    chase_px_min: float = 0.0
    liq_adapt: float = 0.0
    liq_min: float = 0.25
    liq_alpha: float = 0.3
    re_dt: float = 0.0             # > 0: re-send the IOC at the same limit re_dt s later (re_n times) with the
    re_n: int = 1                  #      budget still unspent, while this trade is still the open one
    re_lim: float = 0.0            # re-sweep limit offset vs the original limit (<= 0: never above it)
    re_step: float = 0.0           # k-th re-sweep limit = limit + re_lim + (k-1) * re_step (re_step <= 0)
    re_conf: float = -9.0          # re-sweep only if the scorer-side mid rose >= re_conf * move since the press


class _Core(EntryStrategy):
    """Entry core with independent IOC / rest pricing and sizing."""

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
        bid_s, ask = bx.side_quote(now, s)
        if ask is None or move < p.min_move:
            return
        allow_rest = True
        size_k = 1.0
        if p.pm_lag > 0:
            q0 = bx.quote(now - p.pm_lag)
            if q0["mid"] is not None:
                pre = side_px(q["mid"]) - side_px(q0["mid"])
                thr = p.pm_frac * move
                if pre > thr:
                    if p.pm_mode == "skip":
                        return self.log.append({"t": now, "ev": "skip_premove", "play": press.play_id})
                    if p.pm_mode == "rest":
                        allow_rest = False
                if p.pm_mode == "shrink" and pre > 0:
                    size_k = max(0.0, 1.0 - pre / max(thr, 1e-9))
                    if size_k <= 0:
                        return self.log.append({"t": now, "ev": "skip_premove", "play": press.play_id})
        chase = p.chase
        if p.chase_px > 0:
            chase *= max(p.chase_px_min, min(1.0, 4 * ask * (1 - ask) / p.chase_px))
        lim_edge = fair - fee_per_contract(fair) - p.min_edge
        lim_chase = ask + chase * min(move, p.mv_cap)
        limit = floor_c(min(lim_edge, lim_chase, p.pmax))
        if limit < max(p.pmin, 0.01) or limit < ask - 0.005:
            return
        if self.open:
            self._cancel_exit(now, bx, lat)
        side_now, held = bx.position_side()
        exposure = held * (q["mid"] if side_now == 1 else 1 - q["mid"]) if held else 0.0
        budget = min(p.cap_usd, max(0.0, p.max_exposure_usd - (exposure if side_now == s else 0.0)))
        room = p.inv_cap - held if side_now == s else p.inv_cap + held
        budget = min(budget, max(0.0, room) * limit) * size_k
        if budget < limit:
            return
        ioc_budget = budget
        if p.ioc_e1 > 0:
            edge = fair - fee_per_contract(ask) - ask
            x = (edge - p.ioc_e0) / max(1e-9, p.ioc_e1 - p.ioc_e0)
            ioc_budget *= max(p.ioc_floor, min(1.0, x))
        if p.liq_adapt > 0:
            r = getattr(self, "_liq", None)
            if r is not None:
                ioc_budget *= max(p.liq_min, min(1.0, r / p.liq_adapt))
        fills = bx.ioc(now + lat, s, "buy", limit, max_cost=ioc_budget) if ioc_budget >= limit else []
        qty = sum(f.qty for f in fills)
        cost = sum(f.qty * f.price for f in fills)
        if p.liq_adapt > 0 and ioc_budget >= limit:
            ratio = cost / ioc_budget
            r = getattr(self, "_liq", None)
            self._liq = ratio if r is None else (1 - p.liq_alpha) * r + p.liq_alpha * ratio
        rec = {"t": now, "ev": "entry", "play": press.play_id, "_view": id(press), "side": s,
               "pts": press.points, "ask": ask, "fair": round(fair, 4), "limit": limit, "qty": qty,
               "vwap": (cost / qty) if qty else None}
        self.log.append(rec)
        rest_order = None
        if p.rest_s > 0 and allow_rest:
            left = budget - cost
            if p.rest_chase >= 0:
                rp = min(ask + p.rest_chase * min(move, p.mv_cap), limit)
            else:
                rp = limit - p.rest_off
            rp = floor_c(min(rp, ask + p.rest_cap_ask))
            n = int(left * p.rest_frac / max(rp, 0.01))
            ok_over = rp >= ask + p.rest_min_over - 1e-9
            if p.rest_gate_frac >= 0:
                ok_over = ok_over and rp >= ask + p.rest_gate_frac * move - 1e-9
            ok_bid = p.rest_improve < 0 or bid_s is None or rp >= bid_s + p.rest_improve - 1e-9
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
        if p.re_dt > 0:
            self.open["re"] = {"s": s, "limit": round(limit + min(0.0, p.re_lim), 2), "budget": budget,
                               "spent": cost, "rest": rest_order, "qty": 0.0, "m0": side_px(q["mid"]),
                               "move": move}
            for k in range(1, int(p.re_n) + 1):
                self.timers.append((now + k * p.re_dt, "resweep", (self.open, k)))
        if p.exit == "hold":
            return
        if qty > 0 and p.exit in ("maker_taker", "maker_hold"):
            tgt = ceil_c(rec["vwap"] + max(0.01, p.target_frac * (fair_exit - rec["vwap"])))
            self.open["rest"] = bx.place_resting(now + lat, s, "sell", min(tgt, 0.99), qty)
        self.timers.append((now + p.H, "exit", self.open))


    def on_timer(self, now, kind, payload, bx, lat):
        if kind == "resweep":
            op, k = payload
            if op is not self.open or "re" not in op:
                return
            r = op["re"]
            lim = round(r["limit"] + (k - 1) * min(0.0, self.p.re_step), 2)
            spent = r["spent"] + (r["rest"].filled * r["rest"].price if r["rest"] is not None else 0.0)
            left = r["budget"] - spent
            if left < lim or lim < max(self.p.pmin, 0.01):
                return
            if self.p.re_conf > -9:
                qn = bx.quote(now)
                if qn["mid"] is None:
                    return
                mn = qn["mid"] if r["s"] == 1 else 1 - qn["mid"]
                if mn - r["m0"] < self.p.re_conf * r["move"]:
                    return
            fills = bx.ioc(now + lat, r["s"], "buy", lim, max_cost=left)
            q = sum(f.qty for f in fills)
            if q <= 0:
                return
            c = sum(f.qty * f.price for f in fills)
            r["spent"] += c
            r["qty"] += q
            self.log.append({"t": now, "ev": "resweep", "qty": q, "vwap": c / q})
            if self.p.exit in ("maker_taker", "maker_hold"):
                vw = c / q
                tgt = ceil_c(vw + max(0.01, self.p.target_frac * (op["fair"] - vw)))
                self.extra.append(bx.place_resting(now + lat, r["s"], "sell", min(tgt, 0.99), q))
            return
        return super().on_timer(now, kind, payload, bx, lat)


class EntryR3(SelectRest, _Core):
    """SelectRest (selection / Q4 size / undo) on top of the r3 entry core."""

    def __init__(self, params: Params | None = None, log=None):
        super().__init__(params if params is not None else Params(), log)

    def _undo(self, now, press, bx, lat):
        # an UNDO also unwinds what the re-sweeps of the undone tap bought (undo_mode 'last')
        lt = self.last_tap
        if lt is not None and lt.get("op") is not None and lt["op"].get("re"):
            lt = dict(lt)
            lt["qty"] = lt["qty"] + lt["op"]["re"]["qty"]
            self.last_tap = lt
        return super()._undo(now, press, bx, lat)
