"""Simulated in-arena trader ("you") pressing buttons on a phone.

Turns the ESPN play-by-play of a real game into a stream of button presses with realistic timing and
human mistakes, so the trading engine can be exercised end-to-end against the Kalshi tape.

Timeline per scoring play (all unix seconds):
    t_stamp   ESPN wallclock of the play (official stat entry; lags the real event)
    t_event   = t_stamp - stamp_lag                      the ball goes through the net
    t_press   = t_event + reaction                       thumb hits the button on the phone
    t_server  = t_press + uplink                         message reaches the relay server
(The relay -> Kalshi hop and matching are the exchange simulator's job.)

Human error model (all probabilities per opportunity, defaults are deliberately pessimistic-ish):
    miss          didn't press at all (distracted, view blocked, tied up with a previous press)
    wrong_points  pressed 2 for a 3 or 3 for a 2 (FTs are never confused with field goals)
    wrong_team    pressed the wrong team
    double_tap    a second identical press 80-250 ms after the first (the engine must dedupe)
    false_make    pressed on a MISSED field-goal attempt (rimmed out / blocked view); you realise it
                  isn't a basket after `realise` seconds and press UNDO
    late_undo     after a false or wrong press, UNDO comes `realise` s later (lognormal around 2.5 s)
Free throws: pressing FT buttons is optional (profile.press_ft); many traders skip them.

Everything is driven by a seeded numpy Generator so a (game, profile, seed) triple is reproducible.
"""
from __future__ import annotations

import json
import math
import pathlib
from dataclasses import dataclass, asdict, field
from datetime import datetime

import numpy as np

ROOT = pathlib.Path(__file__).resolve().parent.parent

# uplink one-way latency profiles, seconds: (median, lognormal sigma, spike_prob, spike_extra_median)
NETWORKS = {
    "arena_wifi": (0.025, 0.5, 0.02, 0.30),
    "5g": (0.045, 0.5, 0.03, 0.40),
    "lte_busy": (0.180, 0.6, 0.08, 0.80),
    "lte_congested": (0.450, 0.7, 0.15, 1.50),
}


@dataclass
class HumanProfile:
    name: str = "optimized"
    stamp_lag: float = 2.75          # real event -> ESPN stamp (market starts moving ~3 s pre-stamp)
    stamp_lag_sd: float = 0.6        # stamps jitter +-1-3 s vs the game clock
    reaction_median: float = 0.22    # thumb, pre-armed buttons
    reaction_sigma: float = 0.35
    network: str = "arena_wifi"
    miss: float = 0.05
    wrong_points: float = 0.02
    wrong_team: float = 0.005
    double_tap: float = 0.05
    false_make: float = 0.01         # per missed field-goal attempt
    realise_median: float = 2.5
    press_ft: bool = True
    extra: dict = field(default_factory=dict)


PROFILES = {
    "optimized": HumanProfile(),
    "baseline": HumanProfile(name="baseline", reaction_median=0.32, network="lte_busy"),
    "congested": HumanProfile(name="congested", reaction_median=0.32, network="lte_congested",
                              miss=0.10, wrong_points=0.03),
    "perfect": HumanProfile(name="perfect", stamp_lag_sd=0.0, reaction_median=0.15, reaction_sigma=0.0,
                            network="arena_wifi", miss=0, wrong_points=0, wrong_team=0, double_tap=0,
                            false_make=0),
}


@dataclass
class Press:
    t_event: float           # true event time (unknown to the engine; for analysis only)
    t_press: float           # phone time of the tap
    t_server: float          # arrival at the relay server
    action: str              # "score" | "undo"
    team: str                # "home" | "away" ("" for undo)
    points: int              # 1, 2, 3 (0 for undo)
    truth_team: str          # what really happened ("none" for a false make)
    truth_points: int
    play_id: str
    period: int
    clock: str
    kind: str                # normal | wrong_points | wrong_team | double | false_make | undo
    home_score_before: int
    away_score_before: int

    def to_dict(self):
        return asdict(self)


def _ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def load_espn(game: str) -> dict:
    return json.loads((ROOT / "data" / game / "espn.json").read_text())


