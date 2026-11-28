"""Real-time fair value for the Kalshi NBA game-winner market (KXNBAGAME). Stdlib only, ~10 us/call.

Two layers, both calibrated on Kalshi data (see model/README.md):

1. LEVEL model, fitted to Kalshi 1-minute mid prices across many games (model/calibrate.py):

       D(T)   = sigma * (T + c) ** alpha                # market-implied st.dev. of rest-of-game margin
       mu0    = Phi^-1(p_pregame) * D(2880)             # market's pregame expected home margin
       z      = (margin + h * poss + k * mu0 * T/2880) / D(T)
       P_home = Phi(z)

   T = seconds of regulation left (in OT: seconds left in the OT period); poss = +1 home ball, -1 away, 0 ?

2. JUMP model, fitted to realized Kalshi moves after every score in the tick-data games
   (model/validate.py). At the button press we do NOT need the score: the live price already encodes
   margin, strength and possession. Invert the level model to get the market's z, then a score by
   side s (+1 home / -1 away) moves it by

       dz = s * eff_points[pts] * late(T) / D(T)

   eff_points is the market's average reaction in "points" (2 -> ~1.67, 3 -> ~2.61, FT -> ~0.52: the
   market already prices the ball changing hands and most of a free throw's value before it drops).
   late(T) shrinks the reaction in the last 6 minutes (fouling / clock effects): 1.0 at 6:00 left,
   linear to late_factor at 3:00 left, flat after that and in OT.

`expected_price_after(...)` returns (fair_after, expected_jump) for the HOME-win price.
`mode="structural"` uses the pure level model instead: dz = (s*pts + h*(poss_after-poss_before))/D(T).
"""
from __future__ import annotations

import json
import math
import os
import pathlib
from statistics import NormalDist

_N = NormalDist()
REG_SECONDS = 2880
PERIOD_SECONDS = 720
OT_SECONDS = 300

# Defaults = fitted values (overwritten from params.json written by calibrate.py / validate.py).
PARAMS = {
    "sigma": 0.2355,      # level model scale
    "c": 25.0,            # seconds; floor so D(T) > 0 at the buzzer
    "alpha": 0.575,       # time exponent (pure Brownian motion would be 0.5)
    "k": 1.02,            # weight on pregame-strength drift
    "h": 0.48,            # value of having the ball, points (vs unknown)
    "eff_points": {"1": 0.52, "2": 1.67, "3": 2.61},   # market reaction to a score, in points
    "late_T": 360.0,      # seconds of regulation left below which late_factor applies
    "late_factor": 0.79,
    "jump_scale": 1.0,    # extra multiplier (structural mode only)
    "price_floor": 0.01,
    "price_cap": 0.99,
}
_pf = pathlib.Path(os.environ.get("FV_PARAMS") or pathlib.Path(__file__).with_name("params.json"))
if _pf.exists():
    try:
        PARAMS.update({k: v for k, v in json.loads(_pf.read_text()).get("params", {}).items() if k in PARAMS})
    except (ValueError, OSError):
        pass


def seconds_left_total(period: int, seconds_left_in_period: float) -> float:
    """Regulation seconds remaining; in OT the seconds left in the current OT period."""
    if period <= 4:
        return (4 - period) * PERIOD_SECONDS + max(0.0, seconds_left_in_period)
    return max(0.0, seconds_left_in_period)


def parse_clock(s: str) -> float:
    """'11:42' -> 702.0, '45.3' -> 45.3"""
    if ":" in s:
        m, sec = s.split(":")
        return int(m) * 60 + float(sec)
    return float(s)


def _D(T: float, p=PARAMS) -> float:
    return p["sigma"] * (max(T, 0.0) + p["c"]) ** p["alpha"]


def _clip(x: float, lo=1e-6, hi=1 - 1e-6) -> float:
    return min(hi, max(lo, x))


