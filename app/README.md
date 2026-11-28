# Courtside relay: phone tap → Kalshi order

You sit in the arena. When a basket drops, you tap **HOME +2 / +3** or **AWAY +2 / +3** on your phone.
A relay server sitting next to Kalshi (AWS us-east-2) then:

1. turns the tap into a pre-built **immediate-or-cancel limit order** on that game's `KXNBAGAME` market,
2. posts a passive maker exit,
3. holds whatever doesn't exit.

It runs in three modes:

- **replay** (default): rehearse against a recorded game.
- **paper**: live Kalshi data, simulated fills. Nothing is ever sent.
- **live**: real orders. This is gated four separate ways (see Modes).

> **Read before using real money.**
> - NBA ticket terms and arena codes of conduct (e.g. Frost Bank Center) forbid transmitting or collecting game data for commercial or gambling purposes. Breaking them can mean ejection, losing your tickets, a ban, and trespass charges if you go back.
> - Kalshi's KXNBAGAME rules bar trading on material non-public information, and its rulebook has an abusive-trading catch-all. Whether courtsiding falls under these is **unsettled**.
> - Kalshi shares integrity data with the NBA. A pattern of orders landing 1–3 s before the feed is easy to detect, and the most likely result is an account ban or fine.
> - Kalshi sports contracts are geo-restricted in some states (MI, NV, WA and others). Trade only where it is allowed, as yourself. **Never** use the Ohio relay to hide your location.
> - See `docs/deployment_research.md` §legal and `docs/kalshi_api_spec.md` §9. This is not legal advice.
> - The software defaults to replay/paper and never handles your Kalshi key on the phone.

---

## 1. Quick start (replay rehearsal, no keys, no network)

```bash
pip install -r app/requirements.txt
python -m app.server.main                  # MODE=replay by default; prints the phone URL with a token
# or: APP_TOKEN=pick-a-secret uvicorn app.server.main:app --host 0.0.0.0 --port 8000 --no-access-log
```

1. Open `http://<laptop-ip>:8000/?token=<token>` on your phone, on the same Wi-Fi. The token is saved on the phone and then removed from the URL.
2. Tap **⚙ / game chip** to pick a recorded game (5 from 2026-11-27), a start point (Q1…Q4, Q4 3:00) and a speed.
3. Tap **ARM**.
4. Each real basket from the recording shows up as a coloured **cue banner** at the moment the ball dropped (ESPN stamp − 2.75 s). Tap the matching button as fast as you can. The status line shows:
   - what filled, at what price, and your fair value,
   - your tap→ack latency,
   - your **reaction time** to the cue.

Wake Lock (keeping the screen awake) needs HTTPS. Over plain-http LAN it is skipped, so set Auto-Lock to Never while rehearsing.

Headless check of the whole app stack on every recorded game: a scripted tapper hits every basket `--reaction` seconds after it happens.

```bash
python -m app.server.rehearse                        # all games, 0.3 s reaction
python -m app.server.rehearse --reaction 0.6         # baseline phone latency
python -m app.server.rehearse --wrong-team           # placebo: must lose money
```

Each scenario runs the full app stack over the 5 recorded games with default params. Two numbers per game: **EV** marks every fill at the mid 30 s later, which removes open-inventory luck. **Settled** is P&L at the final result.

| scenario | strict tape matching (default): EV / settled | lenient (original sim): EV / settled |
|---|---|---|
| perfect tapper, 0.3 s after the basket | **+$172** / −$20 | +$301 / +$818 |
| 0.6 s | +$161 / −$154 | – |
| 1.0 s | +$211 / −$131 | – |
| 0.3 s, only 25% of each stale quote is ours | +$71 / −$48 | – |
| placebo: wrong team every time | **−$361** / −$506 | −$424 / −$1,050 |

How to read this:

- **Strict mode** (`REPLAY_STRICT=1`, the default) is the conservative matcher from the simulator review. It ignores quotes that were provably posted after you arrived, and resting exits fill only on trade-through prints.
- Under strict mode the per-game **edge is about $70–210**. Settled results swing **±$1.5k/game** on open inventory: LAL@SAS +$1.5k, DAL@PHX −$1.1k.
- The lenient model reproduces the backtest's ~$300 EV and luckier settlements.
- All five games were close. Latency barely matters here, because the timing anchor is the ESPN stamp minus 2.75 s.
- Live, the result depends on beating the fastest bots. The **plan-of-record** is the strict EV of roughly **$100–200/game at $1k/tap**. Run 3 paper games to measure your real lead time and fill share before sizing up (see `backtest/README.md` and `sim/`).

## 2. Using the phone

```
 [ LAL @ SAS ▾ ]  REPLAY  ●  ⚙
 bid/ask 64/65 | Q4 5:12 | LAL 88-90 SAS
 position 520 SAS | P&L $+41 · fee $8 | 38ms · 212ms
 ┌──────────┬──────────┬───────┐
 │ SAS  +2  │ SAS  +3  │SAS FT │   ← home row  (hint: ≤limit→fair ×contracts)
 ├──────────┼──────────┼───────┤
 │ LAL  +2  │ LAL  +3  │LAL FT │   ← away row
 ├────┬─────┴──┬───────┴┬──────┤
 │ARM │ UNDO   │FLATTEN │ KILL │   (FLATTEN / KILL: hold 0.6 s)
 └────┴────────┴────────┴──────┘
```

- **Buttons fire on touch-down**, not on release, which saves 50–120 ms.
  - A tap is never queued. If the socket is down you get a red flash and the tap is dropped.
  - Double taps within 1 s are ignored.
  - Every tap carries a unique `seq`, which becomes the Kalshi `client_order_id`, so a retry can never place a second order.
- Each button shows a live preview: the most it will pay, the fair value after the basket, and the contract count. When the button won't trade it shows why instead: `move too small`, `ft disabled`, `no edge`, `disarmed`, ….
- **UNDO** reverses your latest play (a wrong team, or a basket waved off). It cancels that play's exit and sends an IOC reduce-only order for whatever hasn't already netted out. Use it as soon as you realise. A wrong tap costs about 2c per contract.
- **FLATTEN** (hold) closes the whole position with an IOC reduce-only order. **KILL** (hold):
  1. disarms,
  2. cancels every resting order,
  3. blocks new entries until you reset it in ⚙.
- Feedback:
  - Flash colours: green = filled, amber = sent with no fill or skipped, red = error or offline.
  - Audio tick: high pitch = home, low = away.
  - Vibration on Android. iOS has no vibrate API, so the page uses the iOS 18 switch-haptic trick.
- ⚙ menu: per-tap $ cap (never above the server max), game-clock override (if ESPN is down), cue toggle, kill reset, session summary.
- Free-throw buttons exist but are **off by default** (`trade_ft=false`). Free-throw jump size is unpredictable and the expected edge is about the size of the fee.
- **And-one:** tap +2 at the basket. Skip the FT.

## 3. The algorithm (what a tap does)

All parameters live in `app/server/strategy_params.json`. To override them, set `STRATEGY_PARAMS=/path.json`.

| step | rule | source |
|---|---|---|
| pre-event price | Home-YES quote at *(tap time − 0.25 s)*, from a quote history buffer. This takes the price before fast bots move it. | timing study: Kalshi moves from about stamp−1.5 s to stamp+2 s |
| fair value | `model/fair_value.expected_price_after(mid_pre, scorer, pts, period, clock)`. It inverts the price to z and jumps by `eff_points/D(T)` (2 → 1.67, 3 → 2.61 pts, late-game factor 0.79). | 90-game calibration. Validation corr 0.91, MAE 1.6c (`model/README.md`) |
| filters | Skip FTs. Skip when mid_pre is outside [0.05, 0.95]. Skip when the expected move is < 4c (`min_move`). Skip when ESPN says the game isn't live. | sim champion (`sim/evaluate.py`) |
| limit | `floor_cent(min(ask_pre + 0.3·move, fair − taker_fee − 2c, 0.96))`, and never below ask_pre | sim champion; same decision rule as `sim/strategy_ref.py` |
| size | `min($ cap, room under the 2,000-contract net inventory cap)`, keeping count·limit + fee ≤ budget | backtest: an inventory cap is the key risk control |
| order | **One IOC limit buy** on the **home ticker**. Home scored → `bid` at L. Away scored → `ask` at 1−L, i.e. buy home NO. STP = `maker` (cancels our own resting exit rather than our entry). | V2 API (`docs/kalshi_api_spec.md`) |
| exit | Post-only GTC maker sell at `vwap + 1.0·(fair − vwap)`, with `cancel_order_on_pause` and an expiry. Cancel after H = 30 s and **hold** the rest. The next tap for the other team nets it for free, because YES + NO in one market pays $1. The remainder settles. | backtest: every taker exit loses on average; `maker_hold` wins |