def _lognorm(rng, median, sigma):
    return float(median * math.exp(sigma * rng.standard_normal())) if sigma > 0 else float(median)


def _uplink(rng, network):
    med, sig, p_spike, spike_med = NETWORKS[network]
    x = _lognorm(rng, med, sig)
    if rng.random() < p_spike:
        x += _lognorm(rng, spike_med, 0.5)
    return x


def simulate_presses(game: str, profile: HumanProfile | str = "optimized", seed: int = 0) -> list[Press]:
    """Generate the button presses a human with `profile` would make during `game`."""
    prof = PROFILES[profile] if isinstance(profile, str) else profile
    rng = np.random.default_rng(seed)
    e = load_espn(game)
    home_id = next(c["team"]["id"] for c in e["header"]["competitions"][0]["competitors"]
                   if c["homeAway"] == "home")
    presses: list[Press] = []
    hs = as_ = 0
    for p in e["plays"]:
        if not p.get("wallclock"):
            continue
        t_stamp = _ts(p["wallclock"])
        team_id = (p.get("team") or {}).get("id")
        team = "home" if team_id == home_id else "away"
        is_ft = "Free Throw" in p["type"]["text"]
        made = bool(p.get("scoringPlay"))
        pts = int(p.get("scoreValue") or 0)
        shot = bool(p.get("shootingPlay")) and not is_ft
        hb, ab = hs, as_
        if made:
            hs, as_ = int(p["homeScore"]), int(p["awayScore"])
        if not (made or shot):
            continue
        if is_ft and not prof.press_ft:
            continue
        lag = max(0.5, prof.stamp_lag + prof.stamp_lag_sd * rng.standard_normal())
        t_event = t_stamp - lag

        def mk(t_press, action, team_, pts_, kind):
            return Press(t_event, t_press, t_press + _uplink(rng, prof.network), action, team_, pts_,
                         team if made else "none", pts if made else 0, p["id"], p["period"]["number"],
                         p["clock"]["displayValue"], kind, hb, ab)

        if not made:   # missed attempt: occasional false press, then undo
            if rng.random() < prof.false_make:
                pp = 3 if "three" in p["text"].lower() else 2
                t1 = t_event + _lognorm(rng, prof.reaction_median, prof.reaction_sigma)
                presses.append(mk(t1, "score", team, pp, "false_make"))
                presses.append(mk(t1 + _lognorm(rng, prof.realise_median, 0.4), "undo", "", 0, "undo"))
            continue
        if rng.random() < prof.miss:
            continue
        team_p, pts_p, kind = team, pts, "normal"
        if not is_ft and rng.random() < prof.wrong_points:
            pts_p, kind = (2 if pts == 3 else 3), "wrong_points"
        if rng.random() < prof.wrong_team:
            team_p, kind = ("away" if team == "home" else "home"), "wrong_team"
        t1 = t_event + _lognorm(rng, prof.reaction_median, prof.reaction_sigma)
        presses.append(mk(t1, "score", team_p, pts_p, kind))
        if rng.random() < prof.double_tap:
            presses.append(mk(t1 + rng.uniform(0.08, 0.25), "score", team_p, pts_p, "double"))
        if kind == "wrong_team":   # you notice the scoreboard and undo
            presses.append(mk(t1 + _lognorm(rng, prof.realise_median, 0.4), "undo", "", 0, "undo"))
    presses.sort(key=lambda x: x.t_server)
    return presses


if __name__ == "__main__":
    import collections
    import sys
    g = sys.argv[1] if len(sys.argv) > 1 else "lal-sas-2026-11-27"
    for prof in PROFILES:
        ps = simulate_presses(g, prof, seed=1)
        kinds = collections.Counter(x.kind for x in ps)
        lat = sorted(x.t_server - x.t_event for x in ps if x.action == "score")
        print(f"{prof:10s} presses={len(ps):3d} {dict(kinds)} event->server median {lat[len(lat)//2]*1000:.0f} ms"
              f" p90 {lat[int(len(lat)*.9)]*1000:.0f} ms")