def win_prob(home_margin: float, period: int, seconds_left_in_period: float,
             pregame_home_price: float = 0.5, poss: int = 0, p=PARAMS) -> float:
    """Level model: home win probability from the full game state."""
    T = seconds_left_total(period, seconds_left_in_period)
    mu0 = _N.inv_cdf(_clip(pregame_home_price)) * _D(REG_SECONDS, p)
    drift = p["k"] * mu0 * (T / REG_SECONDS if period <= 4 else 0.0)
    return _N.cdf((home_margin + p["h"] * poss + drift) / _D(T, p))


def late_multiplier(T: float, period: int, p=PARAMS) -> float:
    """1.0 until late_T seconds left, linear ramp to late_factor at late_T/2, flat after (and in OT)."""
    if period > 4:
        return p["late_factor"]
    w = min(1.0, max(0.0, (p["late_T"] - T) / (p["late_T"] / 2)))
    return 1.0 - (1.0 - p["late_factor"]) * w


def expected_price_after(pre_price: float, home_scored: bool, points: int, period: int,
                         seconds_left_in_period: float, home_margin_before: float | None = None,
                         possession_hint: int | None = None, poss_flip: float | None = None,
                         mode: str = "empirical", p=PARAMS) -> tuple[float, float]:
    """Expected fair HOME-win price once the market has repriced a score (~20-60 s later).

    pre_price          home-win price just BEFORE the score (mid or last trade), dollars 0-1
    home_scored        True if the home team scored
    points             1, 2 or 3 (and-one: 2 at the basket, then 1 for the free throw)
    period             1-4, 5+ = OT
    seconds_left_in_period   game clock at the score (seconds)
    home_margin_before unused by the jump (the price encodes it); accepted for logging / API stability
    possession_hint    who the MARKET thought had the ball before the score: +1 home, -1 away, 0 unknown.
                       Default None = the scorer (normal half-court possession). Pass the other team for
                       a steal -> instant layup the market had not seen yet (adds 2h points).
    poss_flip          structural mode only: share of a possession change caused (default 1 FG, 0.5 FT)
    mode               "empirical" (default; fitted on realized Kalshi jumps) or "structural"

    Returns (fair_after, expected_jump), jump signed (+ = home up). Away contract: 1-fair_after, -jump.
    """
    s = 1 if home_scored else -1
    T = seconds_left_total(period, seconds_left_in_period)
    pre = _clip(pre_price, 0.002, 0.998)
    z0 = _N.inv_cdf(pre)
    pb = s if possession_hint is None else possession_hint
    if mode == "empirical":
        eff = p["eff_points"].get(str(min(3, max(1, int(points)))), float(points))
        eff *= late_multiplier(T, period, p)
        dz = (s * eff + p["h"] * (s - pb)) / _D(T, p)
    else:
        if poss_flip is None:
            poss_flip = 1.0 if points >= 2 else 0.5
        pa = poss_flip * (-s) + (1 - poss_flip) * pb      # expected possession after the score
        dz = (s * points + p["h"] * (pa - pb)) / _D(T, p) * p["jump_scale"]
    after = min(p["price_cap"], max(p["price_floor"], _N.cdf(z0 + dz)))
    return after, after - pre_price


def kalshi_taker_fee(price: float, contracts: int = 1, rate: float = 0.07) -> float:
    """Kalshi general taker fee: ceil to the cent of rate * C * P * (1-P) (per order)."""
    return math.ceil(round(rate * contracts * price * (1 - price) * 100, 6)) / 100