`exit: "maker_taker"` gives the "fall back to a taker exit after H seconds" behaviour. It's built in but **not** the default, because the research shows the taker exit fee (~1.75c at 50c) plus the spread eats the edge. `buy_max_cost` no longer exists in the V2 order API. The price cap *is* the IOC limit, so the worst-case cost is count × limit + fee.

Fees modelled (`GET /series/KXNBAGAME` → `quadratic_with_maker_fees`):

- taker: ceil_cent(0.07·C·P·(1−P)) per order
- maker: ceil_cent(0.0175·C·P·(1−P)) per fill

## 4. Risk limits (server-enforced; the phone can lower but never raise them)

| limit | default | effect |
|---|---|---|
| `max_usd_per_play` | $1,000 | budget per tap; the phone cap can be lower |
| `max_open_exposure_usd` | $3,000 | marked value of the open position. Entries that reduce it are always allowed |
| `inv_cap` (strategy) | 2,000 contracts | net open position |
| `max_daily_loss_usd` | $1,500 | marked session P&L at this level → **KILL** |
| `max_consecutive_losses` | 3 | 3 plays in a row losing, each marked 30 s after entry → disarm |
| `dedupe_s` / `stale_s` | 1.0 s / 1.5 s | double-tap guard (per team: HOME2 then HOME3 inside 1 s is dropped) / reject taps older than 1.5 s (phone clock offset is estimated from heartbeats) |
| `hb_timeout_s` | 2.0 s | no heartbeat → disarm |
| `book_stale_s` | 2.0 s | stale book → no entries |
| `max_orders_per_s` | 5 | client-side rate guard, plus a mirror of Kalshi's write token bucket |

Pilot sizes: start at **1–5 contracts per play**, then $100/play, then $250–1,000. Set `max_usd_per_play` in a custom params file, and double the caps only every 3 games while realized edge stays within 30% of the backtest. Kalshi's position accountability level is $25k per strike.

## 5. Modes and environment variables

| var | default | meaning |
|---|---|---|
| `MODE` | `replay` | `replay` / `paper` / `live` |
| `APP_TOKEN` | random per run (printed) | phone shared secret (`?token=` once, or `X-App-Token` header) |
| `KALSHI_ENV` | `prod` (read-only data) | `prod` (`api.elections.kalshi.com`), `prod-direct` (`external-api.kalshi.com`, use from the relay box), `demo` (`demo-api.kalshi.co`) |
| `KALSHI_KEY_ID`, `KALSHI_PRIVATE_KEY_PATH` | unset | your API key id and PEM path (Ed25519 or RSA). `KALSHI_API_KEY_ID` is also accepted. Read at runtime only |
| `LIVE_TRADING` | unset | must be `1` for live |
| `STRATEGY_PARAMS` | `app/server/strategy_params.json` | strategy + risk JSON |
| `LOG_DIR` / `DATA_DIR` | `app/logs` / `data` | JSONL logs / recorded games |
| `REPLAY_GAME`, `REPLAY_START`, `REPLAY_SPEED`, `REPLAY_SHARE`, `REPLAY_STRICT`, `STAMP_LAG` | lal-sas, Q4, 1, 0.5, 1, 2.75 | replay settings (strict = conservative tape matching) |
| `PAPER_SHARE`, `POLL_HZ` | 0.5, 4 | paper fill share / REST book poll rate (when no keys) |
| `HOST`, `PORT` | 0.0.0.0, 8000 | bind address |

