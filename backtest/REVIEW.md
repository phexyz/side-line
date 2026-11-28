# Adversarial review of the backtest and recommended parameters

Reproduce: `python backtest/review.py` (about 2 min) writes `results/review.json`. Everything is paper simulation on
local data. Nothing places orders. All numbers below are mark P&L per game, the mean over the 5 Nov-27 games,
with the recommended parameters (bm model, chase 0.75, $5k per tap, 5,000-contract position limit,
maker_hold+1xE@H10, field goals only) unless the text says otherwise.

## Verdict

The edge looks real but is about **half to a third** of the headline. The claimed ~$1,000/game rests on two
optimistic modelling choices, and neither is a code bug:

1. **The liquidity model doesn't match the order type.** The app sends one IOC limit order, but the engine fills
   it from taker buys up to 5 s after arrival. 70-75% of the simulated entry contracts come from fills 2-5 s
   after arrival, and many of those asks were provably posted after the order would have died.
2. **The stamp timing lets the tap land before the basket.** It fixes the basket at ESPN stamp − 2.75 s for every
   play. On plays where the market visibly reacts later than that, the simulated order sits in front of the
   stale book for seconds, longer than is physically possible.

With both fixed, and the 5 close games reweighted toward a normal mix of game endings, a defensible planning
number at a realistic human latency (0.6 s) is **about $300/game (90% game-bootstrap band $120-$525)**. The full
range across assumptions runs from ~$150 (if the fastest bots react within 0.3 s of the basket) to ~$650. The
"0.2 s optimized" latency is not achievable by a human who has to see the ball go in and press team plus points.

## What was checked, and what held up

| check | result |
|---|---|
| Direction labels | OK. Every ESPN scoring play's `team` matches the score change (0 mismatches in 5 games). The Kalshi contract is the home team in all 5, and its last price (0.99/0.01) matches the ESPN winner. |
| Timestamp units | OK. Kalshi `created_time` is ISO with µs, ESPN `wallclock` is ISO with 1 s resolution, both parsed to unix seconds UTC. |
| Lookahead in the decision | OK. ask/bid/mid come from the tape up to `t_event`. E uses mid_pre, the scoreboard before the play, and pts_eff fitted to ESPN WP on LAL@SAS (not Kalshi). The filters use only pre-event information. |
| Same fill counted for several plays | Negligible. No fill feeds two entries, because the entry window stops at the next play's event. One fill (2,000 contracts, MEM@MIN) feeds both one play's maker exit and another's entry. |
| Fees | Formula OK: taker 0.07·C·P(1−P), maker 0.0175·C·P(1−P), series `quadratic_with_maker_fees`. Kalshi's fee-rounding doc (seen only as a search snippet; docs.kalshi.com is blocked here) describes per-fill rounding at 6 decimals with a per-order accumulator. Rounding up once per order is therefore right or slightly conservative. Round-trip taker trading loses, as claimed. |
| Settlement / mark definition | Unbiased, but noisy. Hold P&L is marked at the mid 10 s after arrival. Re-marking the same trades at +20/+30/+60/+120 s moves the mean per trade by only +0.0 to +0.3c. The contract-weighted change is −$75 to −$570/game, but every 95% bootstrap interval includes 0 (`N_mark_drift`), so there is no significant overshoot or mean reversion. Realized settlement ($321/game) is consistent with the mark within the ±$1-2k open-position noise. |
| Model (`model/validate.py`, rerun) | Reproduces: live window LOO n=375, corr 0.91, MAE 1.58c, slope 1.0. LAL@SAS held out: corr 0.913, MAE 1.50c. The ESPN benchmark is worse (0.816 / 2.12c). The jump model is sound. It is not what limits the profit. |
| Placebo | Fake taps 45 s away from any basket lose 2.1c per contract. The engine doesn't make money from noise. |

## Problems found

### 1. The IOC order is filled from liquidity that appeared later (biggest effect)

