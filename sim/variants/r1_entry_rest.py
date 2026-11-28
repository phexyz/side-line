"""Round 1 entry variant: IOC entry + gated maker remainder ("rest the unfilled budget as a bid").

After the IOC sweep at `limit`, the unspent budget rests as a bid at limit - rest_off for rest_s seconds
(maker fee is 1/4 of taker). The bid is only posted when it sits clearly above the pre-press ask
(rest price >= ask + rest_min_over), i.e. only when the expected jump is large enough that our
information is what justifies paying up. Without that gate the resting bid also profits on 10 s-late
presses (placebo_late10 EV > 0), i.e. it would be harvesting generic post-score drift / queue
assumptions rather than our timing edge. Filled rest contracts get the same maker exit at fair.

Run:  python -m sim.evaluate --strategy sim.variants.r1_entry_rest:RestEntry \
          --params '{"chase":0.4,"min_edge":0.01}'
(chase/min_edge must be passed because the harness applies its CHAMPION overrides first.)
"""
from __future__ import annotations

from dataclasses import dataclass

from sim.variants.r1_entry import EntryStrategy, Params as _EP


@dataclass
class Params(_EP):
    rest_s: float = 6.0
    rest_off: float = 0.01
    rest_frac: float = 1.0
    rest_min_over: float = 0.02


class RestEntry(EntryStrategy):
    def __init__(self, params: Params | None = None, log=None):
        super().__init__(params or Params(), log)
