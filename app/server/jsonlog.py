"""Append-only JSONL event log (one file per server session) for post-game analysis.

Every line: {"ev": <type>, "wall": unix seconds, "mkt": market time (sim time in replay), ...}.
Event types: session, select, hb_stats, press, decision, order_send, order_ack, fill, exit_post,
exit_cancel, undo, flatten, kill, arm, disarm, trip, cue, state.
Never logs Kalshi keys or the app token.
"""
from __future__ import annotations

import json
import pathlib
import time


class JsonlLog:
    def __init__(self, log_dir: pathlib.Path, prefix: str = "session"):
        self.dir = pathlib.Path(log_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / f"{prefix}-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
        self._f = open(self.path, "a", buffering=1)          # line-buffered

    def write(self, ev: str, mkt: float | None = None, **fields):
        rec = {"ev": ev, "wall": round(time.time(), 4)}
        if mkt is not None:
            rec["mkt"] = round(mkt, 4)
        rec.update(fields)
        self._f.write(json.dumps(rec, separators=(",", ":"), default=str) + "\n")

    def close(self):
        try:
            self._f.close()
        except OSError:
            pass
