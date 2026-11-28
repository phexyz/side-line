"""Round 1 entry variant: fair-value jump computed off a pre-press reference price.

The model's expected jump is applied to the home mid `ref_lag` seconds BEFORE the press arrived
(server clock), so a market that has already started repricing does not get the jump stacked on top
(lower fair -> lower limit -> skips already-moved markets). Exit target still uses the current-mid fair.
"""
from __future__ import annotations

from dataclasses import dataclass

from sim.variants.r1_entry import EntryStrategy, Params as _EP


@dataclass
class Params(_EP):
    ref_lag: float = 2.5
    ref_mode: str = "pre"


class PreRefEntry(EntryStrategy):
    def __init__(self, params: Params | None = None, log=None):
        super().__init__(params or Params(), log)
