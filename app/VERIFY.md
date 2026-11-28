# App verification (2026-11-28)

What was checked end to end, what it showed, what was fixed and what is still open. No real order was
sent, no credentials were used, and nothing here talks to Kalshi's order endpoints. Kalshi's behaviour
was imitated with httpx `MockTransport` stand-ins.

## 1. Unit and integration tests

`pip install -r app/requirements.txt && python -m pytest app/tests` gives **54 passed** (51 before this
pass, plus 3 new tests and several new assertions in existing ones).

New or extended tests:
- `test_server.py::test_malformed_ws_message_keeps_socket`: sends non-JSON, a JSON list, and a
  `set_clock` with bad fields. The socket survives, the phone gets a toast, and ARM still works afterwards.
- `test_server.py::test_no_secrets_reach_phone`: with `KALSHI_KEY_ID` and `KALSHI_PRIVATE_KEY_PATH` set,
  neither value nor the APP_TOKEN appears in `/api/health`, `/api/state`, `/`, `/static/app.js`, the WS
  `hello`/`state` messages, or the JSONL log.
- `test_engine.py::test_live_undo_waits_for_async_fills`: the LiveBroker runs against a mock Kalshi whose
  fills endpoint takes 150 ms. The entry ack comes back before the fills arrive, and an instant UNDO still
  reverses all 50 contracts with a `reduce_only` IOC.
- `test_engine.py::test_live_broker_sends_signed_v2_order`: updated. The fills GET no longer happens
  inside `entry()`, and the fills mapping is still checked once they arrive.
- `test_risk.py`: HOME2 then HOME3 within 1 s is now a `double_tap`.
- `test_orders.py`: the flatten body uses `self_trade_prevention_type: maker`.

Headless rehearsal (`python -m app.server.rehearse`, strict matching, 0.3 s reaction): EV marked at 30 s
is **+$172.49/game** over 5 games and mean settled P&L is −$19.81. This is unchanged by the fixes and
matches the build report.

## 2. Phone UI end to end (Playwright, iPhone 13 emulation)

Script: `app/scripts/e2e_ui.js`. It drives headless Chromium with Playwright `devices['iPhone 13']`
(390×664 CSS px, deviceScaleFactor 3, touch, mobile UA) against `python -m app.server.main` in replay
mode. Every tap is a real touch `tap()`. FLATTEN and KILL are held for 0.8 s through pointer events.
All WebSocket frames are captured to `app/screenshots/e2e_frames.json`.

How to run it:
```
APP_TOKEN=t PORT=8765 python -m app.server.main &
NODE_PATH=/opt/node-tools/node_modules node app/scripts/e2e_ui.js http://localhost:8765 t app/screenshots
```

**Result: 25/25 checks passed.** The final run, with the server JSONL cross-checked:

| step | what happened | verified |
|---|---|---|
| auth | `/api/state?token=nope` returns 401. The `?token=` is moved to localStorage and removed from the address bar | yes |
| select | Game dialog → LAL @ SAS with custom start `Q4@7:10` (new field, see fixes) → `KXNBAGAME-26NOV27LALSAS-SAS` | yes |
| disarmed | AWAY3 before ARM is skipped with `disarmed` | yes |
| **Grimes 3 (Q4 7:03, AWAY +3)** | The cue banner shows; AWAY3 is tapped 250 ms later. Decision: mid_pre 0.855, buy LAL (= home NO) ask_pre 0.15, fair 0.233, move 8.8c, **limit 0.17**, count 2000 (inventory cap; worst case $359.76 ≤ $1,000 budget). Wire body: `{"ticker":"KXNBAGAME-26NOV27LALSAS-SAS","side":"ask","count":"2000.00","price":"0.83","time_in_force":"immediate_or_cancel","self_trade_prevention_type":"maker","client_order_id":"cs-…-e…"}`. ask at 0.83 = sell SAS YES ≥ 0.83 = buy NO ≤ 0.17, so the correct side. **Filled 82 @ 0.15 ≤ 0.17** | yes |
| double tap | A 2nd AWAY3 tap 120 ms later gives `double_tap`. A 3rd tap on **AWAY2** 120 ms after that also gives `double_tap` (per-team dedupe, new). The UI keeps showing the fill line | yes |
| exit managed | Resting exit posted: sell NO at 0.24 = `{"side":"bid","price":"0.76","time_in_force":"good_till_canceled","post_only":true,"cancel_order_on_pause":true,"expiration_time":…}` | yes |
| UNDO | Cancels the exit (`remaining 82`), then IOC `reduce_only` bid 82 @ ≤ 0.91, filled at 0.87. Position is flat and open_exits is 0 | yes |
| Doncic 2 (Q4 6:29, AWAY +2) | Limit 0.26, fair 0.308. **Filled 1741 @ 0.2494** over 9 lots, taker fee $22.82. Exit rests at 0.31; 1677 contracts fill as maker in about 5 s. After H = 30 s the remaining 64 are cancelled (`timeout`) and held (maker_hold). P&L shown +$75 | yes |
| KILL (hold) | `risk.killed`. A HOME2 tap gives `killed:phone`. ARM is refused while killed | yes |
| FLATTEN (hold) | IOC reduce-only closes the 64 held. Position 0 | yes |
| reset + summary | Settings → reset kill switch (confirm dialog accepted) → session summary JSON. `/api/summary` reports p&l, presses, fills, and latency | yes |

