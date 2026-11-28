"""Round 3, PLAY SELECTION lens: r3_select's play-class overrides stacked on r3_exit.ExitSel (merged, repriced
exits), to check that the lenses add up. Only press fields, guarded quotes at t <= now and own orders are used.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sim.variants.r3_select import ClassOverMixin
from sim.variants.r3_exit import ExitSel, Params as _XP


@dataclass
class Params(_XP):
    cls_over: list = field(default_factory=list)
    px_scale: list = field(default_factory=list)
    px_floor: float = 0.0
    px_late_only: bool = False


class SelExit(ClassOverMixin, ExitSel):
    def __init__(self, params=None, log=None):
        super().__init__(params if params is not None else Params(), log)