**Replay** matches orders against the recorded fill tape.

- An IOC takes 50% of each taker fill at or below your limit within 3 s of arrival; those fills prove an ask was resting there. Strict mode skips prints that come after a higher same-direction print, because that quote was posted after you arrived.
- Resting exits fill when later takers trade through your price. Strict mode gives you only `queue` = 50% of each such print.

**Paper**:

- Market data: polls the public order book, or uses the authenticated WebSocket `orderbook_delta` feed if keys are present.
- Game clock: from the ESPN scoreboard.
- Fills are simulated against the live book. In paper mode the REST client has **no signer**, so it physically cannot place an order.

**Live** starts only if all of these hold:

1. `MODE=live`
2. `LIVE_TRADING=1`
3. `KALSHI_ENV` is set explicitly, and it matches the host (demo keys only work on demo)
4. both key variables point to a readable PEM

Otherwise the server refuses to start. Orders go to `POST /trade-api/v2/portfolio/events/orders`; V1 writes return 410. The WebSocket `fill` channel and `GET /portfolio/fills` keep the ledger in sync, deduplicated by `trade_id`. Failed or timed-out sends are never retried blind; they are reconciled from fills instead.

## 6. Deploy (game night)

**Where:** AWS **us-east-2 (Ohio)**, `c7g.medium` (~$0.036/h). Use an Elastic IP and open only 443 (plus 80 for ACME). Kalshi's origin appears to be in us-east-2, measured at about 12 ms past the Chicago CDN edge. Probe all three AZs before you pick one:

```bash
python3 tools/latency_probe.py -n 50 --hosts external-api.kalshi.com api.elections.kalshi.com
```

Keep the lowest warm, uncached median, and run chrony against 169.254.169.123.

**Docker:**

```bash
docker build -f app/Dockerfile -t courtside-relay .            # from the repo root
sudo install -m 600 app/deploy/relay.env.example /etc/courtside/relay.env   # then edit it
docker run -d --name relay --restart unless-stopped -p 127.0.0.1:8000:8000 \
  --env-file /etc/courtside/relay.env -e HOST=0.0.0.0 \
  -v /etc/courtside/kalshi.pem:/run/secrets/kalshi.pem:ro -e KALSHI_PRIVATE_KEY_PATH=/run/secrets/kalshi.pem \
  -v /var/log/courtside:/srv/logs courtside-relay
```

**systemd (no Docker):**

```bash
sudo useradd --system relay && sudo git clone <repo> /opt/side-line && cd /opt/side-line
python3 -m venv .venv && .venv/bin/pip install -r app/requirements.txt && mkdir -p app/logs && sudo chown relay app/logs
sudo cp app/deploy/courtside-relay.service /etc/systemd/system/ && sudo systemctl enable --now courtside-relay
```

**HTTPS** is required for Wake Lock and reliable `wss://`. Install Caddy and copy `app/deploy/Caddyfile`, with your DNS name pointing at the Elastic IP. The phone URL is `https://relay.example.com/?token=…`. Add it to the home screen as a PWA and pin it with Guided Access.

**Server-side controls:** `app/deploy/relayctl kill | kill-flatten | disarm | flatten | state | summary`.

## 7. Pre-game checklist

1. **Jurisdiction:** Kalshi sports are allowed in the arena's state today (check kalshi.com/regulatory). Not MI, NV or WA.
2. **Relay:** run `relayctl state` and confirm the mode. The red **LIVE** badge on the phone only appears in live mode. In paper or live mode, check that `lat.kalshi_rtt_ms` is under 15 ms from Ohio.
3. Kalshi key scope is **read + write::trade only**. The PEM is chmod 600. Balance covers the caps.
4. The params file has today's caps. For pilot games, use 1–5 contracts and a $300 per-game max loss.
5. Select the game. Book bid/ask match kalshi.com. The clock shows `espn`, not `fallback`.
6. **Network:** during warm-ups, test 5G, LTE-only and venue Wi-Fi (finish any captive portal first). Keep whichever gives the lowest heartbeat RTT p95 (the dot is green under 80 ms). Turn Wi-Fi Assist off. Keep a second phone on another carrier connected but disarmed.
7. Phone setup:
   - Auto-Lock Never, Low Power Mode off, brightness up.
   - Guided Access on, notifications silenced.
   - Earbud in for the audio tick.