The `/api/summary` totals in the last check (presses 18, P&L $214) cover the whole server session, which
spanned three e2e runs on one server. Re-selecting a game resets the ledger but not the session log.

### Screenshots (`app/screenshots/`, 1170×1992 = iPhone 13 at DPR 3)
1. `01_loaded.png`: first load, replay auto-selected, disarmed (buttons dimmed).
2. `02_game_picker.png`: game dialog with the 5 recorded games, start segments, custom start `Q4@7:10`.
3. `03_armed.png`: ARMED; buttons show live `≤limit→fair ×count` hints.
4. `04_away3_filled.png`: Grimes cue banner, "AWAY3 FILLED 82 @ 15c (≤17, fair 23)", position 82 LAL.
5. `05_after_undo.png`: flat after UNDO.
6. `06_away2_filled.png`: Doncic cue, 1741 filled @ 25c.
7. `07_after_exit_window.png`: 30 s later; most of it exited as maker, 64 LAL held, P&L +$75.
8. `08_killed.png`: KILLED state, all buttons dimmed, "killed: phone (reset first)".
9. `09_flattened.png`: after FLATTEN.
10. `10_summary.png`: settings dialog with the session summary.

## 3. Kalshi client review against docs/kalshi_api_spec.md

| item | spec | code | verdict |
|---|---|---|---|
| order endpoint | `POST /trade-api/v2/portfolio/events/orders` (V1 returns 410) | `KalshiREST.create_order` | OK |
| auth headers | `KALSHI-ACCESS-KEY`, `-TIMESTAMP` (ms), `-SIGNATURE` = b64(sign(ts+METHOD+path)); path includes `/trade-api/v2`, no query | `kalshi_auth.py`; prefix taken from the base URL; query stripped (`canonical_path`) | OK; Ed25519 KAT and RSA-PSS (MGF1-SHA256, salt = digest) tests pass |
| WS auth | same headers on the upgrade, signing `GET /trade-api/ws/v2` | `KalshiWS.run` | OK |
| body fields | `ticker, side bid/ask, count "N.NN", price "0.NN", time_in_force, self_trade_prevention_type, client_order_id`; optional `post_only, reduce_only (IOC only), cancel_order_on_pause, expiration_time (GTC only)` | `orders.OrderTemplate.body` | OK; no V1 fields (`action`, `yes_price`, `buy_max_cost`, `count_fp`) |
| price units | dollar string on a 1c grid, 0.01–0.99, YES-book price | `fmt_price`; NO-side prices converted to 1−p | OK, checked on the wire above |
| side mapping | bid = buy YES, ask = sell YES (= buy NO) | `orders.yes_book` | OK |
| client_order_id | ≤64 chars `[A-Za-z0-9_-:+=/]` | `make_coid` validates | OK |
| cancel | `DELETE /portfolio/events/orders/{id}?market_ticker=` | `cancel_order` | OK |
| cancel all | `DELETE /portfolio/events/orders` (204) | `cancel_all` | OK; see open issue 3 |
| create response | `{order_id, client_order_id, fill_count, remaining_count, ts_ms}`; 201 = accepted, not filled | `LiveBroker._send` reads `fill_count` and never retries on an exception (marks the order for reconcile) | OK |
| fills | `fill` WS / `GET /portfolio/fills`: `trade_id, order_id, book_side, yes_price_dollars, count_fp, fee_cost, is_taker, ts_ms` | `LiveBroker.to_fill`; ledger dedupes by `trade_id` | OK |
| book | YES and NO bids, ascending; best ask = 1 − best NO bid | `book.OrderBook` | OK |
| fees | taker ceil(0.07·C·P·(1−P)), maker ceil(0.0175·C·P·(1−P)) | `pricing.py` | OK (conservative) |
| rate limit | write bucket 100 tok/s on Basic, create 10, cancel 2 | client-side `TokenBucket`; GET-only 429 backoff, never on order writes | OK |

