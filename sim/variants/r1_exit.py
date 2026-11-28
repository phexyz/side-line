"""Round 1, EXIT & INVENTORY lens.

ExitV1 changes how positions are closed / carried, keeping the champion's entry logic:

  * undo_mode="last": an UNDO only reverses the qty bought by the press being undone (whatever of it
    is still held and not already exited), instead of dumping the whole inventory with a taker sell.
    Old, correctly-entered positions keep their (zero-EV) carry and are not charged taker spread+fee.
  * exit_off: resting exit target = vwap + target_frac*(fair - vwap) + exit_off (cents vs fair).
  * rest_H: the maker exit is worked for rest_H seconds then cancelled (the rest is carried until an
    opposite tap nets it for free). Late maker fills are adversely selected (the market is trending
    through our price), so this can be shorter than the old H.
  * merge_same: when a new same-side score arrives, the still-open earlier exits are cancelled and
    ONE resting exit for the whole same-side position is re-posted at the new fair (old targets are
    stale-cheap after the market moves our way again).
  * skew_usd: inventory skew. Entry budget is scaled by max(skew_floor, 1 - held_same_usd/skew_usd)
    when already long the side being bought (0 = off).
  * cheap_hold: positions in a side priced below this are never offered on a maker exit at
    fair (favourite-longshot: just carry them) -- 0 = off.
"""
from __future__ import annotations

from dataclasses import dataclass

from model.fair_value import expected_price_after, parse_clock
from sim.strategy_ref import RefStrategy, Params as _P, fee_per_contract, floor_c, ceil_c


@dataclass
class Params(_P):
    undo_mode: str = "last"       # last | all
    exit_off: float = -0.01
    rest_H: float = 30.0
    merge_same: bool = True
    skew_usd: float = 0.0
    skew_floor: float = 0.0
    cheap_hold: float = 0.0


