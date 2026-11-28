# side-line

How much edge does someone have if they know an NBA score a moment before the market does?
Case study: **Lakers @ Spurs, 2026-11-27** (SAS 99–96), moneyline on Kalshi and Polymarket.

## Data (all public, no auth)

| Source | What | Timestamp quality |
|---|---|---|
| ESPN summary API | play-by-play + per-play win probability | `wallclock`, 1 s, official stat entry (lags the real event) |
| Kalshi `/markets/trades` | 54,888 fills on `KXNBAGAME-26NOV27LALSAS-SAS`, 02:00–05:25Z | matching-engine time, µs, with taker side |
| Polymarket data-api v2 `/trades` | 5,563 fills on the moneyline | on-chain block time, 1 s, lags the off-chain match by ~2 s |

No venue publishes historical order books. Fills plus the taker side stand in for the book: a taker
buy at p means an ask sat at p. Quotes that were cancelled without trading can't be seen.

## Scripts

```
python fetch.py         # pull ESPN + Polymarket + Kalshi (resumable, rate-limit tolerant)
python analyze.py       # event study around every scoring play -> analysis/events.csv, curves
python analyze.py --wallets   # Polymarket wallets that repeatedly trade right after scores
python edge_model.py    # edge per contract vs lead time + latency scenarios
python lead_capture.py  # $/game if your order lands L s before the official stamp
python capacity.py      # $/game by stake cap and share of stale liquidity
python compound.py      # all-in $1 compounding (shows why that's misleading)
python plot.py          # charts
```

## Findings (one game, so treat as indicative)

1. **The market moves before the official stamp.** On Kalshi the price starts moving ~3 s before
   ESPN's stamp. It's ~33% of the way there at the stamp, 50% by +0.5 s and 80% by +2 s.
   So the real event is ~2.5–3 s ahead of the stamp, and the fastest traders react within a fraction
   of a second of it. Polymarket looks ~2 s slower only because its timestamps are on-chain.
2. **The official stamp itself is noisy.** Measured against the game clock it jitters by ±1–3 s
   (57% of consecutive plays agree within 1 s).
3. **Edge per $1 contract** at a 2–3 s lead over the stamp, valued at the last same-direction
   taker fill: Kalshi ≈ 3.1–3.2¢ gross, **≈ 1.7–1.9¢ after Kalshi's taker fee**, hit rate ~85%.
4. **Size is the constraint, not edge.** Stale liquidity really taken after scores was worth
   ≈ $18k on Kalshi and ≈ $27k on Polymarket (after fees and 0.5¢ slippage), and Polymarket's total
   was dominated by one play ($22.5k). A handful of Polymarket wallets traded the right side
   within seconds of most scores with almost no wrong-side volume. That's existing competition.
5. **Latency budget for a phone in the arena:** ~0.6 s at baseline (tap ~0.3 s + busy LTE + exchange),
   ~0.2 s optimized (pre-armed button, arena Wi-Fi, relay server next to the exchange). The extra
   ~0.4 s adds ≈ +10–15% $/game on Kalshi; calling makes from ball flight with computer vision adds
   a further ~3–4%, ignoring wrong calls.
6. **All-in compounding of $1 is misleading.** It's driven by a few cheap-side trades: drop the best 5
   of 82 and $1 → $0.60.

Charts: `data/lal-sas-2026-11-27/analysis/incorporation.png`, `example_play.png`.

Caveats: one close game; "settled price" is the median fill 20–60 s after each score; fills show
only the liquidity that traded; Polymarket's fee rate is an assumption (`FEE_POLY_RATE`);
NBA ticket terms prohibit transmitting game data from the arena.
