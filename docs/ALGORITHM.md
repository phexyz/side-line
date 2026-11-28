# The side-line algorithm (final, v1)

A fan **in the arena** sees a basket about 2.5–3 s before the official play-by-play stamp, and at least
half a second before the fastest market participants react. They tap one button on their phone. A
relay server next to Kalshi trades that game's winner market (`KXNBAGAME-…-HOME`).

Everything below comes from the closed-loop simulator (`sim/`), which runs on **real Kalshi fill tapes
for 5 NBA games** (~120k fills). Every number was checked against placebos and, where noted, an
independent verifier agent. The algorithm is implemented in `app/server/strategy.py` and
`app/server/engine.py`, with its parameters in `app/server/strategy_params.json`.

## 1. On a tap (team T, points k)

| Step | Rule | Why (evidence) |
|---|---|---|
| Gate | Reject the tap if the system is disarmed or killed, the tap is older than 1.5 s, the same team tapped within the last 1 s, or the book is stale. | Taps that arrive late lose money (placebo: 10 s late = −$16 to −$105 per game). Double taps doubled positions before the fix. |
| Pre-price | `mid_pre` = home mid at (tap time − 0.25 s). | The fair value must not be stacked on a market that has already moved. |
| Dead game | In Q4/OT with ≤ 24 s left, skip if the basket still leaves T behind. | The score-blind fair-value model predicts big jumps here, but the market doesn't move. Worth +$21/game on the held-out games. |
| Fair value | `fair = model.fair_value.expected_price_after(mid_pre, T, k, period, clock)`. FTs are off by default. | Calibrated on 90 games of Kalshi 1-min mids. Leave-one-out correlation 0.91 with realized jumps, MAE 1.6¢. |
| Limit | `limit = floor_c(min(ask_pre + 0.4·move, fair − fee(fair) − 1¢, 0.96))`. Skip if the expected move is < 4¢ or the limit is below the ask. | `chase` and `min_edge` were swept. Taking liquidity only pays on big expected moves. |
| Size | `count = min($ cap, exposure room, inventory room) / limit`. Pending resting bids count against the 2,000-contract inventory cap. | The inventory cap is what keeps the book from turning into a big underdog bet. |
| **IOC** | One immediate-or-cancel buy of T's side at `limit`. V2 `side: bid` for home, `ask` at 1−limit for away. All trading happens on the home ticker, so taps for opposite teams net. | — |
| **Resting bid** | If budget is left after the IOC **and** `limit ≥ ask_pre + 2¢` (a big jump), rest the remainder as a **post-only bid at limit − 1¢ for 6 s**. Cancel it on the next tap, on UNDO, or on timeout. **In Q4/OT, for a *fresh* tap**, the gate is 1¢. A tap is fresh when the scorer's side moved ≤ 30% of the expected jump over the 5 s before the tap. | **The biggest single gain** (r1: +$93/game EV at 12 seeds). Slow sellers still trading on the old score fill it. The gate keeps it informed: without the gate, a 10 s-late placebo made money. The fresh-late relaxation is r3 SelectR3: +$69/game EV, verified at 48 fresh seeds, placebos negative. |
| **Exit** | **One merged post-only exit for the whole same-side position**, priced at `max(fair, current ask)`. It is re-priced every 1 s and worked for 60 s, then whatever is left is **held**. The next opposite tap nets it for free (a YES+NO pair pays $1), and anything still open settles. | Every taker exit loses (fees in and out ≈ 3.5¢ vs a ≈ 3.3¢ move). Merged exits (r3 ExitSel) score about the same EV as the best alternative, with a **10th-percentile game of −$27 instead of −$474**. |
| Re-offer | A same-side tap that doesn't trade (no edge, no room, dead game, …) still re-offers the held position at the new fair. | Your side just scored, so the jump is coming. Part of ExitSel. |
| UNDO | Reverses only the last real tap's contracts (aggressive reduce-only IOC), and cancels its resting bid and exit. | Before the fix, UNDO dumped the whole position: about −$25/game. |
| Risk | Per-tap $ cap, exposure cap, daily loss stop, 3-consecutive-loss disarm, heartbeat-loss disarm, phone KILL / FLATTEN, server `relayctl`. | — |

**Three shipped configurations** (`STRATEGY_PARAMS=<file>`):

| file | for | default sim EV | strict sim EV | 10th-pct (default) |
|---|---|---|---|---|
| `strategy_params.json` (**pilot, default**) | lowest risk | $393 | $88 | +$240 |
| `strategy_params.champion.json` | pilot + 3× Q4/OT sizing | $431 | $113 | +$17 |
| `strategy_params.selectr3.json` | if paper shows thin, strict-like liquidity | $349 | **$153** | +$170 |

Late-game sizing (`late_mult`, 3× in Q4/OT) adds expected value in the simulator but not in the full app
replay ($415 vs $441). It also nearly doubles the downside, so it is **off by default**. It is available
in `strategy_params.champion.json` for after the pilot.

## 2. Expected performance ($1,000 per tap)

All results are on 5 games from 2026-11-27, all of which were close finishes. That flatters every number.
"EV" marks each fill to the mid 30 s later, which removes luck from leftover positions.

The deployed configuration is `sim/variants/final.py` (`PILOT` = `app/server/strategy_params.json`).

| World | What it assumes | EV / game (worse of train/valid) | 10th-pct game |
|---|---|---|---|
| Strict simulator, realistic human | IOC only gets quotes provably resting when it arrives; resting orders only fill on trade-through; the basket is never earlier than first market evidence − 0.5 s; 5% missed taps, wrong taps, double taps | **≈ $88** (champion 3×Q4: $113) | **+$44** |
| Default simulator, realistic human | Looser liquidity, timing taken from the stamp | ≈ $393 (champion: $431) | +$240 |
| Full app replay, perfect tapper, 0.4 s reaction (strict matching) | Deployed code path end to end | ≈ $445 (0.8 s reaction: $232; 25% liquidity share: $206) | — |
| **Placebo: always the wrong team** | — | **−$1,510** (app), −$773 (sim) | — |

**Plan on roughly $100–300 per game at $1k per tap** until paper and live sessions measure the real lead
time and fill share. The improvement loop's history, with every idea tried and its score, is in
`sim/variants/` and `sim/variants/VERIFY_NOTES.md`. The candidate table is in `sim/results/final_select.json`.

## 3. What the evidence says does *not* work

- **Taker exits** in any form. Fees on both sides are larger than the move.
- **Holding to the final buzzer.** EV is fine, but each game swings ±$1–2k, and the realized results
  across the 5 games were noise.
- **Ungated resting bids, larger chase, re-sweeps.** They look good in the loose simulator, but strict
  mode removes the gain or a placebo turns profitable.
- **Faster hardware or language.** The server decides in ~0.2 ms. Your thumb and the network are 99% of
  the latency.

## 4. Biggest uncertainties (measure these first)

1. **Real fill share** against other fast traders. EV scales roughly linearly with it: $210 → $440 for
   25% → 50% share in the app replay.
2. **Real lead time:** your tap compared with the first market reaction. Below about +0.5 s the edge disappears.
3. **Whether Kalshi delays sports orders.** A Dec 2025 filing was reported; nothing about it appears in
   the current docs. Measure it: compare order `ts_ms` with WebSocket trade timestamps.
4. **Legal / terms of service:** see `docs/deployment_research.md` §5.