**Live mode gating.** I built the Engine with each gate removed in turn:

| missing gate | result |
|---|---|
| none (all gates set, demo env, test key) | live_ok=True |
| `LIVE_TRADING` unset, or `=0` | REFUSED |
| `KALSHI_ENV` unset | REFUSED |
| key id unset | REFUSED |
| key path unset | REFUSED |
| PEM file missing | REFUSED |
| `KALSHI_ENV=demo` with a prod REST host | REFUSED |
| `MODE=paper` with keys present | paper; the REST client has no signer and `create_order` raises PermissionError |

The `LiveBroker` is only constructed when `mode == "live"`, and the Engine raises before that unless
`live_check()` passes.

**Secrets.** I grepped `app/` for hard-coded keys, PEM blocks or tokens and found none.
`relay.env.example` holds placeholders only. Key material is read only from `KALSHI_PRIVATE_KEY_PATH`,
and `KalshiSigner.__repr__` hides it. `Settings.public()` (logged and used for state) drops `app_token`,
`key_id` and `key_path`. The phone receives only mode, risk limits, strategy params and market state;
this is enforced by the new test. The uvicorn access log is off. Caddy has no `log` directive, so the
`?token=` on `/ws` is not written to disk.

## 4. Server-side decision latency (press received → order request ready)

Script: `python app/scripts/bench_latency.py . 2000`. It uses the replay engine on LAL@SAS, armed, with
the clock parked 0.35 s after each of the 40 "go" scoring plays. The first 50 iterations are dropped as
warm-up. Measured from `on_fire()` entry with the received timestamp to:
- **sim**: the broker holding the finished V2 body.
- **live**: the fully signed, JSON-serialised httpx request reaching the transport. Nothing was sent;
  a mock transport stands in for the network.

| path | median | p95 | p99 | max |
|---|---|---|---|---|
| replay / paper (SimBroker) | **48 µs** | 99 µs | 128 µs | 286 µs |
| live, Ed25519 key | **184 µs** | 255 µs | 309 µs | 667 µs |
|   (Ed25519 signing alone) | 42 µs | 65 µs | 84 µs | 117 µs |
| live, RSA-2048 key | **562 µs** | 878 µs | 1.06 ms | 2.4 ms |
|   (RSA-PSS signing alone) | 387 µs | 465 µs | 537 µs | 1.0 ms |

Through the real WebSocket in the UI run, server `decide_ms` (receive → decision) was 0.12–0.28 ms and
the local tap → ack was 1–3 ms. The server adds well under 1 ms, which is negligible against the
0.2–0.6 s phone/LTE budget and the ~25–30 ms relay ↔ Kalshi RTT. Use an Ed25519 key; it saves about
0.4 ms per order compared with RSA.

## 5. Bugs fixed in this pass

1. **Live: the entry hot path waited on a fills GET.** `LiveBroker._send` awaited `GET /portfolio/fills`
   inside the engine's entry lock after every filled IOC. That added one more Kalshi round trip, or up to
   1 s + 2 s of 429 backoff, before the next tap could send. The fetch now runs as a background task that
   feeds the fill queue; the WS `fill` channel delivers the same trades, and the ledger dedupes by
   `trade_id`. The ack uses the limit as a conservative VWAP. UNDO in live mode waits up to 0.5 s for
   in-flight fills so an instant UNDO still reverses the whole play. Covered by a test.