`entry()` treats any taker buy of the scoring side at ≤ limit within `window` s after arrival as an ask our order
could have hit. A real IOC can only hit asks that are resting at the instant it arrives.

Entry contracts by delay after arrival (0.2 s, central liquidity, all games): 0-1 s 30k, 1-2 s 49k, 2-5 s 187k.
In ATL@BOS 39k of 56k contracts come from fills 2-5 s after arrival.

There is a data-driven test. If a taker buy traded **above** price p before a later fill at p, nothing was offered
at ≤ p at that moment, so the ask at p was posted afterwards. I added `Exec(strict=True)`, which drops those
fills (a "monotone sweep" constraint). Fills inside one sweep, at the same timestamp in ascending price, stay
valid.

| stamp timing, 0.6 s | loose (as published) | strict |
|---|---|---|
| 50% of fills, 5 s | $994 | $435 |
| 100% of fills, 5 s | n/a | $732 |
| 100% of fills, 10 s | $1,362 | $633 |
| 50% of fills, 1 s | n/a | $98 |

Under strict, "100% of fills" is defensible because the order arrives first. 50% is the haircut for asks that get
cancelled or that a competitor takes at the same moment.

The alternative is a resting limit order, which can catch later asks. But anything that crosses a resting bid
executes at **our** limit, not at the cheaper tape price, pays the maker fee, and gets adversely selected
(sellers hit us when the price falls). The 5 s loose model therefore overstates both the fill size and the
price.

### 2. Stamp timing allows taps before the event (second biggest effect)

The first market evidence is the first price-moving fill (≥ ask + max(1c, E/3)) or the first same-direction
volume burst (≥ max(1,000, 5×baseline) contracts in 1 s, which catches informed buying into a deep stale ask
without moving the price). Its median is −0.8 to +0.5 s from the ESPN stamp, with p25 at −1.3 to −4.1 s.

The engine puts the tap at stamp − 2.75 s on every play. On a third to a half of plays that is more than 1 s
before anyone in the market showed any reaction, and for a human tapper that means seeing the basket before
it happens.

`CausalSim` in review.py (mode `hyb`) uses `t_event = max(stamp − 2.75, first evidence − REACT)`. REACT is the
fastest competitor's reaction time after the basket. This can only make timing **less** favourable than the
published model, never more.

| hybrid timing, strict 100% / 50% | 0.2 s | 0.6 s | 0.8 s |
|---|---|---|---|
| REACT 0.3 s (courtside-speed bots) | $610 / $406 | $366 / $231 | $141 / $145 |
| REACT 0.5 s | $656 / $432 | $458 / $294 | $369 / $238 |
| REACT 1.0 s (official-feed-speed bots) | $707 / $473 | $639 / $418 | $645 / $405 |
| REACT 1.5 s | $713 / $473 | $674 / $442 | $690 / $428 |

The published market-anchor results (0.6 s → $80-$95 at react 0.3-0.5) are too pessimistic, because they ignore
early informed volume that doesn't move the price. The published stamp results (~$1,000) are too optimistic.
The pure market anchor using burst detection is also unreliable: noise bursts place the event several seconds
early and inflate P&L to over $1,100. Only the hybrid version is defensible.

### 3. Sample bias: 5 close games, profit in a handful of Q4 trades

All 5 games finished within 4 points. The top 5 trades per game make up 95% of ATL@BOS's P&L (the "holdout"
game), 74% of DAL@PHX, 65% of LAL@SAS, 66% of MEM@MIN and 78% of NOP@LAC.

Splitting P&L into clutch plays (Q4/OT, ≤ 5:00 left, |margin| ≤ 5) and the rest, and weighting clutch at 0.45
(roughly the share of NBA games that reach clutch time; this sample has 1.0), cuts the defensible number by about
30% (`L_close_game_reweight`, `O_defensible`).

### 4. Latency assumptions

