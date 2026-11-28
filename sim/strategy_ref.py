"""Reference strategy for the simulator: the same decision logic the app's engine implements.

It talks to a broker object with the Exchange API (quote / ioc / place_resting / cancel / position_side)
so the identical class can sit on a live Kalshi adapter. All prices are for the side being bought.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, asdict

from model.fair_value import expected_price_after, parse_clock

TAKER = 0.07


def fee_per_contract(p):
    return TAKER * p * (1 - p)


def floor_c(x):
    return math.floor(round(x * 100, 6)) / 100


def ceil_c(x):
    return math.ceil(round(x * 100, 6)) / 100


@dataclass
class Params:
    chase: float = 0.6            # limit = ask_pre + chase * expected_move ...
    min_edge: float = 0.01        # ... but never above fair_after - fee - min_edge
    cap_usd: float = 1000.0       # max $ per entry
    max_exposure_usd: float = 3000.0
    pmin: float = 0.04            # don't buy a side priced below / above these
    pmax: float = 0.96
    min_move: float = 0.0         # skip plays whose expected move is below this ($)
    trade_ft: bool = True
    exit: str = "maker_taker"     # maker_taker | taker | hold | maker_hold
    inv_cap: float = 1e9          # max net open position, contracts (same-direction entries shrink)
    target_frac: float = 0.8      # resting exit at entry + target_frac*(fair - entry)
    H: float = 12.0               # seconds until the leftover is taker-exited
    exit_slip: float = 0.03       # taker exit limit = bid - exit_slip
    dedupe_s: float = 1.0
    stale_s: float = 6.0          # ignore presses older than this (server time - phone time)

    def as_dict(self):
        return asdict(self)


class RefStrategy:
    def __init__(self, params: Params | None = None, log=None):
        self.p = params or Params()
        self.timers = []                  # (t, kind, payload)
        self.last_press = {}              # (team, pts) -> t
        self.open = None                  # dict for the current trade
        self.log = log if log is not None else []

    # ------------------------------------------------------------ events
    def on_press(self, now, press, bx, lat):
        p = self.p
        if press.action == "undo":
            return self._flatten(now, bx, lat, reason="undo")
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
            return self.log.append({"t": now, "ev": "skip_no_edge", "play": press.play_id,
                                    "ask": ask, "fair": fair, "limit": limit})
        # new score supersedes any open trade: stop managing it (netting handles opposite side)
        if self.open:
            self._cancel_exit(now, bx, lat)
        side_now, held = bx.position_side()
        exposure = held * (q["mid"] if side_now == 1 else 1 - q["mid"]) if held else 0.0
        budget = min(p.cap_usd, max(0.0, p.max_exposure_usd - (exposure if side_now == s else 0.0)))
        room = p.inv_cap - held if side_now == s else p.inv_cap + held   # opposite side nets first
        budget = min(budget, max(0.0, room) * limit)
        if budget < limit:
            return self.log.append({"t": now, "ev": "skip_exposure", "play": press.play_id})
        fills = bx.ioc(now + lat, s, "buy", limit, max_cost=budget)
        qty = sum(f.qty for f in fills)
        rec = {"t": now, "ev": "entry", "play": press.play_id, "_view": id(press), "side": s,
               "pts": press.points, "ask": ask, "fair": round(fair, 4), "limit": limit, "qty": qty,
               "vwap": (sum(f.qty * f.price for f in fills) / qty) if qty else None}
        self.log.append(rec)
        if qty <= 0:
            return
        self.open = {"side": s, "qty": qty, "vwap": rec["vwap"], "fair": fair, "rest": None, "t": now}
        if p.exit == "hold":
            return
        if p.exit in ("maker_taker", "maker_hold"):
            tgt = ceil_c(rec["vwap"] + max(0.01, p.target_frac * (fair - rec["vwap"])))
            self.open["rest"] = bx.place_resting(now + lat, s, "sell", min(tgt, 0.99), qty)
        self.timers.append((now + p.H, "exit", self.open))

    def on_timer(self, now, kind, payload, bx, lat):
        if kind == "exit" and payload is self.open:
            if self.p.exit == "maker_hold":          # stop working the exit; keep the rest
                self._cancel_exit(now, bx, lat)      # (the next opposite tap nets it for free)
            else:
                self._flatten(now, bx, lat, reason="timeout")
        elif kind == "retry" and self.open is None:
            self._flatten(now, bx, lat, reason="retry", tries=payload)

    # ------------------------------------------------------------ helpers
    def _cancel_exit(self, now, bx, lat):
        if self.open and self.open.get("rest") is not None:
            bx.cancel(now + lat, self.open["rest"])
        self.open = None

    def _flatten(self, now, bx, lat, reason, tries=0):
        """Exit everything now: aggressive taker sell (always completes, priced off the latest trade)."""
        self._cancel_exit(now, bx, lat)
        side, held = bx.position_side()
        if held <= 0:
            return
        fills = bx.market_sell(now + lat, side, held)
        self.log.append({"t": now, "ev": "flatten", "reason": reason, "side": side, "held": held,
                         "sold": sum(f.qty for f in fills),
                         "px": fills[0].price if fills else None})
