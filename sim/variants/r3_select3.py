"""Round 3, PLAY SELECTION lens: r3_select's play-class overrides stacked on r3_entry.EntryR3 (re-sweep IOCs),
to check that the lenses add up. Only press fields, guarded quotes at t <= now and own orders are used.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sim.variants.r3_select import ClassOverMixin
from sim.variants.r3_entry import EntryR3, Params as _EP


@dataclass
class Params(_EP):
    cls_over: list = field(default_factory=list)
    px_scale: list = field(default_factory=list)
    px_floor: float = 0.0
    px_late_only: bool = False


class SelEntry(ClassOverMixin, EntryR3):
    def __init__(self, params=None, log=None):
        super().__init__(params if params is not None else Params(), log)
