# Real-time fair value (`model/`)

What the app needs at the moment the button is pressed: **where will the Kalshi home-win price settle
once the market has priced this score?** That gives the limit price (how far to chase) and the exit target.

```python
from model.fair_value import expected_price_after, trade_plan, parse_clock

fair_after, jump = expected_price_after(
    pre_price=0.55,          # home-win price just BEFORE the score (mid or last trade), dollars
    home_scored=True,
    points=2,                # 1, 2, 3 (and-one = 2 now, then 1 for the free throw)
    period=4,                # 5+ = OT
    seconds_left_in_period=parse_clock("2:00"),
    home_margin_before=None,     # optional, not needed: the price already encodes it
    possession_hint=None,        # who the market thought had the ball; None = the scorer (normal)
)
# -> (0.7345, 0.1845)   jump is signed (+ = home up). Away contract: 1 - fair_after, -jump.

trade_plan(0.55, True, 2, 4, 120.0, capture=0.6, contracts=100)
# -> {'buy': 'home', 'pre_c': 55.0, 'fair_after_c': 73.4, 'jump_c': 18.45, 'limit_c': 66,
#     'exit_target_c': 73.4, 'edge_at_limit_c': 5.9, 'go': True}
```

* Stdlib only (`statistics.NormalDist`), **~1 µs per call**; parameters load from `params.json`
  (override path with env `FV_PARAMS`).
* `jump_table.json` (36 KB) is the same model precomputed for a phone/JS client:
  `table[pts][i_minutes_left][pre_c-1]` = jump in cents of the scorer's contract, rows at
  `minutes_left` (48 … 0, dense in the last 2 min). `lookup_jump()` shows the bilinear interpolation.
  Median interpolation error vs the function 0.004c, p99 < 0.8c (worst in the final seconds, where
  you should call the function instead; porting it needs only Phi and Phi^-1).

## The model

**Level model** (fitted to Kalshi 1-minute mids, 55 games):

```
D(T)  = sigma * (T + c)^alpha               market-implied st.dev. of the rest-of-game margin (points)
mu0   = Phi^-1(p_pregame) * D(2880)         pregame expected home margin implied by the pregame price
P     = Phi( (margin + h*poss + k*mu0*T/2880) / D(T) )
```
T = regulation seconds left (OT: seconds left in the OT period), poss = +1/-1/0.

**Jump model** (fitted to realized Kalshi moves after 375-396 scores in 5 tick-data games):
invert the level model at the live price (z0 = Phi^-1(pre_price)) and move z by

```
dz = s * eff_points[pts] * late(T) / D(T)          s = +1 home scored, -1 away
```
`eff_points` is the market's average reaction, measured in the level model's "points".
The margin itself never enters the jump: the price already contains it.

Fitted parameters (`params.json`):

| param | value | meaning |
|---|---|---|
| sigma, c, alpha | 0.2207, 23.3 s, 0.586 | D(T): 23.6 pts at tip, 15.8 at half, 10.6 with 12 min left, 7.2 at 6 min, 4.1 at 2 min, 3.0 at 1 min |
| k | 1.02 | pregame strength drifts out linearly with time (k≈1 = consistent with the pregame price) |
| h | 0.50 | having the ball is worth ~0.5 pt vs unknown (≈1 pt swing between teams) |
| eff_points 1 / 2 / 3 | 0.53 / 1.69 / 2.61 | market reaction to a FT / 2 / 3 (live-price definition) |
| late_factor | 0.78 | reaction shrinks ×0.78 by 3:00 left in Q4 (linear from 6:00) and in OT |

Why `eff_points` < points: the market already prices that the scoring team had the ball (a possession
is worth ~1 point) and most of a free throw's value when the foul is called (FT% ≈ 78%). The purely
structural answer (`mode="structural"`: points minus the possession flip, 2 → 1.0, 3 → 2.0) predicts
jumps that are **too small** for 2s and too large for FTs. The data say 2s move the market ~1.7 "points"
and 3s ~2.6.

