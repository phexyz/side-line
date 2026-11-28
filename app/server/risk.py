"""Risk gates. Every entry passes check_entry(); trips and the kill switch block new entries.

Gates (in order): killed, disarmed, heartbeat lost, stale market data, stale tap, duplicate seq,
double tap (same team within dedupe_s), order-rate limit, daily loss, open exposure.
Budget for a play = min(per-play max, phone-chosen cap, open-exposure room).
Exits (resting maker sells, UNDO, FLATTEN) are never blocked by the gates.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from .config import RiskLimits


@dataclass
class RiskState:
    armed: bool = False
    killed: bool = False
    kill_reason: str = ""
    consecutive_losses: int = 0
    last_btn_t: dict = field(default_factory=dict)
    seen_seq: dict = field(default_factory=dict)          # seq -> decision summary (idempotent replies)
    order_times: deque = field(default_factory=lambda: deque(maxlen=64))
    trips: list = field(default_factory=list)


class RiskManager:
    def __init__(self, limits: RiskLimits):
        self.lim = limits
        self.s = RiskState()
        self.phone_cap_usd: float | None = None

    # ---------------------------------------------------------------- controls
    def arm(self) -> tuple[bool, str]:
        if self.s.killed:
            return False, f"killed: {self.s.kill_reason} (reset first)"
        self.s.armed = True
        self.s.consecutive_losses = 0
        return True, "armed"

    def disarm(self, reason: str = "manual"):
        self.s.armed = False
        if reason != "manual":
            self.s.trips.append(reason)

    def kill(self, reason: str = "manual"):
        self.s.killed, self.s.kill_reason, self.s.armed = True, reason, False
        self.s.trips.append(f"kill:{reason}")

    def reset_kill(self):
        self.s.killed, self.s.kill_reason = False, ""

    def set_phone_cap(self, usd: float | None):
        self.phone_cap_usd = None if usd is None else max(0.0, min(float(usd), self.lim.max_usd_per_play))

    # ---------------------------------------------------------------- checks
    def duplicate(self, seq) -> dict | None:
        return self.s.seen_seq.get(seq)

    def remember(self, seq, summary: dict):
        if seq is None:
            return
        self.s.seen_seq[seq] = summary
        if len(self.s.seen_seq) > 2000:
            for k in list(self.s.seen_seq)[:1000]:
                del self.s.seen_seq[k]

    def check_entry(self, *, btn: str, now_wall: float, tap_age_s: float | None, hb_age_s: float | None,
                    book_age_s: float | None, pnl: float, exposure_usd: float,
                    adds_exposure: bool = True, size_mult: float = 1.0) -> tuple[bool, str, float]:
        """Returns (ok, reason, budget_usd). size_mult scales the per-play cap and the exposure limit
        (late-game sizing, StrategyParams.late_mult). The phone cap is the BASE size and is scaled too;
        the daily loss stop is never scaled."""
        L, s = self.lim, self.s
        if s.killed:
            return False, f"killed:{s.kill_reason}", 0.0
        if not s.armed:
            return False, "disarmed", 0.0
        if hb_age_s is not None and hb_age_s > L.hb_timeout_s:
            self.disarm("heartbeat_lost")
            return False, "heartbeat_lost", 0.0
        if book_age_s is None or book_age_s > L.book_stale_s:
            return False, "book_stale", 0.0
        if tap_age_s is not None and tap_age_s > L.stale_s:
            return False, "stale_tap", 0.0
        # Dedupe per TEAM, not per button: one team cannot score twice within dedupe_s, so HOME2 then
        # HOME3 (a mis-tap "correction") must not double the position. Wrong team -> use UNDO.
        team = btn[:4]
        last = s.last_btn_t.get(team)
        if last is not None and now_wall - last < L.dedupe_s:
            return False, "double_tap", 0.0
        s.last_btn_t[team] = now_wall
        recent = [t for t in s.order_times if now_wall - t < 1.0]
        if len(recent) >= L.max_orders_per_s:
            return False, "order_rate", 0.0
        if pnl <= -L.max_daily_loss_usd:
            self.kill("daily_loss")
            return False, "killed:daily_loss", 0.0
        budget = L.max_usd_per_play * size_mult
        if self.phone_cap_usd is not None:
            budget = min(budget, self.phone_cap_usd * size_mult)
        if adds_exposure:
            budget = min(budget, max(0.0, L.max_open_exposure_usd * size_mult - exposure_usd))
        if budget < 1.0:
            return False, "exposure_cap", 0.0
        return True, "ok", budget

    def note_order(self, now_wall: float):
        self.s.order_times.append(now_wall)

    def record_play_result(self, pnl: float) -> str | None:
        """Called loss_eval_s after each filled play. Returns a trip reason if one fired."""
        if pnl < 0:
            self.s.consecutive_losses += 1
        else:
            self.s.consecutive_losses = 0
        if self.s.consecutive_losses >= self.lim.max_consecutive_losses:
            self.disarm("consecutive_losses")
            self.s.consecutive_losses = 0
            return "consecutive_losses"
        return None

    def check_loss(self, pnl: float) -> str | None:
        if not self.s.killed and pnl <= -self.lim.max_daily_loss_usd:
            self.kill("daily_loss")
            return "daily_loss"
        return None

    def status(self) -> dict:
        return {"armed": self.s.armed, "killed": self.s.killed, "kill_reason": self.s.kill_reason,
                "consecutive_losses": self.s.consecutive_losses, "phone_cap_usd": self.phone_cap_usd,
                "max_usd_per_play": self.lim.max_usd_per_play, "trips": self.s.trips[-5:]}
