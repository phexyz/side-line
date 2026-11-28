# side-line

Trade NBA game-winner markets on Kalshi from **inside the arena**. You see a basket about 2.5–3 s before
the official feed, tap one button on your phone, and a relay server next to Kalshi trades it.

**Start here:**
- `docs/ALGORITHM.md`: the final algorithm, expected performance and evidence
- `docs/DEPLOYMENT_PLAN.md`: staged rollout with go/no-go gates and a game-day checklist
- `app/README.md`: run the app (replay / paper / live)

> ⚠️ NBA ticket terms and arena codes forbid transmitting game data; Kalshi bars trading on MNPI and
> shares integrity data with the NBA; sports contracts are geo-restricted. See
> `docs/deployment_research.md` §5. Not legal advice. The software defaults to replay/paper.

## What's here

| path | what |
|---|---|
| `app/` | **The trading software.** FastAPI relay (Kalshi V2 orders, Ed25519/RSA auth, risk limits, kill switches, JSONL logs), a one-handed phone PWA, replay/paper/live modes, Docker/systemd/Caddy deploy files, 63 tests, Playwright end-to-end checks |
| `sim/` | Closed-loop simulator (simulated you + Kalshi tape exchange + placebos), the evaluation harness, the multi-agent improvement loop's variants, and calibration from real logs |
| `model/` | Real-time fair-value model, calibrated on 90 games of Kalshi prices (leave-one-out correlation 0.91 with realized jumps) |
| `backtest/` | Original event-driven backtester, parameter sweep and adversarial review (`REVIEW.md`) |
| `data/` | ESPN play-by-play, Kalshi fills (~120k) and Polymarket fills for 5 games from 2026-11-27 |
| `docs/` | Kalshi API spec, deployment/latency/legal research, verified facts, algorithm, deployment plan |
| `fetch.py`, `analyze.py`, … | Original edge study (Polymarket vs Kalshi timing, latency budget, capacity) |

## Quick start

```bash
pip install -r app/requirements.txt numpy matplotlib
python -m app.server.main                 # replay mode: open the printed URL on your phone and rehearse
python -m app.server.rehearse             # deployed code on all recorded games (≈ $440/game EV, perfect tapper)
python -m sim.evaluate --strict           # conservative simulator referee
python -m pytest app/tests                # 63 tests
```

## Headline findings

- **The edge is real but modest.** Plan on roughly $100–300 per game at $1k per tap. The conservative
  simulator says about $80–110, the full app replay with a perfect tapper about $440. Always tapping the
  wrong team loses about $1,500/game.
- **What earns:**
  - a short resting bid right after the instant buy, which catches slow sellers still trading on the old score;
  - a merged maker exit that's re-priced every second;
  - **never paying taker fees to exit.**
- **What doesn't matter:** language or server speed (the server decides in 0.2 ms). Your thumb and the
  network are almost all of the latency.
- **Biggest unknowns:** your real fill share against other fast bots, and your real lead time. Measure
  both in paper mode with `sim/calibrate_from_logs.py` before risking money.
