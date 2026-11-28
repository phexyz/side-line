# Deployment plan

Go from this repo to live trading in 5 stages. **Do not skip stages.** Each stage has a go/no-go gate,
and the simulator stays the referee throughout. Details and sources are in `docs/deployment_research.md`.

## Before anything: legal and account

- [ ] Read `app/README.md` (top warning) and `docs/deployment_research.md` §5. NBA ticket terms and arena
      codes forbid transmitting game data. Kalshi bars trading on MNPI and has an abusive-trading
      catch-all. Kalshi shares integrity data with the NBA. Consult a lawyer before scaling.
- [ ] Trade only from a state where Kalshi sports contracts are allowed. MI, NV and WA are currently
      blocked; check kalshi.com/regulatory on game day. Never use the relay to mask your location.
- [ ] **Rotate the API key that was shared in chat.** Create a new Ed25519 key with scopes
      `read` + `write::trade` only (no transfer). Keep the PEM file only on the relay server.

## Stage 0: rehearse locally (today, free)

```bash
pip install -r app/requirements.txt
python -m app.server.main             # replay mode; open the printed URL on your phone
python -m app.server.rehearse         # headless: deployed code on all 5 recorded games
python -m sim.evaluate --strict       # simulator referee (placebos must be negative)
python -m pytest app/tests            # 63 tests
```

Practise on the replay cues until your **cue→tap reaction median is below 0.4 s**. The app shows it on
every tap.

## Stage 1: relay server (≈ $26/month)

1. Launch an AWS **c7g.medium in us-east-2 (Ohio)**. Keep an Elastic IP and open only port 443.
2. Probe all 3 availability zones and keep the fastest:
   `python3 tools/latency_probe.py -n 50 --hosts external-api.kalshi.com api.elections.kalshi.com`.
3. Deploy with `docker build -f app/Dockerfile -t courtside-relay .`, or use the systemd unit in
   `app/deploy/`. Put Caddy (`app/deploy/Caddyfile`) in front for HTTPS: wss and the Wake Lock API need TLS.
4. Copy `app/deploy/relay.env.example` and set `APP_TOKEN`. No Kalshi keys yet.
5. Run chrony against Amazon Time Sync (169.254.169.123) so the latency logs are trustworthy.

## Stage 2: Kalshi demo exchange (integration, fake money)

- Set `MODE=live LIVE_TRADING=1 KALSHI_ENV=demo` with **demo** keys (separate from prod) on demo-api.kalshi.co.
- Verify each of these:
  - IOC entries
  - the resting bid post, cancel and expiry
  - merged exit post and re-price
  - UNDO (reduce-only)
  - FLATTEN and KILL
  - `fill_count` parsing and the WebSocket `fill` feed
- Check that no order is ever placed after KILL. Note: Kalshi's cancel-all also cancels orders placed
  during the following minute, so wait 60 s before re-arming after a kill.
- **Gate:** every path works and no orphaned resting orders remain after a session (`GET /portfolio/orders`).

## Stage 3: paper in the arena (3 games, no money)

- `MODE=paper`. The relay reads the live Kalshi book and simulates fills.
- Before tip-off and again at the end of Q1, test venue Wi-Fi, 5G and LTE. Pick the lowest p95 RTT;
  the app's top-right readout shows it (green < 80 ms).
- Tap every made field goal.
- After each game, run:
  - `python -m app.server.summarize`
  - `python -m sim.calibrate_from_logs <log.jsonl> <game>` (fetch the game's tape first with
    `python fetch.py <game>`, after adding it to `GAMES` in `fetch.py`)
- That tells you your **real lead** (tap time vs ESPN stamp and vs the first market reaction), your
  miss/error rate, and the book you would have hit.
- Feed those into `sim/human.py` (`HumanProfile`) and re-run `python -m sim.evaluate --strict`.
- **Gate:** median lead over the first market reaction ≥ +0.3 s, AND strict-sim EV with *your* measured
  profile > $0, AND simulated paper P&L > 1¢/contract net.

## Stage 4: live, tiny (games 4–6)

- `MODE=live KALSHI_ENV=prod LIVE_TRADING=1` with your new key.
- Edit the `risk` section in `app/server/strategy_params.json`:
  - `max_usd_per_play` 25
  - `max_open_exposure_usd` 75
  - `max_daily_loss_usd` 100
- Measure the real **fill share**: your IOC and resting-bid fills compared with what the replay would
  have given. Also check for any **exchange-side delay**: order `ts_ms` minus tap time, against the
  WebSocket trade timestamps.
- **Gate:** realized net edge per contract is within 30% of the simulator's prediction for your measured
  profile and share, and there is no hidden delay.

## Stage 5: scale

- Double the size caps every 3 games while realized edge stays within 30% of the simulator's prediction:
  $25 → $50 → $100 → $250 → $500 → $1,000 per tap.
- Keep the daily stop at 2× the per-game loss limit.
- Kalshi's position accountability level is $25k per market. Stay below it.
- Re-run the improvement loop as you collect your own games: add each recorded game to the train or
  valid sets in `sim/evaluate.py`.
- Only after 10+ live games with a stable edge, consider `strategy_params.champion.json` (3× Q4/OT sizing).

## Game-day checklist (T−90 → final buzzer)

1. Relay healthy: `relayctl status`, chrony in sync, and the latency probe < 15 ms warm.
2. Check the jurisdiction (kalshi.com/regulatory). Make sure the game is on the allowed list.
3. Phone setup:
   - charged, plus a battery pack
   - Auto-Lock off, Low Power Mode off
   - Guided Access on, Wi-Fi Assist off
   - earbud in for the audio tick
4. Open the app, select the game, check the network (green RTT). Have a second phone or eSIM ready, disarmed.
5. ARM at tip-off. Tap made field goals only (FTs are off). Use UNDO immediately on any wrong tap.
6. KILL if anything looks wrong: stale book, red RTT, repeated rejects. FLATTEN at the end if anything
   is still held, or let it settle.
7. Afterwards:
   - `python -m app.server.summarize`
   - reconcile against `/portfolio/fills` and `/portfolio/settlements`
   - run `sim.calibrate_from_logs`
   - log the game for the simulator.