2. **Double tap was per button.** HOME2 followed within 1 s by HOME3 (a mis-tap "correction") placed two
   orders and doubled the position. Dedupe is now per team, since one team cannot score twice inside 1 s.
   A tap for the wrong team still goes through UNDO.
3. **One malformed phone message killed the WebSocket.** For example, `set_clock` with a bad field raised
   out of the receive loop. Handler errors are now caught, logged as `bad_msg`, and returned as a toast.
4. **Flatten/UNDO STP was `taker_at_cross`.** If it crossed one of our own resting orders, Kalshi would
   cancel the emergency flatten itself. It is now `maker`, which cancels the resting order and lets the
   flatten execute.
5. **UI fixes:**
   - A deduped double tap overwrote the "FILLED" line; the fill now stays with "· double tap ignored"
     appended.
   - The P&L cell truncated the fee text; the fee moved into the label.
   - The latency label was truncated.
   - The cap input was empty until the cap was set; it now shows the server max.
   - Added a custom replay start field (`Q4@7:10`, `OT`, …) to the game dialog.

## 6. Remaining issues / not verified

1. **Docker image not built.** There is no Docker daemon here. The app was run from the same file layout.
2. **Paper and live were not exercised end to end in this pass.** This sandbox IP gets 429s from Kalshi's
   public endpoints. The build agent's earlier paper smoke test listed 9 events and streamed the book.
   The live path is tested only against mocks built from the OpenAPI spec, not a real account. The first
   real run should be on `KALSHI_ENV=demo` with demo keys. Check that `fill_count` comes back as a string
   and that REST fills carry `trade_id` and `book_side` as the spec says.
3. **Cancel-all side effect.** Per the spec, `DELETE /portfolio/events/orders` "also cancels orders
   placed during the following minute". After KILL, any resting exit posted within 60 s (for example,
   after an immediate reset and re-arm) may be cancelled silently, and the position then just holds. IOC
   UNDO/FLATTEN should be unaffected, but this is unverified. Consider cancelling by order id instead of
   cancel-all, or blocking re-arm for 60 s after a kill.
4. **Replay optimism and pessimism.**
   - UNDO/FLATTEN in replay always fill in full at ask + 1c.
   - Quotes are reconstructed from the last prints (no historical book), so displayed bid/ask can be stale
     in quiet stretches.
   - Entry fills use the strict tape matching.
5. **UNDO targets the most recent unclosed play.** Under maker_hold, plays never close after their exit
   window, so UNDO long after the fact reduces the newest held play, capped by the actual position.
   FLATTEN is the right tool then.
6. **No server-side guard against a wrong-team tap other than UNDO.** The opposite-team dedupe was
   deliberately left off, because a quick opposite tap nets the position, which is usually the intent
   of the correction.
7. **Legal/ToS risk is unchanged** (see README): NBA/arena ticket terms, and Kalshi's rule against trading
   on material non-public information.

## Post-port re-verification (simulator champion: resting entry bid, dead-game filter, merged exits)

- `python -m pytest app/tests`: **63 passed**. New tests are in `app/tests/test_champion.py`: the resting
  bid's gate, lifecycle and inventory accounting, the dead-game filter, late sizing, merged exit
  price/size/re-pricing, and UNDO ignoring re-offer pseudo-plays.
- Playwright phone end-to-end (`app/scripts/e2e_ui.js`; the exit-window wait now follows H = 60 s):
  **25/25 passed**.
  - Grimes three: IOC 110 @ 0.15 plus a resting bid for 1,890 @ 0.17.
  - UNDO reversed all 293 contracts that play bought (IOC + resting fills) and left the book flat.
  - Doncic two: 1,741 filled plus a 259-contract resting bid.
  - Merged exit cleared after the window.
- `python -m app.server.rehearse` (perfect tapper, strict matching, 5 games):
  - EV **$362/game** at 0.3 s reaction, $441 at 0.4 s, $231 at 0.8 s.
  - Wrong-team placebo: −$1,476.