8. Rehearse 2 minutes in replay (Q4, 1×). Your median reaction should be under 350 ms.
9. **ARM** at tip-off. **DISARM** at every review, timeout or injury stoppage. If anything looks wrong: **KILL**.
10. **Post-game:**
    1. Run `python -m app.server.summarize` (latest log) or `--json`.
    2. Reconcile against `/portfolio/fills` and `/portfolio/settlements`.
    3. Compare realized edge per contract and lead time with the backtest. Go/no-go rule for live: median lead ≥ 2 s before the ESPN stamp and simulated net > 1c/contract over 3 paper games.

## 8. Logs and analysis

Each run writes `app/logs/<mode>-<timestamp>.jsonl`. It contains:

- one line per `press` (phone time, server receive, clock offset, pre-event and current quote, game clock),
- `decision`, `order_send` (exact V2 body), `order_ack` (ack ms, Kalshi `ts_ms`),
- `fill`, `exit_post`, `exit_cancel`, `undo`, `flatten`, `play_eval`, `trip`, `kill`, `cue`,
- a `mark` line every 10 s.

`python -m app.server.summarize [log]` prints:

- P&L, both marked and per settlement outcome,
- fees and skip reasons,
- latency distributions,
- a per-play table.

`GET /api/summary` returns the same as JSON.

## 9. Code map

| file | role |
|---|---|
| `server/main.py` | FastAPI app, phone WebSocket protocol, HTTP API, token auth |
| `server/engine.py` | press → risk → decide → order → exit; timers, trips, state broadcast, heartbeats / clock-offset |
| `server/strategy.py` | **pure** decision function (`decide`, `compute_limit`, `exit_target`, `flatten_limit`) |
| `server/fairvalue.py` | imports the calibrated `model/fair_value.py` (single source of truth) |
| `server/orders.py` | V2 order bodies and pre-built templates (entry / exit / flatten) |
| `server/kalshi_auth.py` | RSA-PSS and Ed25519 request signing |
| `server/kalshi_client.py` | async REST (warm HTTP/2, 429 backoff, write token bucket), WebSocket, market discovery |
| `server/brokers.py` | `SimBroker` (replay/paper) and `LiveBroker` (real orders) |
| `server/replay.py`, `server/paper.py`, `server/book.py` | tape matcher, live-book fill simulator, order book + quote history |
| `server/feeds.py` | REST book poller, WS book handler, ESPN scoreboard clock |
| `server/risk.py`, `server/ledger.py` | risk gates and kill switch; signed home-YES position and P&L |
| `server/rehearse.py`, `server/summarize.py` | headless end-to-end replay; post-game report |
| `web/` | single-page phone UI (no build step) |
| `tests/` | `python -m pytest app/tests` (auth vectors, order bodies, fees, strategy, risk, replay, paper, engine, server) |
| `scripts/e2e_ui.js` | Playwright phone-UI end-to-end run (iPhone 13) against a replay server; writes `screenshots/` |
| `scripts/bench_latency.py` | server-side press → order-ready latency (sim, live Ed25519, live RSA; mocked transport) |
| `VERIFY.md` | latest verification report: what was tested, results, fixes, open issues |

## 10. Known limitations

- Fill realism: replay and paper infer liquidity from the tape or the visible book. In reality the fastest bots cancel stale quotes, and your edge is the share you get *before* they do. Measure your real lead time and fill rate on tiny live orders before you scale.
- Fair value needs the game clock. If ESPN is unavailable and you set no override, the model falls back conservatively to the Q1 jump sizes (smaller limits) and flags `fallback` on the screen.
- The resting exit is not `reduce_only`, because Kalshi only allows that on IOC orders. The engine cancels older exits whenever a new play fills.
- Kalshi may add a sports order delay at any time (a CFTC filing for one exists). Compare the order-ack `ts_ms` against WebSocket trade times every game.
