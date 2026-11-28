# Backtest: arena tap → Kalshi game-winner order

An event-driven backtester and parameter sweep for this strategy: tap when you see a basket, a relay fires
a limit order on `KXNBAGAME-*`, then exit. It is grounded in the public Kalshi fill tape for five
2026-11-27 games: LAL@SAS (54.9k fills), ATL@BOS (18.6k), DAL@PHX (13.6k), MEM@MIN (17.1k), NOP@LAC (16.0k).
**Paper research only. Nothing here places orders.**

```
python backtest/sweep.py     # ~6 min: tables, selection, LOQO/halves/LOGO, robustness -> results/
python backtest/placebo.py   # phantom taps at no-event times (false-tap cost; checks for money-from-noise)
```

## What is simulated (backtest/engine.py)

| step | model |
|---|---|
| event time | `t_event = t0 − STAMP_LAG` (t0 = ESPN wallclock). Lag tested at 2.0 / **2.75** / 3.5 s. Sensitivity `anchor=mkt`: `t_event = first market reaction − react` (0.3/0.5/0.8 s), i.e. *the fastest bot saw it `react` s after the event* |
| arrival | `t_arr = t_event + LATENCY`, latency 0.2 / 0.4 / 0.6 / 1.0 s |
| decision info | team + points (the button), the tape up to `t_event` (ask = last taker-buy price, bid = last taker-sell price), scoreboard before the play, tape up to `t_arr` (for the "already moved" filter). No lookahead. |
| fair jump E | **bm** (used for decisions): `z=Φ⁻¹(mid_pre)`, `E = Φ(z + pts_eff/(1.85·√min_left)) − mid_pre`, with `pts_eff = {1: 0.05, 2: 0.65, 3: 1.10}` fit to *ESPN* win prob on LAL@SAS only. **espn** (ESPN post-play WP change) is a benchmark only: it isn't available live when you tap. Both are calibrated on Kalshi: slope of realized move on E ≈ 0.9–1.15 in-sample and out-of-sample. |
| entry | limit = `floor_cent(ask_pre + chase·E)`. There's no historical book, so same-direction taker fills after `t_arr` at ≤ limit stand in for resting asks that would have filled us (cheapest first) × `share`, within `window` s and before the next play's event. Liquidity worlds: optimistic 100%/10 s, **central 50%/5 s**, 25%/10 s, first-2 s 100%, pessimistic 100%/1 s. |
| exits | `taker@H` sells at the bid at `t_arr+H` and pays the taker fee. `maker+T@H` rests a sell at `vwap+T` (T = 2c, 3c, 0.5·E, 1·E), fills only on later taker buys trading through (50% of size when they print exactly at the price), and the leftover is taker-exited. **`hold`** never pays to exit: Kalshi YES+NO in one market pay exactly $1, so the next opposite tap closes the position and the rest settles. It's marked at the post-event mid (median seller & buyer fill ±5 s at `t_arr+20`). **`maker_hold`** = maker exit with the leftover held. `settle` = realized game result. |
| fees | `GET /series/KXNBAGAME` returns `fee_type=quadratic_with_maker_fees, fee_multiplier=1`, so taker = `ceil_cent(0.07·C·P·(1−P))` and maker = `ceil_cent(0.0175·C·P·(1−P))`, rounded up once per order (assumed; Kalshi docs weren't reachable from this sandbox). |
| inventory | `inv_cap` = max net position in home-equivalent contracts. Same-direction entries shrink to fit; entries that reduce risk are always allowed. |

## Key results

1. **Round-trip taker trading loses money.** Taker in plus taker out costs ~3.5c at P≈0.5 in fees plus ~1c
   spread. The average realized move is only ~3.3c. Every `taker@H` exit is negative on average over the
   5 games (−$60 to −$370 per game at the recommended entry). Earlier "+1.5c net" figures charged the fee
   on one side only.
2. **The edge survives if you never pay to exit.** `hold` / `maker_hold` exits are positive in every game,
   every latency and every liquidity world tested (stamp anchor), and also in the placebo-controlled sense below.
3. **Inventory is the real risk.** A $ cap buys many more contracts of the cheap side, so an uncapped book
   drifts into a large underdog position: 90k contracts on LAL@SAS, where realized settlement was +$45k
   from luck and NOP@LAC was −$7.7k. `inv_cap` fixes this. Expected (mark) P&L by cap, central liquidity,
   0.2 s: 1k → $417/game, 2k → $635, 3k → $845, **5k → $1,025**, 10k → $1,083, uncapped → $1,322.
4. **Profit is concentrated in Q4 of close games.** About 80–95% of P&L is in Q4. Q1–Q2 is roughly
   breakeven. All 5 sample games finished within 4 points, so expect less in blowouts.
5. **Latency matters only if bots are fast.** Under the stamp anchor, 0.2 s vs 0.6 s barely differs
   ($1,025 vs $994), because both land before the tape starts moving (~1.5 s before the stamp). Under the
   market anchor (the first mover saw the event 0.3–0.5 s after it happened), 0.2 s keeps $640–$720/game
   but 0.6 s drops to $80–$95/game. With react = 0.8 s, 0.6 s gets $670. **Being faster than the fastest
   existing bot is what decides the profit.**
6. **Placebo.** Phantom taps 45 s away from any score lose −2.1c per contract (−$8.6 per trade, 439 trades).
   So the engine isn't generating P&L from noise, and that is roughly the cost of one wrong tap.

## Recommended parameters (pooled selection, ATL@BOS never used)

| parameter | value |
|---|---|
| fair-value model | `bm`, σ = 1.85 pts/√min, pts_eff {1: 0.05, 2: 0.65, 3: 1.10}, minutes_left floored at 0.25 |
| what to trade | made **field goals only** (2 and 3). Skip free throws. Skip if pre-event mid is outside [0.05, 0.95]. No min-E / margin / phase / already-moved filter (each one cost P&L when added) |
| entry | one IOC limit buy of the scorer side at `floor_cent(ask_pre + 0.75·E)`, never below `ask_pre`, max 0.99 |
| size | ≤ **$5,000 per tap** and net position ≤ **5,000 contracts** (home-equivalent). Scale both with bankroll; see `results/size_rules.csv` |
| exit | right after the fill, post a **maker sell at `ceil_cent(vwap + E)`**, live 10 s. Hold whatever is unfilled (no taker exit). Later opposite-team taps net it. Settle the remainder or work it out passively late in the game |

Evidence (mark P&L per game, stamp lag 2.75 s, central liquidity):

| game | role | 0.2 s | 0.6 s |
|---|---|---|---|
| ATL@BOS | **true holdout** | $2,094 | $2,033 |
| DAL@PHX | pool | $681 | $677 |
| LAL@SAS | pool / tuning | $1,681 | $1,582 |
| MEM@MIN | pool | $260 | $275 |
| NOP@LAC | pool | $410 | $402 |
| **mean** | | **$1,025** | **$994** |

The range across liquidity worlds (mean of 5 games, 0.2 s) runs from pessimistic $188 to optimistic $1,373.
Realized settle P&L at the same parameters averages $321 at 0.2 s and $260 at 0.6 s per game; inventory
adds noise of roughly ±$1–2k per game.

Overfitting guards (`results/summary.json`):
- **LAL@SAS-only (spec'd protocol).** The in-sample pick was `hold`, chase 0.75, $5k, K=0.5. LOQO OOS
  summed over 8 worlds was 5,854 vs 17,853 in-sample, which is strong shrinkage (Q4 drives it). It stayed
  positive OOS on all 4 other games.
- **Pooled stage 1 (no inventory cap).** LOGO OOS per game was 6,332 vs 6,504 in-sample, so selection bias
  is small. The pick is stable: `hold`/`maker_hold+1xE`, chase 0.75, $5k, no filters.
- **Stage 2 (inventory-aware).** The objective is mark P&L − 0.25·(0.5$·|end inventory|). The pick
  (above) had pool mean $504 vs holdout $1,218 (averaged over 8 worlds incl. pessimistic). LOGO is less
  stable: 2 of 4 folds switched to `taker@H40`/no cap and lost (−$106, −$794) under the risk penalty, so
  treat the penalty weight as a judgment call. The `maker_hold`/`hold` family itself was never negative
  on a held-out game.

## Expected $/game

| latency | stamp anchor (central) | market anchor, react 0.3–0.8 s (central) | pessimistic liquidity |
|---|---|---|---|
| optimized 0.2 s | ~$1,000 | $640–$970 | $190 (stamp) to $960 (mkt) |
| baseline 0.6 s | ~$1,000 | $80–$670 | $230 (stamp) to $140 (mkt) |

All five samples are close games, so lean toward the lower half of each range.

## Caveats
- Liquidity is inferred from fills. Quotes pulled before anyone traded them are invisible; quotes we take
  might otherwise have gone to faster bots; we ignore our own market impact on later fills.
- The mark-based `hold` value is the expected settlement, not realized cash. Capital is tied up until
  netting or settlement, and the longshot bias could make cheap-side inventory negative-EV.
- Wrong taps (waved-off baskets, charges, reviews) cost about 2c per contract per the placebo, and more
  if the market moves against you.
- Five games from one night, all close. NBA ticket terms prohibit transmitting game data from the arena.
