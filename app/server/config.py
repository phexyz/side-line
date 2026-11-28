"""Runtime settings (env vars) and strategy / risk parameters (JSON file).

Modes
    replay  (default) replays a recorded game's Kalshi fill tape as a simulated live market. No network.
    paper   live public Kalshi market data, simulated fills, NO orders sent.
    live    real orders. Refused unless LIVE_TRADING=1 AND KALSHI_ENV is set explicitly AND both
            KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH are present.
"""
from __future__ import annotations

import json
import os
import pathlib
import secrets
from dataclasses import dataclass, field, fields, asdict

APP_DIR = pathlib.Path(__file__).resolve().parent.parent
REPO_DIR = APP_DIR.parent
DEFAULT_PARAMS = pathlib.Path(__file__).with_name("strategy_params.json")

HOSTS = {
    "prod": {"rest": "https://api.elections.kalshi.com/trade-api/v2",
             "ws": "wss://api.elections.kalshi.com/trade-api/ws/v2"},
    # Kalshi's spec-primary hosts (AWS LB in us-east-2, bypasses the CDN); use from the relay box.
    "prod-direct": {"rest": "https://external-api.kalshi.com/trade-api/v2",
                    "ws": "wss://external-api-ws.kalshi.com/trade-api/ws/v2"},
    "demo": {"rest": "https://demo-api.kalshi.co/trade-api/v2",
             "ws": "wss://demo-api.kalshi.co/trade-api/ws/v2"},
}
MODES = ("replay", "paper", "live")


@dataclass
class StrategyParams:
    chase: float = 0.4            # limit <= side ask_pre + chase * expected move ...
    min_edge: float = 0.01        # ... and <= fair_after - taker fee - min_edge
    min_move: float = 0.04        # skip plays whose expected move is smaller ($)
    trade_ft: bool = False        # free throws: jump size is unpredictable -> off by default
    mid_min: float = 0.05         # skip if the pre-event home mid is outside [mid_min, mid_max]
    mid_max: float = 0.95
    pmin: float = 0.04            # never buy a side below / above these prices
    pmax: float = 0.96
    cap_usd: float = 1000.0       # $ per tap (the phone may lower it, never raise above risk max)
    inv_cap: float = 2000.0       # max net open position, home-equivalent contracts
    exit: str = "maker_hold"      # maker_hold | maker_taker | hold | taker
    target_frac: float = 1.0      # (exit_merge off) resting exit at vwap + target_frac * (fair - vwap), >= 1c
    H: float = 60.0               # seconds the resting exit is worked (then hold, or taker-exit for maker_taker)
    # --- merged exit (simulator round-3 ExitSel: same expected value, ~17x better 10th-percentile game)
    exit_merge: bool = True       # ONE resting exit for the whole same-side position, at max(fair+exit_off, ask+ask_off)
    exit_off: float = 0.0
    ask_off: float = 0.0          # never offer below the side's current ask + ask_off (<= -1 disables)
    reprice_s: float = 1.0        # re-check / re-price the exit this often until H (0 = off)
    exit_on_skip: bool = True     # same-side tap that does not trade still re-offers the held position at the new fair
    flatten_slip: float = 0.05    # UNDO / FLATTEN: IOC reduce-only limit this far through the touch
    reaction_s: float = 0.25      # pre-event quote = quote at (press time - reaction_s)
    fallback_period: int = 1      # game clock unknown -> assume the earliest (smallest jumps)
    fallback_clock_s: float = 720.0
    # --- simulator champion additions (sim/variants/r1_entry_rest.py, r2_select.py; see sim/README.md)
    rest_s: float = 6.0           # after the IOC, rest the unspent budget as a post-only bid for rest_s (0 = off)
    rest_off: float = 0.01        # ... at limit - rest_off ...
    rest_min_over: float = 0.02   # ... only if limit >= ask_pre + rest_min_over (a big expected jump)
    rest_frac: float = 1.0        # fraction of the unspent budget to rest
    end_s: float = 24.0           # dead-game filter: Q4/OT with <= end_s left, skip a basket that leaves the
                                  # scorer still behind (the fair-value model ignores the score; 0 = off)
    late_mult: float = 1.0        # size multiplier (per-tap $, inventory cap, exposure) in period >= late_period
    late_period: int = 4
    # --- round-3 SelectR3: for FRESH late taps (market moved <= fresh_max_premove x expected jump over the last
    # fresh_lag_s seconds) relax the resting-bid gate to late_rest_min_over (verified: +$69/game EV, placebos < 0)
    late_rest_min_over: float = 0.01
    fresh_lag_s: float = 5.0
    fresh_max_premove: float = 0.3


@dataclass
class RiskLimits:
    max_usd_per_play: float = 1000.0
    max_open_exposure_usd: float = 3000.0
    max_daily_loss_usd: float = 1500.0
    max_consecutive_losses: int = 3
    loss_eval_s: float = 30.0
    dedupe_s: float = 1.0         # same TEAM again within this window = double tap, ignored
    stale_s: float = 1.5          # taps older than this (phone press -> server) are rejected
    hb_timeout_s: float = 2.0     # no heartbeat for this long -> disarm
    book_stale_s: float = 2.0     # market data older than this -> no entries (paper/live)
    max_orders_per_s: float = 5.0