class ExitV1(RefStrategy):
    def __init__(self, params=None, log=None):
        super().__init__(params or Params(), log)
        self.trades = []              # open trade dicts with live resting exits
        self.last_trade = None        # trade created by the most recent entry (for undo)

    # ------------------------------------------------------------ events
    def on_press(self, now, press, bx, lat):
        p = self.p
        if press.action == "undo":
            if p.undo_mode == "all":
                return self._flatten_all(now, bx, lat, "undo")
            return self._undo_last(now, bx, lat)
        if now - press.t_press > p.stale_s:
            return self.log.append({"t": now, "ev": "skip_stale", "play": press.play_id})
        key = (press.team, press.points)
        if now - self.last_press.get(key, -1e9) < p.dedupe_s:
            return self.log.append({"t": now, "ev": "dedupe", "play": press.play_id})
        self.last_press[key] = now
        if press.points == 1 and not p.trade_ft:
            return
        s = 1 if press.team == "home" else -1
        q = bx.quote(now)
        if q["mid"] is None:
            return self.log.append({"t": now, "ev": "no_quote", "play": press.play_id})
        fair_home, jump = expected_price_after(q["mid"], s == 1, press.points, press.period,
                                               parse_clock(press.clock))
        fair = fair_home if s == 1 else 1 - fair_home
        move = abs(jump)
        _, ask = bx.side_quote(now, s)
        if ask is None or move < p.min_move:
            return self.log.append({"t": now, "ev": "skip_small", "play": press.play_id, "move": move})
        lim_edge = fair - fee_per_contract(fair) - p.min_edge
        lim_chase = ask + p.chase * move
        limit = floor_c(min(lim_edge, lim_chase, p.pmax))
        if limit < max(p.pmin, 0.01) or limit < ask - 0.005:
            self.last_trade = None
            return self.log.append({"t": now, "ev": "skip_no_edge", "play": press.play_id,
                                    "ask": ask, "fair": fair, "limit": limit})
        # a new score supersedes earlier exits: opposite-side trades are netted by this entry,
        # same-side trades are (optionally) merged into one exit at the new fair below.
        for tr in self.trades:
            self._cancel_rest(now, bx, lat, tr)
        self.trades = []
        side_now, held = bx.position_side()
        exposure = held * (q["mid"] if side_now == 1 else 1 - q["mid"]) if held else 0.0
        same_usd = exposure if side_now == s else 0.0
        budget = min(p.cap_usd, max(0.0, p.max_exposure_usd - same_usd))
        if p.skew_usd > 0 and same_usd > 0:
            budget *= max(p.skew_floor, 1.0 - same_usd / p.skew_usd)
        room = p.inv_cap - held if side_now == s else p.inv_cap + held
        budget = min(budget, max(0.0, room) * limit)
        if budget < limit:
            self.last_trade = None
            return self.log.append({"t": now, "ev": "skip_exposure", "play": press.play_id})
        fills = bx.ioc(now + lat, s, "buy", limit, max_cost=budget)
        qty = sum(f.qty for f in fills)
        rec = {"t": now, "ev": "entry", "play": press.play_id, "_view": id(press), "side": s,
               "pts": press.points, "ask": ask, "fair": round(fair, 4), "limit": limit, "qty": qty,
               "vwap": (sum(f.qty * f.price for f in fills) / qty) if qty else None}
        self.log.append(rec)
        if qty <= 0:
            self.last_trade = None
            return
        tr = {"side": s, "qty": qty, "vwap": rec["vwap"], "fair": fair, "rest": None, "t": now}
        self.last_trade = tr
        self.open = tr
        if p.exit == "hold":
            return
        side_after, held_after = bx.position_side()
        exit_qty = qty
        if p.merge_same and side_after == s:
            exit_qty = held_after          # whole same-side position, at the new fair
        elif side_after != s:
            exit_qty = 0                   # entry only netted an opposite position
        else:
            exit_qty = min(qty, held_after)
        if exit_qty > 0 and not (p.cheap_hold > 0 and fair < p.cheap_hold):
            tgt = ceil_c(rec["vwap"] + max(0.01, p.target_frac * (fair - rec["vwap"])) + p.exit_off)
            tgt = max(tgt, ceil_c(rec["vwap"] + 0.01))
            tr["rest"] = bx.place_resting(now + lat, s, "sell", min(tgt, 0.99), exit_qty)
        self.trades.append(tr)
        self.timers.append((now + p.rest_H, "exit", tr))

    def on_timer(self, now, kind, payload, bx, lat):
        if kind == "exit" and payload in self.trades:
            if self.p.exit == "maker_taker":
                self._cancel_rest(now, bx, lat, payload)
                self.trades.remove(payload)
                side, held = bx.position_side()
                left = payload["qty"] - self._filled(payload)
                if side == payload["side"] and left > 0:
                    bx.market_sell(now + lat, side, min(held, left))
            else:
                self._cancel_rest(now, bx, lat, payload)
                self.trades.remove(payload)

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _filled(tr):
        r = tr.get("rest")
        return r.filled if r is not None else 0.0

    def _cancel_rest(self, now, bx, lat, tr):
        if tr.get("rest") is not None and tr["rest"].remaining > 0:
            bx.cancel(now + lat, tr["rest"])

    def _undo_last(self, now, bx, lat):
        tr = self.last_trade
        self.last_trade = None
        if tr is None:
            return self.log.append({"t": now, "ev": "undo_nothing"})
        self._cancel_rest(now, bx, lat, tr)
        if tr in self.trades:
            self.trades.remove(tr)
        side, held = bx.position_side()
        left = min(tr["qty"] - min(self._filled(tr), tr["qty"]), held if side == tr["side"] else 0.0)
        if left <= 0:
            return
        fills = bx.market_sell(now + lat, side, left)
        self.log.append({"t": now, "ev": "flatten", "reason": "undo", "side": side, "held": held,
                         "sold": sum(f.qty for f in fills), "px": fills[0].price if fills else None})

    def _flatten_all(self, now, bx, lat, reason):
        for tr in self.trades:
            self._cancel_rest(now, bx, lat, tr)
        self.trades = []
        self.last_trade = None
        side, held = bx.position_side()
        if held <= 0:
            return
        fills = bx.market_sell(now + lat, side, held)
        self.log.append({"t": now, "ev": "flatten", "reason": reason, "side": side, "held": held,
                         "sold": sum(f.qty for f in fills), "px": fills[0].price if fills else None})
