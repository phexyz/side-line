"""Round 1, play-selection & risk lens, variant 2: confirm-then-add.

SelectStrategy (targeted UNDO + play filters) plus a second, market-confirmed tranche:
  confirm_dt s after an entry, look at the market (guarded quote at that time). If the scorer side has
  moved by at least confirm_frac * expected_move from the pre-press mid (the basket is real and the
  market agrees with the model) and the inventory/budget allows, send a second IOC with a higher limit
  min(fair - fee - min_edge2, ask_pre + chase2 * move) for up to add_frac * cap_usd.
  If instead the market moved AGAINST the scorer by more than fail_frac * move (wrong tap / waved-off
  basket), the trade is scratched early (fail_mode: none | scratch | market).
Only the press, guarded quotes (t <= now) and our own state are used.
"""
from __future__ import annotations

from dataclasses import dataclass

from model.fair_value import expected_price_after, parse_clock
from sim.strategy_ref import fee_per_contract, floor_c, ceil_c
from sim.variants.r1_select import Params as _P1, SelectStrategy


@dataclass
class Params(_P1):
    confirm_dt: float = 1.0
    confirm_frac: float = 0.5
    chase2: float = 0.8
    min_edge2: float = 0.02
    add_frac: float = 1.0
    fail_frac: float = 9.0          # 9 = never
    fail_mode: str = "none"


class ConfirmStrategy(SelectStrategy):
    def on_press(self, now, press, bx, lat):
        n0 = len(self.log)
        q0 = bx.quote(now) if press.action == "score" else None
        super().on_press(now, press, bx, lat)
        ent = next((r for r in self.log[n0:] if r.get("ev") == "entry"), None)
        if ent is None or q0 is None or q0["mid"] is None:
            return
        s = ent["side"]
        mid0 = q0["mid"] if s == 1 else 1 - q0["mid"]
        _, jump = expected_price_after(q0["mid"], s == 1, press.points, press.period, parse_clock(press.clock))
        info = {"side": s, "mid0": mid0, "move": abs(jump), "fair": ent["fair"], "ask": ent["ask"],
                "qty": ent["qty"], "open": self.open, "t": now}
        self.timers.append((now + self.p.confirm_dt, "confirm", info))

    def on_timer(self, now, kind, payload, bx, lat):
        if kind != "confirm":
            return super().on_timer(now, kind, payload, bx, lat)
        p, info = self.p, payload
        s = info["side"]
        q = bx.quote(now)
        if q["mid"] is None:
            return
        mid = q["mid"] if s == 1 else 1 - q["mid"]
        moved = (mid - info["mid0"]) / max(1e-6, info["move"])
        self.log.append({"t": now, "ev": "confirm", "moved": round(moved, 3)})
        if moved <= -p.fail_frac and info["qty"] > 0:
            side, held = bx.position_side()
            if side == s and held > 0 and p.fail_mode != "none":
                if info["open"] is not None and info["open"] is self.open:
                    self._cancel_exit(now, bx, lat)
                u = min(held, info["qty"])
                if p.fail_mode == "market":
                    bx.market_sell(now + lat, s, u)
                else:
                    o = bx.place_resting(now + lat, s, "sell", min(0.99, ceil_c(mid)), u)
                    self.timers.append((now + p.undo_rest_s, "scratch_end", o))
            return
        if moved < p.confirm_frac or p.add_frac <= 0:
            return
        fair = info["fair"]
        limit = floor_c(min(fair - fee_per_contract(fair) - p.min_edge2, info["ask"] + p.chase2 * info["move"],
                            p.pmax))
        _, ask_now = bx.side_quote(now, s)
        if ask_now is None or limit < ask_now - 0.005 or limit < max(p.pmin, 0.01):
            return
        side_now, held = bx.position_side()
        exposure = held * (q["mid"] if side_now == 1 else 1 - q["mid"]) if held else 0.0
        budget = min(p.add_frac * p.cap_usd,
                     max(0.0, p.max_exposure_usd - (exposure if side_now == s else 0.0)))
        room = p.inv_cap - held if side_now == s else p.inv_cap + held
        budget = min(budget, max(0.0, room) * limit)
        if budget < limit:
            return
        fills = bx.ioc(now + lat, s, "buy", limit, max_cost=budget)
        qty = sum(f.qty for f in fills)
        self.log.append({"t": now, "ev": "add", "side": s, "limit": limit, "qty": qty})
        if qty > 0 and p.exit in ("maker_taker", "maker_hold"):
            vw = sum(f.qty * f.price for f in fills) / qty
            tgt = ceil_c(vw + max(0.01, p.target_frac * (fair - vw)))
            bx.place_resting(now + lat, s, "sell", min(tgt, 0.99), qty)
