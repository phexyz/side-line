"""The deployed configuration as a simulator variant (kept in lock-step with app/server/strategy_params.json).

FinalStrategy = SelectR3's per-class override (relax the resting-bid gate to 1c for FRESH Q4/OT taps)
              + ExitSel's merged / repriced / re-offered maker exit
              + SelectRest's dead-game filter and undo-last
              + RestEntry's IOC + gated resting entry bid.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sim.variants.r3_exit import ExitSel, Params as _XP
from sim.variants.r3_select import ClassOverMixin


@dataclass
class Params(_XP):
    cls_over: list = field(default_factory=list)
    px_scale: list = field(default_factory=list)
    px_floor: float = 0.0
    px_late_only: bool = False


class FinalStrategy(ClassOverMixin, ExitSel):
    pass


BASE = {"chase": 0.4, "min_edge": 0.01, "rest_s": 6, "rest_off": 0.01, "rest_frac": 1, "rest_min_over": 0.02,
        "end_s": 24, "undo_mode": "last", "merge": True, "exit_on_skip": True, "reprice_s": 1, "H": 60,
        "ask_off": 0, "cls_over": [[{"pmin_period": 4, "pm_lag": 5, "max_premove": 0.3}, {"rest_min_over": 0.01}]]}
PILOT = dict(BASE)                                                    # app default (no late up-size)
CHAMPION = {**BASE, "q4_cap": 6000, "q4_usd": 3000, "q4_exp": 8000}   # strategy_params.champion.json