def _build(cls, d: dict):
    names = {f.name for f in fields(cls)}
    unknown = set(d) - names
    if unknown:
        raise ValueError(f"unknown {cls.__name__} keys: {sorted(unknown)}")
    return cls(**d)


def load_params(path: str | os.PathLike | None = None) -> tuple[StrategyParams, RiskLimits]:
    p = pathlib.Path(path or os.environ.get("STRATEGY_PARAMS") or DEFAULT_PARAMS)
    raw = json.loads(p.read_text()) if p.exists() else {}
    sp = _build(StrategyParams, raw.get("strategy", {}))
    rl = _build(RiskLimits, raw.get("risk", {}))
    if sp.exit not in ("maker_hold", "maker_taker", "hold", "taker"):
        raise ValueError(f"bad exit policy {sp.exit}")
    return sp, rl


def _truthy(v: str | None) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    mode: str = "replay"
    app_token: str = ""
    token_generated: bool = False
    kalshi_env: str = "prod"
    kalshi_env_explicit: bool = False
    rest_base: str = HOSTS["prod"]["rest"]
    ws_url: str = HOSTS["prod"]["ws"]
    key_id: str | None = None
    key_path: str | None = None
    live_trading: bool = False
    log_dir: pathlib.Path = field(default_factory=lambda: APP_DIR / "logs")
    data_dir: pathlib.Path = field(default_factory=lambda: REPO_DIR / "data")
    replay_game: str = "lal-sas-2026-11-27"
    replay_speed: float = 1.0
    replay_start: str = "Q4"
    replay_share: float = 0.5     # share of each proven resting lot we can take (competition)
    replay_strict: bool = True    # conservative tape matching (sim strict mode)
    stamp_lag: float = 2.75       # real basket -> ESPN wallclock stamp
    paper_share: float = 0.5
    poll_hz: float = 4.0
    host: str = "0.0.0.0"
    port: int = 8000
    params_path: str | None = None

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Settings":
        e = os.environ if env is None else env
        s = cls()
        s.mode = (e.get("MODE") or "replay").lower()
        if s.mode not in MODES:
            raise ValueError(f"MODE must be one of {MODES}")
        s.app_token = e.get("APP_TOKEN") or ""
        if not s.app_token:
            s.app_token, s.token_generated = secrets.token_urlsafe(18), True
        s.kalshi_env_explicit = bool(e.get("KALSHI_ENV"))
        s.kalshi_env = (e.get("KALSHI_ENV") or "prod").lower()
        if s.kalshi_env not in HOSTS:
            raise ValueError(f"KALSHI_ENV must be one of {list(HOSTS)}")
        s.rest_base = e.get("KALSHI_REST_BASE") or HOSTS[s.kalshi_env]["rest"]
        s.ws_url = e.get("KALSHI_WS_URL") or HOSTS[s.kalshi_env]["ws"]
        s.key_id = e.get("KALSHI_KEY_ID") or e.get("KALSHI_API_KEY_ID")
        s.key_path = e.get("KALSHI_PRIVATE_KEY_PATH")
        s.live_trading = _truthy(e.get("LIVE_TRADING"))
        if e.get("LOG_DIR"):
            s.log_dir = pathlib.Path(e["LOG_DIR"])
        if e.get("DATA_DIR"):
            s.data_dir = pathlib.Path(e["DATA_DIR"])
        s.replay_game = e.get("REPLAY_GAME") or s.replay_game
        s.replay_speed = float(e.get("REPLAY_SPEED") or s.replay_speed)
        s.replay_start = e.get("REPLAY_START") or s.replay_start
        s.replay_share = float(e.get("REPLAY_SHARE") or s.replay_share)
        if e.get("REPLAY_STRICT") is not None:
            s.replay_strict = _truthy(e.get("REPLAY_STRICT"))
        s.stamp_lag = float(e.get("STAMP_LAG") or s.stamp_lag)
        s.paper_share = float(e.get("PAPER_SHARE") or s.paper_share)
        s.poll_hz = float(e.get("POLL_HZ") or s.poll_hz)
        s.host = e.get("HOST") or s.host
        s.port = int(e.get("PORT") or s.port)
        s.params_path = e.get("STRATEGY_PARAMS")
        return s

    def live_check(self) -> tuple[bool, str]:
        """Live trading is allowed only if every gate is explicitly open."""
        if self.mode != "live":
            return False, f"mode is {self.mode}"
        if not self.live_trading:
            return False, "LIVE_TRADING=1 not set"
        if not self.kalshi_env_explicit:
            return False, "KALSHI_ENV must be set explicitly (prod | prod-direct | demo)"
        if not (self.key_id and self.key_path):
            return False, "KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH are required"
        if not pathlib.Path(os.path.expanduser(self.key_path)).is_file():
            return False, "KALSHI_PRIVATE_KEY_PATH does not point to a file"
        demo_host = "demo" in self.rest_base
        if demo_host != (self.kalshi_env == "demo"):
            return False, "KALSHI_ENV and the REST host disagree (demo keys only work on demo hosts)"
        return True, "ok"

    def public(self) -> dict:
        d = asdict(self)
        for k in ("app_token", "key_id", "key_path"):
            d.pop(k, None)
        d["has_keys"] = bool(self.key_id and self.key_path)
        d["log_dir"], d["data_dir"] = str(self.log_dir), str(self.data_dir)
        return d