Typical jumps (scorer at 50c, cents): 

| pts | Q1 12:00 | Q2 6:00 | Q3 6:00 | Q4 6:00 | Q4 2:00 | Q4 0:30 |
|---|---|---|---|---|---|---|
| FT | 0.9 | 1.2 | 1.6 | 2.9 | 3.2 | 5.6 |
| 2 | 2.9 | 3.8 | 5.0 | 9.3 | 9.9 | 17.0 |
| 3 | 4.4 | 5.8 | 7.7 | 14.1 | 14.9 | 24.4 |

At 80c the jumps are ~65% of these. Early-game FTs and 2s (1-3c) are below or near Kalshi's taker
fee (0.07·P·(1−P) rounded up to the cent per order: 1.75c/contract at 50c), so `trade_plan` returns
`go=False` there.

## Data

* `fetch_fv.py`: 600 settled `KXNBAGAME` events (`/events?series_ticker=KXNBAGAME&status=settled`), 1-minute
  candlesticks (`/series/KXNBAGAME/markets/{ticker}/candlesticks?period_interval=1`, with yes_bid/yes_ask
  closes) for the home contract of Nov 2026 games, and ESPN scoreboard + summary (plays, winprobability).
  ≥2 s between Kalshi calls, exponential back-off on 429, never `/markets/trades`. Cache: `data/fv_cache/`.
* Level rows: candle-close mid, game state = last ESPN play stamped ≤ t+3 s, dropped if a score is
  within ±15 s, spread > 4c or mid outside [3c, 97c]. Possession inferred from play types (rebounds,
  turnovers, made shots, last FT); known on 99% of rows.
* Jump validation: tick fills (`data/<game>/kalshi_trades.json`) for the 5 Nov 27 games
  (LAL@SAS, ATL@BOS, DAL@PHX, MEM@MIN, NOP@LAC).

## Calibration evidence

### Level model vs Kalshi mids (3,313 rows, 55 games; 5-fold cross-validation by game)

| variant | CV MAE | CV RMSE | bias |
|---|---|---|---|
| **probit, free alpha (used)** | **1.83c** | 2.70c | −0.16c |
| probit, alpha = 0.5 (pure Brownian) | 2.06c | 2.90c | −0.21c |
| no possession term | 2.08c | 3.22c | −0.08c |
| logistic link | 1.95c | 2.85c | −0.17c |
| *ESPN winprobability vs Kalshi mid, same rows* | *5.31c* | *6.95c* | *+0.09c* (corr 0.974) |

MAE by time left: 1.15c (Q1), 1.46c (Q2), 1.98c (Q3), 2.14c (Q4 > 5 min), 2.57c (2–5 min), 4.11c (< 2 min).
Row-level Brier on the final result: Kalshi mid 0.1768, model 0.1762 (the same, as intended).

