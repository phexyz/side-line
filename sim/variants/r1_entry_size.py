"""Round 1 entry variant: edge-proportional sizing.

budget = cap * clip((edge - size_e0) / (size_e1 - size_e0), size_floor, 1) with
edge = fair - fee(ask) - ask at decision time (ladder=True instead caps the cumulative spend per price
level, sending IOC tranches with a shrinking budget as the price climbs towards fair).
"""
from __future__ import annotations

from dataclasses import dataclass

from sim.variants.r1_entry import EntryStrategy, Params as _EP


@dataclass
class Params(_EP):
    size_e0: float = 0.02
    size_e1: float = 0.06


class EdgeSizeEntry(EntryStrategy):
    def __init__(self, params: Params | None = None, log=None):
        super().__init__(params or Params(), log)