"0.2 s optimized" assumes the whole tap → order path takes 0.2 s. A human choice reaction (is it good, which
team, 2 or 3) takes about 0.35-0.6 s by itself. I use **0.6 s as central and 0.8 s as conservative**. 0.2 s is an
upper bound for anticipatory taps, and those carry more wrong-tap risk at about −$8.6 per wrong tap (placebo).

### 5. Smaller issues (documented, not material)

- Fixed: `run(cap_rule="liq")` probed liquidity with an unlimited window for `maker_hold` exits, while
  `trade()` limits it. It only affects the `liq` rows of size_rules.csv. One line in engine.py.
- The maker exit counts 100% of a trade-through fill even when entry uses `share`=0.5. Immaterial: maker_hold
  and hold@H10 differ by under $10/game.
- Stage-2 leave-one-game-out is unstable. 2 of 4 folds switched to taker@H40 with no position limit and lost
  money. The `maker_hold`/`hold` family stays positive out of sample under every timing and liquidity model
  tested here (20 of 20 game × world cells for the recommended setup).
- Our implied share of the same-direction volume in the 5 s window is 17-44%. Market impact and maker
  adaptation (makers pulling stale asks faster once someone farms them) are not modelled, so the edge should be
  expected to decay.
- The fair-value model in `model/` is better than the bm model the backtest uses (MAE 1.58c vs ESPN-like). It is
  validated on the same 5 tick games used here (leave-one-game-out), so it isn't independent evidence of
  profit.

## Which parameters survive

`M_resweep_defensible` re-sweeps chase × exit × filter × position limit in 4 defensible worlds (hybrid
timing with REACT 0.5 or 1.0 s, strict IOC liquidity at 100% or 50%, 0.6 s), reporting all 5 games.

| parameter | verdict |
|---|---|
| Exit `maker_hold` + 1×E @ 10 s, no taker exit | **Survives.** Best exit in every slice. Taker exits are negative (−$434/game). Pure hold is $85-225 worse. |
| Chase 0.75 | **Survives.** 0.5 and 1.0 lose $40-60/game, and 0.25 loses ~$150. |
| Field goals only, mid_pre in [0.05, 0.95] | **Survives.** Adding a 2c minimum E is neutral (+$10). Trading free throws costs ~$110. Last-6-minutes only costs ~$150. |
| $5,000 per tap | Survives. It rarely binds, because the position limit and the liquidity bind first. |
| Position limit 5,000 contracts | Survives as a risk choice. 10,000 adds ~$110/game ($452 → $564) at twice the open-position variance. |
| Stamp lag 2.75 s as "event time" | **Does not survive** as a point assumption. Use hybrid timing. |
| Liquidity 50% / 5 s loose | **Does not survive.** Use strict IOC, 50-100%. |
| 0.2 s latency | Not a human number. Plan on 0.6-0.8 s. |

## Corrected $/game (recommended parameters)

| scenario | $/game |
|---|---|
| Published central (stamp timing, loose 50%/5 s, 0.2 s) | $1,025 |
| Strict IOC only (stamp timing, 0.6 s, 50-100%) | $435-$732 |
| Strict + hybrid timing, 0.6 s, REACT 0.5-1.0 s, 50-100% (5 close games) | $294-$639, mean $452 |
| … reweighted to 45% clutch games | $198-$469, **mean $319**, 90% game-bootstrap $120-$525 |
| Same at 0.8 s | mean $299 (bootstrap $113-$493) |
| Fast-bot world (REACT 0.3 s), 0.6 s, reweighted roughly ×0.7 | ~$160-$260 |
| Position limit 10k instead of 5k, 0.6 s, reweighted | mean $400 (bootstrap $149-$651) |

**Planning range: $150-$500 per game, central about $300, at a human 0.6 s latency.** Expect around ±$1-2k per
game of realized open-position noise on top, and decay as makers adapt. These are mark-to-market expectations
from 5 games on one night, not a guarantee.