The market behaves as if margins were noisier than the textbook Brownian motion (sigma·sqrt(2880) ≈ 13–16
pts; ESPN's own curve fits D(2880) ≈ 18). Kalshi's D(T) is larger early and shrinks faster (alpha 0.59).
ESPN's win probability is a poor proxy for the Kalshi price (MAE 5.3c), so the app should anchor on
the live Kalshi price, not on ESPN.

### Predicted jump vs realized move after each score (5 tick-data games)

realized = median fill price in [t0+20, t0+60] s − before (clipped at neighbouring scores).
eff_points are fitted **leave-one-game-out** (the held-out game never informs its own prediction).

| before-price definition | model | n | corr | MAE | bias (scorer view) | slope real~pred |
|---|---|---|---|---|---|---|
| live: median fill [t0−12, t0−4] (what the app sees at the tap) | **empirical (default)** | 375 | **0.912** | **1.58c** | −0.03c | 1.00 |
| | structural level model only | 375 | 0.844 | 2.15c | −0.73c | 1.18 |
| | ESPN Δwin-prob (benchmark) | 375 | 0.816 | 2.12c | −0.34c | 1.10 |
| task window: median fill [t0−60, t0−8] | **empirical** (refit on this window) | 396 | **0.911** | **1.74c** | −0.08c | 1.02 |
| | structural level model only | 396 | 0.857 | 2.36c | −1.18c | 1.33 |
| | ESPN Δwin-prob | 396 | 0.814 | 2.40c | −0.84c | 1.24 |

corr is on signed home-dollar moves; bias "scorer view" = mean(predicted − realized) with both signed
in the scorer's favour (+ = model over-predicts the jump size). Correlation of jump *size* alone
(scorer view): 0.77 (empirical) vs 0.69 (structural) vs 0.63 (ESPN). Direction right on 96.7% of
scores with a > 0.5c move (the misses are mostly FTs).

LAL@SAS alone (live window, held out): n=92, corr 0.912, MAE 1.51c, bias +0.17c (ESPN: corr 0.795,
MAE 2.17c). Every held-out game: corr 0.91–0.93, MAE 1.46–1.80c.

By score type (live, LOO): FT n=86 MAE 1.72c, bias −0.01c (size corr 0.18: FT moves are small and
noisy); 2s n=204 MAE 1.69c, bias −0.08c; 3s n=85 MAE 1.20c, bias +0.05c, size corr 0.86.
By time: 1st half MAE 1.07c, 2nd half > 6 min 1.59c, last 6 min + OT 3.00c (bias +0.49c; n=59).

eff_points per game (live): 2s 1.44–1.94, 3s 2.39–2.93, FTs 0.42–1.21. That spread is the game-to-game
uncertainty; the pooled values are what the app uses.

**Robustness:** refitting the level model **without** the five Nov 27 games (45 games) gives sigma 0.215,
alpha 0.589, h 0.48, and the same jump validation (live: corr 0.911, MAE 1.57c; task window: corr
0.910, MAE 1.75c). `validation_holdout_nov27.json`.

## How the app should use it

1. Keep a live Kalshi price (WebSocket ticker/orderbook) and send `pre_price` = mid **from just before
   the event**, i.e. the price frozen ~0.5 s before the tap, not after the fastest traders have moved
   it. If the book has already moved by more than about half of `jump`, skip the trade.
2. Limit price = `pre + capture·jump` on the scorer's contract (`trade_plan`, capture ≈ 0.5–0.7);
   exit target = `fair_after` (rest a sell there; the reprice is ~80% done 2 s after the official
   stamp and settles within 20–60 s).
3. FTs: free-throw jumps are small and noisy (size corr 0.18). Treat them as no-trade except late in close games.
4. Last 6 minutes: biggest jumps, but also the biggest errors (MAE 3c) and fouling / timeout dynamics.
   Use a smaller capture there.
5. `possession_hint`: after a steal → breakaway the market may not have priced the turnover; passing
   the other team adds 2h ≈ 1 point to the jump. The default (scorer had the ball) is what the fit assumes.

## Reproduce

```
python model/fetch_fv.py 90                    # cached; ~1 Kalshi request per game
python model/calibrate.py                      # level fit -> params.json (+ calibration block)
python model/validate.py --write-scale         # jump fit + LOO validation -> params.json, jump_table.json,
                                               #   validation.json, validation_events.csv
python model/calibrate.py --exclude 26NOV27 --out /tmp/p.json && \
  FV_PARAMS=/tmp/p.json python model/validate.py --tag holdout_nov27    # robustness
```

## Caveats

* Jumps are validated on 5 games from one night (≈ 380 scores). The level fit uses 55 games.
* "realized" is a 20–60 s median. It includes what happened next (the opponent's possession) and
  ignores how fast you could actually exit.
* The candle mid is a 1-minute close and can be stale. Rows with wide spreads were dropped.
* The possession inference is a heuristic. Technical FTs, flagrants, reviews and goaltending are not modelled.
* Kalshi fees: taker = ceil(0.07·C·P·(1−P)) to the cent per order. Many sports series also charge a
  maker fee of 0.0175·C·P·(1−P). Check kalshi.com/fee-schedule before going live.