def trade_plan(pre_price: float, home_scored: bool, points: int, period: int,
               seconds_left_in_period: float, capture: float = 0.6, contracts: int = 100,
               fee_rate: float = 0.07, min_edge_c: float = 0.5, **kw) -> dict:
    """Limit price / exit target for buying the scorer's side (all prices in cents of THAT contract).

    capture = share of the expected jump you are willing to pay up (limit = pre + capture*jump).
    go = expected edge at the limit price, after the taker fee, is at least min_edge_c cents.
    """
    fair, jump = expected_price_after(pre_price, home_scored, points, period, seconds_left_in_period, **kw)
    side_pre = pre_price if home_scored else 1 - pre_price
    side_fair = fair if home_scored else 1 - fair
    gain = abs(jump)
    lim_c = min(99, max(1, math.floor((side_pre + capture * gain) * 100 + 1e-9)))
    fee = kalshi_taker_fee(lim_c / 100, contracts, fee_rate) / contracts
    edge = round((side_fair - lim_c / 100 - fee) * 100, 2)
    return {"buy": "home" if home_scored else "away", "pre_c": round(side_pre * 100, 1),
            "fair_after_c": round(side_fair * 100, 1), "jump_c": round(gain * 100, 2),
            "limit_c": lim_c, "exit_target_c": round(side_fair * 100, 1),
            "edge_at_limit_c": edge, "go": edge >= min_edge_c}


MINUTES_GRID = [48, 44, 40, 36, 32, 28, 24, 20, 16, 12, 10, 8, 7, 6, 5, 4, 3.5, 3, 2.5, 2, 1.75, 1.5, 1.25, 1,
                0.875, 0.75, 0.625, 0.5, 0.4, 0.3, 0.2, 0.1, 0]


def jump_table(path: str | None = None, p=PARAMS) -> dict:
    """Lookup: table[pts][i_minutes][j] = jump in cents for the SCORER's contract priced pre_c[j]
    with MINUTES_GRID[i] regulation minutes left (interpolate linearly; OT ~ use the 5/4/... rows)."""
    out = {"note": "jump (cents) of the scoring team's YES price; rows=minutes of regulation left, "
                   "cols=pre-score price of that contract in cents; empirical mode; interpolate",
           "params": {k: v for k, v in p.items()}, "minutes_left": MINUTES_GRID,
           "pre_c": list(range(1, 100)), "table": {}}
    for pts in (1, 2, 3):
        rows = []
        for m in MINUTES_GRID:
            T = m * 60
            per = 4 if T <= PERIOD_SECONDS else 4 - int((T - 1e-9) // PERIOD_SECONDS)
            sl = T - (4 - per) * PERIOD_SECONDS
            rows.append([round(expected_price_after(c / 100, True, pts, per, sl, p=p)[1] * 100, 2)
                         for c in range(1, 100)])
        out["table"][str(pts)] = rows
    if path:
        pathlib.Path(path).write_text(json.dumps(out, separators=(",", ":")))
    return out


def lookup_jump(table: dict, pts: int, minutes_left: float, pre_c: float) -> float:
    """Bilinear interpolation in a jump_table() dict (what a phone/JS client would do)."""
    ms, cs, tb = table["minutes_left"], table["pre_c"], table["table"][str(pts)]
    i = max(0, min(len(ms) - 2, next((k for k in range(len(ms) - 1) if ms[k + 1] <= minutes_left), len(ms) - 2)))
    wm = 0.0 if ms[i] == ms[i + 1] else (ms[i] - minutes_left) / (ms[i] - ms[i + 1])
    wm = min(1.0, max(0.0, wm))
    j = max(0, min(len(cs) - 2, int(pre_c) - cs[0]))
    wc = min(1.0, max(0.0, pre_c - cs[j]))
    a = tb[i][j] * (1 - wc) + tb[i][j + 1] * wc
    b = tb[i + 1][j] * (1 - wc) + tb[i + 1][j + 1] * wc
    return a * (1 - wm) + b * wm


if __name__ == "__main__":
    for pre, hs, pts, per, clk in [(0.5, True, 2, 1, "11:00"), (0.5, True, 3, 4, "2:00"),
                                   (0.7, False, 2, 4, "0:45"), (0.55, True, 1, 3, "5:00")]:
        f, j = expected_price_after(pre, hs, pts, per, parse_clock(clk))
        print(f"pre={pre} home_scored={hs} pts={pts} Q{per} {clk}: fair={f:.4f} jump={j*100:+.2f}c  "
              f"plan={trade_plan(pre, hs, pts, per, parse_clock(clk))}")
