# Deployment, latency engineering and risk research: the in-arena relay

Researched 2026-11-28. This covers the infrastructure and legal/ops side of the strategy described in
`README.md`: a spectator taps a pre-armed button when a basket goes in, a relay next to Kalshi
fires an IOC order on `KXNBAGAME-*`, and the relay exits once the market has repriced.

How much to trust each claim:
- **[MEASURED]**: measured from this sandbox today.
- **[SOURCE]**: from a cited web source. The sandbox's fetch tool could not open nba.com, nbaevents.nba.com
  or docs.kalshi.com (DNS blocked), so ticket and rule text comes from search-engine extracts. Quotes can be
  truncated. Re-read the full documents before you rely on the exact wording.
- **[EST]**: an engineering estimate, flagged so you can replace it with your own measurement.

Nothing here is legal or tax advice.

---

## 0. TL;DR recommendations

| Decision | Recommendation |
|---|---|
| Relay host | **AWS us-east-2 (Ohio)**, small non-burstable ARM instance (c7g.medium ≈ $0.036/h ≈ $26/mo, or run it only on game nights for about $0.15/game). Target `external-api.kalshi.com` (AWS NLB in us-east-2), falling back to `api.elections.kalshi.com` (CloudFront). Measure from all 3 AZs with `tools/latency_probe.py` and keep the fastest. |
| Phone ↔ relay | One persistent **WSS** connection. App-level heartbeat every **250 ms** while armed, which keeps the radio in RRC_CONNECTED and gives a live RTT readout. Fire on **`pointerdown`/`touchstart`**, not `click`. The relay holds pre-built and pre-priced orders, so the phone sends a single ~50-byte message. |
| Client | Start with a **PWA** (fast to iterate), kept in the foreground with Screen Wake Lock. Move to a small **native app** if you want reliable haptics (iOS Safari has no `navigator.vibrate`) and slightly lower touch latency. |
| Safety on disconnect | If the relay sees no heartbeat for more than 2 s it shows the client as *disarmed*. **Taps older than ~1.5 s at the relay are rejected.** A late tap buys after the repricing, which turns a +2¢ trade into a −2¢ one. Never auto-fire on reconnect. |
| Connectivity | Test arena Wi-Fi and both cellular modes during warm-ups. Pick by **p95 RTT**, not median. Don't use a personal hotspot. Carry a second phone or eSIM on another carrier as a hot spare. |
| Ops | Paper mode in the arena for 2–3 games first, then 1–5 contracts, then scale. Caps: per play, per game (pilot: $300 max loss) and per day. A FLATTEN & DISARM button on the phone, a CLI kill on the server and automatic trips. chrony + Amazon Time Sync on the relay, NTP-style offset estimation for the phone. JSONL logs and post-game reconciliation against `/portfolio/fills` and ESPN wallclock. |
| Legal/ToS | NBA ticket terms and the NBA Fan Code of Conduct (posted by the Frost Bank Center) prohibit collecting or transmitting game data or play-by-play for commercial or gambling purposes. The penalty is ejection or ticket revocation, and trespass if you come back after a ban. No US statute found that criminalizes courtsiding as such. Kalshi bars trading on MNPI. Whether in-arena observation counts as MNPI is unsettled. Kalshi also has a broad "abusive" catch-all, filed a CFTC proposal for order delays (Dec 2025), and since **2026-10-26** shares integrity data with the NBA under the NBA–CFTC MOU. **Account-level detection risk is high for a repeated pattern.** Expect a ban or fine to be the most likely adverse outcome, more likely than prosecution. |

---

## 1. Where to host the relay

### 1.1 What we know about where Kalshi's engine is

- Kalshi does not publish the location of its matching engine. Third-party latency monitors agree it is **AWS us-east-2
  (Ohio)**. Glassnode's prediction-market latency monitor says "Origin servers are in AWS us-east-2 (Ohio)". cryptostruct's
  latency guide says the engine was "confirmed independently by more than one latency-testing source". A note dated
  early November 2026 reports that `external-api.kalshi.com` resolved to an AWS load balancer in us-east-2. [SOURCE: latency.glassnode.com/prediction-markets/about; cryptostruct.com/guides/prediction-market-bot-latency]
- `api.elections.kalshi.com` sits behind **CloudFront**, so a naive ping only measures the nearest edge. Premier-tier
  members can request **AWS PrivateLink**. Kalshi now shards markets by `exchange_index`; NBA is shard 3 (see
  `docs/kalshi_api_spec.md`). [SOURCE: blog.predictefy.com/kalshi-api-guide]
- Chicago → Kalshi FIX engine (us-east-2) measured at **~10 ms RTT** with sub-ms jitter. VPS vendors advertising "0–1 ms from
  Chicago" are marketing. [SOURCE: cryptostruct latency guide; quantvps.com/kalshi-vps]

**Our own measurement [MEASURED, 2026-11-28, this sandbox, through an egress proxy, CloudFront POP `ORD56`/`ORD58` = Chicago]:**

| Request on a warm keep-alive connection | Median | Meaning |
|---|---|---|
| `/exchange/status` (CloudFront **Hit**) | 19–20 ms | RTT sandbox → Chicago edge |
| `/exchange/status?cb=<random>` (CloudFront **Miss**) | 32–34 ms | edge → origin → edge adds **~12–14 ms** |
| 401 on `/portfolio/balance` (rejected at the gateway) | 32.5 ms | same, so the ~12 ms is mostly network, not app work |
| Cold (new TCP+TLS each time) | TLS 40 ms, TTFB 74 ms | why the hot path must never open a new connection |

Chicago ↔ Ohio is about 8–10 ms RTT and Chicago ↔ N. Virginia about 15–20 ms. A ~12 ms edge→origin hop fits **us-east-2**
better than us-east-1. That independently backs the third-party claim.

### 1.2 Options compared

| Host | Relay → Kalshi RTT [EST from the data above] | Cost | Verdict |
|---|---|---|---|
| **AWS us-east-2 (Ohio)**, same region as the origin | ~1–2 ms to the NLB (same region; +0.5–1 ms across AZs) | c7g.medium on-demand **$0.0361/h** (≈ $26/mo) [SOURCE: doit.com us-east-2 pricing]; t4g.small ≈ $0.0168/h (us-east-1 price) [SOURCE: holori]; + public IPv4 ≈ $0.005/h | **Use this.** |
| AWS us-east-1 (Virginia) | ~12–15 ms | same | 10+ ms worse for nothing. |
| Chicago VPS (QuantVPS, etc.) | ~10 ms | $30–100/mo | Worse than Ohio and dearer. Only matters for CME-colocated workloads. |
| Home server or laptop | 20–60 ms + residential jitter | $0 | Paper testing only. |

**Why Ohio wins wherever the arena is.** The order path is phone → relay → Kalshi. Put the relay at Kalshi and the
phone → relay leg is about the same as phone → Kalshi (triangle inequality), and the relay → Kalshi leg drops to about
1 ms. A relay near the arena saves nothing, because the long leg still has to be crossed.

**Instance notes:**
- Prefer a **non-burstable** type such as c7g.medium or m7g.medium. A t-class instance that runs out of CPU credits during a long game adds jitter.
- The workload is tiny: one WS client, one order book feed, a few orders a minute.
- Run it in a VPC public subnet with an Elastic IP. The security group allows only 443 from anywhere (the phone's IP changes) plus SSH from your IP, or use SSM instead.
- TLS: Caddy or nginx with Let's Encrypt in front of the Python/Go relay, or terminate TLS in the relay itself.
- Starting and stopping it per game is fine (about 4 h × $0.04). Bake an AMI or a setup script so cold start takes under 5 minutes, and launch it at least 60 minutes before tip.

### 1.3 How to measure (run on every candidate box)

`tools/latency_probe.py` (added in this change) needs no credentials, uses only public GETs and stays well under the 20 req/s read budget:

```bash
python3 tools/latency_probe.py -n 50 --hosts external-api.kalshi.com api.elections.kalshi.com
```

It prints cold DNS/TCP/TLS/TTFB, the **warm uncached** median/p90 (the number that matters) and the CloudFront POP.
The same thing in plain curl:

```bash
# cold breakdown, cache-busted so CloudFront has to go to origin
for i in $(seq 10); do
  curl -s -o /dev/null -w "dns=%{time_namelookup} tcp=%{time_connect} tls=%{time_appconnect} ttfb=%{time_starttransfer}\n" \
    "https://external-api.kalshi.com/trade-api/v2/exchange/status?cb=$RANDOM$RANDOM"
done
# warm: several URLs on ONE curl invocation reuse the connection; look at lines 2..N
curl -s -o /dev/null -o /dev/null -o /dev/null -o /dev/null -w "%{time_total}\n" \
  "https://external-api.kalshi.com/trade-api/v2/exchange/status?cb=1" "https://external-api.kalshi.com/trade-api/v2/exchange/status?cb=2" \
  "https://external-api.kalshi.com/trade-api/v2/exchange/status?cb=3" "https://external-api.kalshi.com/trade-api/v2/exchange/status?cb=4"
dig +short external-api.kalshi.com    # an NLB answers with 1 IP per AZ; probe each AZ's instance
```

**The number that counts is order-ack time, not GET time.**
- Once live, log `t_send` → HTTP response → response `ts_ms` (exchange time) for every order.
- Compare `ts_ms` with the WS `trade` and `fill` timestamps.
- If the exchange delays orders (see §5.4), it shows up as a constant gap between your send time and the fill timestamp,
  much larger than the GET RTT. Do this first on demo, then with 1-contract prod orders.

---

## 2. Phone → relay transport

### 2.1 Latency budget, from event to order at the exchange

| Step | Baseline | Optimized | Notes |
|---|---|---|---|
| See the make → finger down | 250–350 ms | 150–250 ms | Human visual reaction. Watch the rim, not the shooter. Pre-arm the side before the possession (§2.4). |
| Touch event → JS/native handler | 50–120 ms (`click` waits for finger-up) | 5–15 ms | Fire on **`pointerdown`/`touchstart`** and set `touch-action: manipulation` (no double-tap-zoom wait). In a native app, use `touchesBegan`. |
| Uplink: phone → internet | 20–60 ms connected; **+100–300 ms if the radio is idle** | 10–30 ms | LTE idle→connected promotion measured at ~260 ms (Huang et al., MobiSys 2012). A heartbeat avoids it (§2.2). |
| Internet: arena city → Ohio | 15–25 ms one-way [EST, e.g. San Antonio/LA] | same | Fixed by geography. |
| Relay: parse, fill in the pre-built order, Ed25519 sign | <1 ms | <0.2 ms | Ed25519 signs in ~50 µs. |
| Relay → Kalshi (warm HTTP/2) and matching | 2–10 ms | 1–5 ms | Same region. Engine processing time is unknown, so measure it. |
| **Total from event** | **~350–550 ms** | **~180–330 ms** | |

Against the market data (README finding 1), the event is ~2.5–3 s before the ESPN stamp and the fastest traders react
within ~0.5 s. An order landing at event + 0.2–0.35 s puts you at a lead of **L ≈ 2.2–2.8 s** before the stamp. That is
the 3.1–3.2¢ gross / 1.7–1.9¢ net bucket. The human tap is the dominant term. Network work only pays off once the radio
idle wake-up and `click` delays are gone, and those two alone are worth 150–400 ms.

### 2.2 Persistent WSS and keepalive

- **One WebSocket over TLS (`wss://relay.example:443/ws`)**, opened when the page loads and authenticated with a per-session
  token. This is an app token you generate on the relay and paste or scan into the phone once. **It is not the Kalshi key.
  The Kalshi key never leaves the relay.**
- **Heartbeat while armed: every 250 ms in each direction.** Each message is `{"t":"hb","seq":n,"tc":phone_ms}` and the
  relay echoes it with its own receive/send times. Why:
  - Carriers commonly set the LTE RRC inactivity timer to about **10 s**. After it expires, the next uplink pays the
    idle→connected promotion (~260 ms measured on LTE). 5G NR's RRC_INACTIVE is faster but still not free.
    [SOURCE: Huang et al. MobiSys'12 via lecture slides; Aalto RRC paper; patent text quoting ~10 s timers]
  - Developers report that recent iPhone modems power-save aggressively. An Apple developer-forum thread on iPhone 17
    MQTT latency spikes says a continuous background ping made the spikes disappear. [SOURCE: developer.apple.com/forums/thread/834072]
  - The echoes give a **live RTT number** (median and p95 over the last 20 samples). Show it big on screen, colour-coded
    (green < 80 ms, amber < 150 ms, red otherwise).
  - Cost: about 8 msgs/s × ~80 B ≈ 2.3 MB/hour, plus extra battery drain from the radio staying hot. Bring a power bank.
- Send the order message as a WS text frame. Turn off Nagle (`TCP_NODELAY`) on the relay's socket. Most WS servers do
  this already; check.
- Don't use HTTP POST per tap from the phone. Even with keep-alive, browsers may open a new connection, and that costs TLS.

### 2.3 Pre-armed orders (relay side)

- The relay keeps both game tickers' order books live over Kalshi WS (`orderbook_delta`, `trade`).
- It continuously pre-computes 4–6 **ready orders**: HOME+2, HOME+3, AWAY+2, AWAY+3 (optionally +1 for an and-one).
  Each one has the ticker/side, an IOC limit price = current best ask (for the scoring side) + `max_slip` from the model,
  and a size = min(per-play cap, displayed depth up to the price cap).
- The phone sends only `{"t":"fire","btn":"HOME3","seq":n,"tc":phone_ms}`. The relay stamps a fresh `client_order_id`
  derived from `session:seq` (idempotent: a retried frame can't double-fire), signs, and sends.
- **Staleness guard:** the relay rejects the fire if `relay_now − (tc + clock_offset) > 1500 ms`, or if the market has
  already moved more than X% of the expected jump since the tap. A late fill is negative EV (see the edge-vs-lead table
  in `lead_capture.py`).
- **The exit is fully relay-side** (model-driven reduce-only IOC or post-only resting). The phone never needs to send a
  second message in time.

### 2.4 UI and confirmation

- A two-step layout cuts both reaction time and wrong-direction risk:
  1. Before each possession, the big **side toggle** follows whoever has the ball. One thumb flick, done during the inbound.
  2. Two huge buttons, **+2** and **+3**, fire for the armed side.
  3. A small **"AND-1 / FT"** button and a giant red **FLATTEN & DISARM**.
- Confirmation:
  - Android: `navigator.vibrate([30])` on send, then a distinct pattern on the fill ack.
  - iOS Safari has **no Vibration API** through iOS 26.5 (caniuse). The community workaround is a hidden
    `<input type="checkbox" switch>` toggled from a label click, which plays the system haptic on iOS 18+. It's
    non-standard, so treat it as best-effort. [SOURCE: caniuse.com/vibration; ionic-framework issue #29942]
  - A native iOS app gets `UIImpactFeedbackGenerator` reliably.
  - Also flash the screen full green (filled), yellow (partial) or red (rejected or stale).
- With earbuds, a short audio tick on the ack works in the noise. Don't rely on the speaker.

### 2.5 When the connection drops

- Phone side: if a heartbeat isn't echoed within 1 s, show a **red DISCONNECTED banner** with a strong haptic/beep and
  grey out the fire buttons. Reconnect with exponential backoff (0, 250 ms, 500 ms, 1 s, …).
- On reconnect, re-sync state (position, open orders, P&L) over the socket. **Never replay queued taps.**
- Relay side: more than 2 s without heartbeats → mark the client disarmed. Open positions stay under the relay's
  automatic exit logic. Optional "no client for 60 s → flatten" rule.
- iOS kills sockets when Safari or a standalone PWA goes to the background or the screen locks. Detecting this is
  unreliable: on iOS 18 EventSource reports OPEN while dead, and an open WebKit bug (2026) has new WebSockets stuck in
  CONNECTING after resume. So:
  - re-create the socket on `visibilitychange`/`pageshow`;
  - treat a heartbeat timeout, not `onclose`, as the truth.
  [SOURCE: developer.apple.com forums 765183, 811063; bugs.webkit.org 308073, 200255]

### 2.6 PWA vs native

| | PWA (Safari/Chrome, "Add to Home Screen") | Native (Swift/Kotlin or React Native) |
|---|---|---|
| Build or iterate speed | Hours; deploy = refresh | Days; TestFlight/sideload |
| Touch latency | `pointerdown` is good enough (~10 ms) | Slightly better, no browser compositor |
| Haptics | Android yes; iOS only via the hack | Yes |
| Screen on | Screen Wake Lock API (`navigator.wakeLock.request('screen')`, supported in recent Safari; verify in standalone mode on your iOS version). Also set Auto-Lock to Never. | `isIdleTimerDisabled = true` |
| Background | Dies (fine: you keep it foreground) | Also suspended on iOS after a short time; keep foreground |
| Recommendation | **Start here.** | Switch if haptics or reliability bother you after 2–3 games. |

**Phone settings for the session:**
- Auto-Lock Never and Low Power Mode **off** (it throttles the radio and CPU).
- Do Not Disturb on, Background App Refresh off for other apps, brightness low.
- Use guided access (iOS) or screen pinning (Android) so a stray swipe can't leave the app.

---

## 3. In-arena connectivity

- **What's typically deployed.** NBA arenas have a neutral-host or carrier **DAS** (distributed antenna system), often
  with 5G, plus venue **Wi-Fi 6/6E** and sometimes CBRS private LTE/5G.
  - The Frost Bank Center (Spurs) has a CommScope ERA all-digital DAS for 5G, AT&T-built Wi-Fi 6 that the arena's
    Wikipedia entry says covers about 90% of the venue, and a CBRS private network. [SOURCE: commscope.com Frost Bank Center
    case study; business.att.com Spurs customer story; en.wikipedia.org Frost Bank Center]
  - Verizon has 5G UW deals as the exclusive 5G partner of 15 NBA teams. [SOURCE: sportsvideo.org 2021]
- **Latency under crowd load.** At Super Bowl LX (Levi's Stadium, Jan 2026), Ookla measured median multi-server latency
  of **Verizon 17 ms, AT&T 24 ms, T-Mobile 34 ms** in the stadium, against 41 ms all-carrier in nearby San Jose. So a
  well-built venue DAS can match or beat the street. [SOURCE: phonearena.com Super Bowl LX Ookla report]
  - Medians hide what matters: **tail latency during peaks** (timeouts, end of quarters, big plays, when everyone posts
    videos) is when you trade. Venue Wi-Fi at full capacity often has the worst tails, from airtime contention and
    captive-portal re-auth.
- **Recommendations:**
  1. **Measure during warm-ups.** In the app's diagnostics, run 2 minutes of heartbeats on each path (cellular 5G,
     cellular LTE-only, venue Wi-Fi) and pick the lowest **p95**. Repeat at the end of Q1, when the crowd is fully in.
  2. If you use venue Wi-Fi, finish the captive portal **before** opening the app. Portals intercept traffic until
     you authenticate, and some re-prompt after N minutes.
  3. Disable iOS **"Wi-Fi Assist"** or Android "Adaptive Wi-Fi/connectivity" switching mid-session. A path flip resets
     the socket. Better: if you choose cellular, turn Wi-Fi off entirely.
  4. **Hot spare.** A second phone, or an eSIM on a different carrier, logged in and connected but disarmed. If the
     primary goes red, switch phones. Don't try to fix it mid-play.
  5. **Personal hotspot pitfalls.** It adds a Wi-Fi hop with contention in a saturated 2.4/5 GHz environment. iOS hotspot
     sleeps when idle. It doubles battery drain on the host phone. Wired USB tethering is steadier (ISPreview test) but
     pointless with a phone as the client. **Don't use a hotspot.**
  6. Seat choice: good DAS coverage is usually better in the lower bowl. Avoid concourse overhangs and seats right
     under the scoreboard.

---

## 4. Operations

### 4.1 Pre-game checklist (T-90 to T-0 min)

1. **Jurisdiction.** Confirm the arena's state allows Kalshi sports contracts that day (§5.5). Don't trade if unsure.
2. **Relay up** (T-60). Then:
   - `chronyc tracking` shows offset < 1 ms against Amazon Time Sync (169.254.169.123);
   - `tools/latency_probe.py` warm median < 5 ms;
   - Kalshi WS connected, receiving `orderbook_delta` on both game tickers;
   - `GET /exchange/status` is open;
   - market `status` is `active`.
3. **Mode check.** The relay prints PAPER or LIVE in red at startup. LIVE only with `LIVE_TRADING=1`, `KALSHI_ENV=prod`,
   `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY_PATH` all present at runtime. **Key scope: `read` + `write::trade`, no
   transfer scope.**
4. **Limits loaded and echoed on the phone:** per-play contracts or $, per-game max loss, daily max loss, max open
   position, `max_slip`, staleness window.
5. **Balance check:** enough cash for the per-game exposure, and nothing more parked in the account than you're willing to lose.
6. **Phone:** charged plus a power bank, wake lock on, Low Power off, PWA logged in, heartbeat RTT p95 < 150 ms on
   the chosen path, spare phone connected and disarmed.
7. **Test fire in PAPER** (one tap per button) and check the relay logged it with sane timing.
8. **Arm at tip-off.** Disarm at every timeout or review, and during free-throw-heavy stretches if you don't trade FTs.

### 4.2 Kill switches (layered)

- **Phone:** a FLATTEN & DISARM button. It sends `{"t":"kill"}`, and the relay cancels all resting orders, IOCs out of
  the position at a wide limit, then disarms.
- **Relay CLI or SSH:** `relayctl kill` does the same. `relayctl disarm` just stops new entries.
- **Automatic trips** (disarm, plus flatten where noted):
  - realized + marked P&L ≤ −per-game max loss → flatten + disarm for the rest of the game;
  - N consecutive losing plays (e.g. 3) → disarm and require manual re-arm;
  - Kalshi WS book stale > 2 s, or market `paused`/closed → disarm (resting exits carry `cancel_order_on_pause`);
  - order-ack latency p95 > 250 ms, or any 5xx/429 burst → disarm;
  - heartbeat lost > 2 s → disarm (positions stay under the auto-exit).
- **Kalshi-side backstop:** Kalshi API keys can be revoked in the web UI. Keep the account page logged in on the spare phone.

### 4.3 Sizing and loss limits (starting values)

- **Expected value.** The backtest gives ~1.7–1.9¢ net per $1 contract at an 85% hit rate. A wrong-direction or
  overturned call can cost 5–15¢ per contract (the jump goes the other way, plus fee and spread).
- **Per play.** Start at **1–5 contracts** for 2 games, then $100 cap/play, then the $250–1,000 cap/play the
  `capacity.py` analysis assumes. Size is also capped by visible depth at your limit price.
- **Per game max loss.** Pilot **$300**, steady state about 3× the per-play cap. That's about two to three bad plays,
  i.e. it trips on a broken setup or misreading, not on normal variance.
- **Daily or weekly stop:** 2× per-game.
- **Max open position:** 2× per-play cap. The relay refuses entries while an exit is still working.
- Keep total exposure well below Kalshi's position-accountability levels (the spec notes $25k).

### 4.4 Logging

**Relay JSONL, one line per event, with monotonic and wall-clock timestamps:**
- `hb` (sampled), `tap_recv` (button, phone `tc`, estimated phone offset, relay receive time);
- `order_send` (client_order_id, ticker, side, price, count, book snapshot top 3 levels);
- `order_ack` (HTTP status, `ts_ms`, `fill_count`, avg price, fees);
- `fill` (from WS), `exit_send`/`exit_ack`, `kill`, `trip(reason)`, `disconnect`/`reconnect`.

Keep the raw Kalshi WS `trade` stream for both tickers during the game, which you can do because you're subscribed
anyway. That also builds the dataset you couldn't download (fills at full resolution, plus the real book).

### 4.5 Post-game reconciliation (automate as a script)

1. Pull `GET /portfolio/fills` and `/portfolio/settlements` for the game. Match to the log by `client_order_id`; every
   fill must match a logged order and vice versa.
2. P&L by play = entry fills, exit fills and fees, against the cash change in the balance. Discrepancies over $0.01 get investigated.
3. Join each tap to the ESPN play (`fetch.py`, `analyze.load_plays()`). Then compute:
   - your **actual lead L** = ESPN wallclock − your order `ts_ms`;
   - tap reaction time (tap time − estimated event time ≈ wallclock − 2.7 s; better, use your own memory of the game
     clock where you have it);
   - wrong-direction rate;
   - slippage against the pre-armed price;
   - share of the eventual move captured.
4. Compare with the backtest's L-bucket numbers (`lead_capture.py`). If realized edge per contract is consistently
   below the model at your measured L, competition has moved up or there's a hidden delay. Stop scaling.
5. Keep logs and a running tax ledger (§5.7).

### 4.6 Time sync (measuring your own latency)

- **Relay.** `chrony` pointed at **Amazon Time Sync Service** (`169.254.169.123`, link-local, typically under 1 ms
  accuracy; newer instance types also expose a PTP hardware clock).
- **Phone.** Browsers don't expose NTP. Estimate the offset NTP-style from the heartbeat:
  - offset = ((t_relay_recv − t_phone_send) + (t_relay_send − t_phone_recv)) / 2, using `performance.timeOrigin + performance.now()`;
  - take the sample with the minimum RTT over the last 30 s;
  - error ≤ RTT/2, so ±10–20 ms, which is plenty against the 0.5 s effects we care about.
- **Kalshi's clock.** Response `ts_ms` and WS `ts` are exchange time. Comparing them with chrony time on the relay gives
  your one-way send time plus any exchange skew. Separate the two with the RTT/2 assumption on an idle GET.
- **ESPN wallclock** is whole seconds with ±1–3 s jitter (README finding 2). Use it only in aggregate.

---

## 5. Legal, terms of service and risk

The documents below are relevant if the person is physically in an NBA arena and placing trades based on what they
see before the feeds update.

### 5.1 NBA ticket terms (the "ticket back")

- **League-wide template, 2025 NBA ticket back language:** "The Holder agrees not to create, transmit, distribute,
  misappropriate or sell (or aid in creating, transmitting, distributing, misappropriating or selling), in any media now or
  hereafter existing, any description, account (whether text, data or visual, …". The search extract truncates here.
  [SOURCE: nbaevents.nba.com/nested/ticket-back-language-2025]
- **Team versions (Lakers, Grizzlies, Austin Spurs G League) spell out the scope.** The account/data restriction
  expressly covers **"play-by-play data"** in text, data, visuals, photos, video, audio and livestreams.
  - The Lakers', Clippers' and Greensboro Swarm's terms add that tickets may not be used for commercial purposes,
    **including "gambling or gaming activities"**, without the team's and NBA's written consent.
  - The Austin Spurs terms incorporate "additional terms and conditions established by the San Antonio Spurs, L.L.C." and the Frost Bank Center policies.
  - [SOURCE: nba.com/lakers ticket-terms-and-conditions; nba.com/grizzlies/ticket-terms; nba.com/clippers/ticketterms; austin.gleague.nba.com/ticket-terms-2023-24]
- **Variants:** the Pistons' terms say the commercial-use restriction does not apply to individual ticket holders. The
  Mavericks' terms bar unauthorized collection or distribution of game data for commercial purposes, with ejection as a
  remedy. [SOURCE: nba.com/pistons/terms; mavs.com ticket terms]
- **Some versions say entry grants the team and NBA a license over "event works"** (Clippers, Greensboro).
- **Legal character.** A ticket is a revocable license. A breach exposes you to ejection without refund, revocation of
  tickets (including season tickets) and bans from future games. The NBA Fan Code of Conduct (Trail Blazers version)
  names "ejection without refund, revocation of their season tickets, and/or prevention from attending future games".
  [SOURCE: nba.com/blazers/code-of-conduct]
  - Leagues have historically enforced the "account or description" clause against data-scraping businesses and
    unauthorized broadcasters, not individual fans.
  - Sending a one-bit signal to your own server is arguably not "distributing" an account. It is, however, plausibly
    "transmitting … data" for a gambling or commercial purpose. Assume the clause covers it.

### 5.2 Arena code of conduct

- **Frost Bank Center (Spurs), NBA Fan Code of Conduct page:** "All game attendees are reminded that the unauthorized
  collection or distribution of game data, including statistics or play-by-play information, for any commercial purpose
  is strictly prohibited." [SOURCE: frostbankcenter.com/plan-your-visit/code-of-conduct]
- Other venues (e.g. Ball Arena) bar transmitting or selling event descriptions including play-by-play data, with
  ejection as the remedy. [SOURCE: ballarena.com ticket terms PDF]
- Some versions of the NBA code also target "betting-related … harassment" of players. That's not relevant to silent trading.
- **Escalation path:** ejection → a trespass warning or ban. Returning after a ban, or refusing to leave, is
  **criminal trespass** in essentially every state (e.g. Texas Penal Code §30.05). That's how the US Open courtsiding
  cases turned criminal: an Estonian man was arrested for violating a no-trespass notice. [SOURCE: thescore.com/wta/news/1363607]

### 5.3 State and federal law

- **No US statute found that criminalizes "courtsiding" as such.** Wikipedia's summary of the tennis cases says
  courtsiding is generally not a crime in itself; it is banned by tournament rules.
  - The only arrest on gambling grounds, Daniel Dobson at the 2014 Australian Open (charged under Victoria's then-new
    match-fixing law), ended with the charges withdrawn.
  - The US Open ejected 8 suspected courtsiders in 2017 alone.
  - [SOURCE: en.wikipedia.org/wiki/Courtsiding; foxsports.com "shadowy practice of courtsiding at the US Open"; Sport Integrity Australia courtsiding fact sheet]
- **Texas** (Spurs, Mavericks, Rockets):
  - Penal Code **§47.05** (Communicating Gambling Information): an offense if, "with the intent to further gambling, he
    knowingly communicates information as to bets, betting odds, or changes in betting odds or he knowingly provides,
    installs, or maintains equipment for the transmission or receipt of such information". Class A misdemeanor.
    [SOURCE: texas.public.law/statutes/tex._penal_code_section_47.05; statutes.capitol.texas.gov PE.47]
  - SB 517 (89th Leg.) proposed making it a third-degree felony. Passage was not confirmed in our search.
  - **Scores aren't "bets, betting odds, or changes in betting odds"** on the statute's face. Whether trading a
    CFTC-listed event contract counts as "gambling" under Ch. 47 is the contested federal-preemption question that
    Kalshi is litigating in several states. No enforcement of §47.05 against an individual DCM trader was found.
- **California** (Lakers, Clippers, Warriors, Kings):
  - Penal Code **§337i** covers knowingly transmitting or receiving "information as to the progress or results of a
    horserace, or information as to wagers, betting odds, changes in betting odds … in any contest" by any means, where
    it goes to or from persons "engaged in … the business of accepting bets".
  - The news-media carve-out exists. The text is aimed at bookmaking operations.
  - [SOURCE: law.justia.com/codes/california/code-pen/part-1/title-9/chapter-10/section-337i]
  - A 2026-11-04 federal preliminary injunction restricts Kalshi sports contracts on two tribes' lands, not statewide.
- **Federal Wire Act, 18 U.S.C. §1084.** It applies to a person "engaged in the business of betting or wagering" who
  transmits bets or "information assisting in the placing of bets or wagers on any sporting event". By its text it
  doesn't reach a casual bettor's own trading, and a CFTC-regulated DCM trade isn't a classic wager. (Statute text from
  general knowledge; not fetched in this session.)
- **CFTC / Commodity Exchange Act.** Trading on information that is public but not yet in the feed is not insider
  trading in the securities-law sense: there's no misappropriation or breach of duty to a source.
  - However, the CFTC's anti-fraud rule 180.1 and the exchange's own rules are broad.
  - Using MNPI obtained through a relationship (team staff, official scorers, data-vendor spotters) is a different matter.
  - Kalshi's integrity page warns that trading on information obtained by virtue of a relationship with someone
    connected to sports "may constitute … a violation of federal law".
- **Bottom line for state law:** the legal exposure concentrates on **contract and trespass** (ticket and venue) and
  **exchange discipline** (§5.4), not on a courtsiding-specific criminal statute. Gambling statutes in TX/CA were
  written for bookmaking and their application to DCM trading is unsettled. If you scale this into a business (hiring
  spotters, running it for others), the "business of betting" statutes become far more relevant. **Get a
  gaming/commodities lawyer before you scale.**

### 5.4 Kalshi rules, member agreement and enforcement

- **The KXNBAGAME series rule** (verbatim, from `GET /series/KXNBAGAME` `additional_prohibitions`, recorded in
  `docs/kalshi_api_spec.md`): "Persons who hold any material, non-public information on the Underlying are not permitted
  to trade on the Contract." It also lists league and team personnel, owners, family, and employees of the Source
  Agencies (ESPN and the NBA are the settlement sources).
- **Rulebook:** it defines an Insider as "any person who has access to or is in a position to have access to material
  nonpublic information before such information is made publicly available". It prohibits trading on MNPI (Rule 2.11 in
  the Robinhood-hosted copy), conduct "inconsistent with just and equitable principles of trade", and any trading that is
  "fraudulent, abusive, manipulative, or deceptive" (Prohibited Transactions, Rule 5.13/5.15 depending on version).
  [SOURCE: cdn.robinhood.com KalshiEX_LLC_Rulebook.pdf; cftc.gov rulebook filings; kalshi.com/market-integrity/prohibited-trading]
- **Is a basket you saw "material non-public information"?**
  - **For "public":** about 18,000 people saw it, and Kalshi's own Q3-2026 integrity report says markets with
    "publicly observable outcomes such as live sports" carry lower MNPI risk.
  - **Against:** the definition hinges on "before such information is made publicly available". The exchange can
    argue publication means the official feed, and Kalshi decides disputes under its own rulebook.
  - Kalshi has never publicly addressed courtsiding (searched). **Unsettled; assume Kalshi can treat it as abusive.**
- **Exchange signals that it views this as a problem:**
  - **Dec 2025:** Kalshi filed a CFTC proposal allowing it to delay certain orders, reported alongside Crypto.com's
    3-second retail sports delay, which was explicitly framed as anti-courtsiding. Kalshi said it "is only a filing" and
    may not proceed. No evidence it went live. Our fill data, with traders reacting within ~0.5 s, suggests no 3 s delay
    on at least some participants. [SOURCE: gambling911.com Kalshi delay article; yogonet.com 2025-12-11; bloomberg.com 2025-12-08]
  - **2026-03-23:** "technological guardrails", meaning athletes and personnel preemptively blocked from their leagues' markets. [SOURCE: fortune.com 2026-03-24; casinobeats.com]
  - **2026-10-26:** the **NBA–CFTC memorandum of understanding**. The NBA named Kalshi and Polymarket preferred exchanges,
    and Kalshi will share integrity data with the NBA, report suspicious trading and cooperate on investigations.
    [SOURCE: theblock.co 2026-10-26; cftc.gov PressRoom 9314-26; espn.com/nba/story/_/id/50280364; coincentral.com]
  - **Kalshi's Data Feed Program** (filings 2026-09/10, NBA added) gives approved members a programmatic live score feed.
    Kalshi therefore has an exchange-side reference clock for "when the score became known". That makes pre-feed orders
    easy to spot.
- **Enforcement track record:**
  - Feb 2026: two insider-trading cases (a 5-year ban plus about $2.2k fine; a 2-year ban plus about $20.4k fine),
    "about a dozen active cases".
  - Aug 2026: first lifetime ban.
  - Flagged accounts are frozen while a disciplinary process runs.
  - [SOURCE: axios.com 2026-02-25; frontofficesports.com; cnn.com 2026-08-31; kalshi.com/market-integrity]
- **Member agreement:** standard electronic-trading risk disclosures; Kalshi "bears no responsibility or liability" for
  system failures affecting order entry. [SOURCE: kalshi-public-docs.s3.amazonaws.com/regulatory/agreement/kalshi_member_agreement.pdf]
  Read the current version's termination and suspension clauses yourself, since the full text wasn't retrievable here.

### 5.5 Jurisdiction and geolocation

- As of the CBS Sports tracker (verified 2026-10-10), Kalshi operates in all 50 states plus DC, with **sports contracts
  unavailable in Michigan, Nevada and Washington**. Utah, Louisiana and Massachusetts are reported as restricted or
  contested in various sources (Utah: new contracts halted after a federal court ruling).
  [SOURCE: cbssports.com/prediction/news/prediction-market-legal-states; kucoin/coininsider Utah reports]
- Texas: no sports block found.
- California: the tribal-lands injunction only (2026-11-04).
- Check `kalshi.com/regulatory` on game day.
- **Your physical location is what matters.** A relay in Ohio places orders from an Ohio IP. That's normal for API
  bots, but it must not be used to trade from an arena in a blocked state; that would misrepresent location under the
  ToS. **No trading at Pistons games (Michigan).** Re-check Utah (Jazz) and any newly enjoined state on game day.

### 5.6 Practical detection risk

**Signals someone could use:**
1. **Exchange-side (most likely).** Taker orders consistently arriving 1–3 s before Kalshi's own live-data feed
   registers the score, only during games in one city, always in the scoring direction.
   - Kalshi surveillance and its vendors can compute this per account.
   - It shows up after a handful of games, because the hit rate (~85%) and timing are far from random.
   - Your KYC name could then be matched with ticket purchases (Ticketmaster account) under the NBA integrity
     data-sharing arrangement.
2. **In-arena (lower).** Tennis courtsiders were spotted by security and undercover agents (Wimbledon) because they
   pressed a device at every point. An NBA fan tapping a phone at baskets is far less conspicuous: phones are everywhere
   and baskets are frequent. Visibility rises if you sit courtside, use multiple devices, or work in a group.
   [SOURCE: casino.org Wimbledon undercover agents]

**Likely consequences, most to least likely:**
- account review or freeze, then a ban and possibly a fine or disgorgement of profits held in the account;
- ejection or a ban from the arena;
- civil claims (rare against individuals);
- criminal exposure (low under current law, higher if you return after a ban or scale into a business).

**Mitigations within the rules:**
- Trade only as yourself, from an allowed state, with your own money.
- Don't coordinate with anyone who has privileged access.
- Keep sizes modest.
- Don't hide your location or identity.
- Assume your account and fills are visible to Kalshi and the NBA.
- Keep the account balance at the minimum needed, so a freeze doesn't strand large funds.

### 5.7 Tax (brief)

- **No IRS guidance specific to event contracts as of 2026.** Positions taken by practitioners:
  - Section 1256 (60% long-term / 40% short-term, marked to market) because Kalshi is a DCM and contracts are "regulated
    futures contracts". Some practitioners call this clear; others (and KPMG's 2026 memos) say event contracts may not fit.
  - Ordinary capital gain/loss.
  - Gambling income, where losses are deductible only as an itemized deduction against winnings. Under 2025's OBBBA
    changes, reportedly only 90% of losses are deductible from 2026 (verify).
  - The gap is material: one illustration gives about $13.4k (1256) against $18.5k (short-term) federal tax on $50k of net gains.
  - [SOURCE: kpmg.com taxation-sports-event-contracts.pdf; americanbar.org Tax Times 2026; awaken.tax Kalshi taxes; gamblinginsider.com]
- Robinhood says it does not issue 1099s for event contracts. Kalshi's own reporting may change, so check your tax documents.
- **Keep your own ledger.** Every fill, fee and settlement goes into the JSONL logs plus `/portfolio/fills` exports.
  This strategy produces thousands of small trades. Pick a treatment with a CPA before year-end and apply it consistently.
- High-frequency, systematic trading with a relay server could also support "trader in securities/commodities" status
  questions. Ask the CPA.

---

## 6. Rollout plan

1. **Week 0 (no money):**
   - deploy the relay in us-east-2 in PAPER mode;
   - run `tools/latency_probe.py` from each AZ;
   - integration-test signing, IOC and reduce-only on **demo-api.kalshi.co** with a separate demo key.
2. **Games 1–3 (paper, in arena):**
   - tap every basket; the relay simulates fills against the live prod book over WS;
   - measure your real tap reaction, RTT tails per network path, wrong-direction rate, and **realized L against the
     ESPN stamp and against the Kalshi price path**;
   - go/no-go: median L ≥ 2 s and simulated net edge > 1¢/contract.
3. **Games 4–6 (live, tiny):**
   - 1–5 contracts per play, $300 per-game stop;
   - verify order-ack time against WS trade time (no hidden delay), fees match `0.07·C·P·(1−P)` rounded as documented,
     and the exit logic works.
4. **Scale:** raise per-play caps in steps (about 2× per 3 games) while realized edge per contract stays within about
   30% of the backtest at your measured L. Stop scaling on any sign of a speed bump, edge decay, or a compliance inquiry.

## Sources

- Glassnode prediction-market latency monitor, https://latency.glassnode.com/prediction-markets/about
- cryptostruct, "Where to Run a Prediction-Market Trading Bot", https://cryptostruct.com/guides/prediction-market-bot-latency
- Predictefy Kalshi API guide, https://blog.predictefy.com/kalshi-api-guide
- QuantVPS Kalshi VPS, https://www.quantvps.com/kalshi-vps
- DoiT c7g.medium us-east-2 pricing, https://www.doit.com/compute/spot/us-east-2/c7g.medium ; Holori t4g.small, https://calculator.holori.com/aws/ec2/t4g.small
- Huang et al., "A Close Examination of Performance and Power Characteristics of 4G LTE Networks", MobiSys 2012, https://www.cs.sjtu.edu.cn/~xue-gt/wireless/Paper/Energy%20efficiency%20of%20cellular%20network%20and%20smartphone/A%20Close%20Examination%20of%20Performance%20and%20Power.pdf ; slides https://people.iith.ac.in/fc5260/slides/lecture-3.pdf
- Aalto, RRC state handling (RRC_INACTIVE), https://acris.aalto.fi/ws/portalfiles/portal/31263477/ELEC_Hailu_RCC_state_handling_IEEEComm.pdf
- Apple developer forums: iPhone 17 modem power-saving latency, https://developer.apple.com/forums/thread/834072 ; EventSource iOS 18, https://developer.apple.com/forums/thread/765183 ; PWA WebSocket, https://developer.apple.com/forums/thread/811063
- WebKit bugs 308073, 200255: https://bugs.webkit.org/show_bug.cgi?id=308073 , https://bugs.webkit.org/show_bug.cgi?id=200255
- caniuse Vibration API, https://caniuse.com/vibration ; Ionic issue on the iOS switch haptic, https://github.com/ionic-team/ionic-framework/issues/29942
- Ookla / PhoneArena Super Bowl LX, https://www.phonearena.com/news/verizon-best-super-bowl-lx-levis-stadium_id178099
- CommScope Frost Bank Center case study, https://www.commscope.com/resources/case-studies/frost-bank-center/ ; AT&T Spurs story, https://www.business.att.com/learn/customer-stories/spurs-sports-entertainment-att-wifi-6-and-5g ; Verizon NBA 5G, https://www.sportsvideo.org/2021/05/21/verizon-rolls-out-5g-in-14-new-venues-continues-testing-to-bring-nhl-fans-real-time-stats/
- ISPreview USB vs Wi-Fi tethering, https://www.ispreview.co.uk/index.php/2021/04/usb-vs-wifi-tethering-4g-broadband-to-a-laptop-via-android-phones.html
- NBA ticket back language 2025, https://nbaevents.nba.com/nested/ticket-back-language-2025 ; Lakers, https://www.nba.com/lakers/tickets-v1/ticket-terms-and-conditions ; Grizzlies, https://www.nba.com/grizzlies/ticket-terms ; Clippers, https://www.nba.com/clippers/ticketterms ; Pistons, https://www.nba.com/pistons/terms ; Austin Spurs, https://austin.gleague.nba.com/ticket-terms-2023-24 ; Mavericks, https://mavs.com/?p=218151
- NBA Fan Code of Conduct (Frost Bank Center), https://www.frostbankcenter.com/plan-your-visit/code-of-conduct ; Trail Blazers, https://www.nba.com/blazers/code-of-conduct ; Ball Arena terms, https://ballarena.com/media/0zabryxn/ticketsales_termsconditions_ba_2022.pdf
- Courtsiding: https://en.wikipedia.org/wiki/Courtsiding ; https://www.foxsports.com/stories/tennis/behind-the-shadowy-practice-of-courtsiding-at-the-us-open ; https://www.thescore.com/wta/news/1363607 ; https://www.sportintegrity.gov.au/sites/default/files/SIA058-0922%20COURTSIDING%20FACT%20SHEET_accessible.pdf ; https://www.casino.org/news/wimbledon-unleashed-undercover-agents-to-catch-betting-spies/
- Texas Penal Code §47.05, https://texas.public.law/statutes/tex._penal_code_section_47.05 ; https://tcss.legis.texas.gov/resources/PE/htm/PE.47.htm ; SB 517, https://capitol.texas.gov/tlodocs/89R/billtext/pdf/SB00517S.pdf
- California Penal Code §337i, https://law.justia.com/codes/california/code-pen/part-1/title-9/chapter-10/section-337i
- Kalshi rulebook (Robinhood-hosted), https://cdn.robinhood.com/assets/robinhood/legal/KalshiEX_LLC_Rulebook.pdf ; CFTC filing v1.18, https://www.cftc.gov/filings/orgrules/rules07012525155.pdf ; Kalshi prohibited trading, https://kalshi.com/market-integrity/prohibited-trading ; insider trading, https://kalshi.com/market-integrity/insider-trading ; member agreement, https://kalshi-public-docs.s3.amazonaws.com/regulatory/agreement/kalshi_member_agreement.pdf
- Kalshi order-delay filing, https://gambling911.com/prediction-markets/kalshi-delay-implementation-on-order-executions-120925 ; Crypto.com 3 s delay, https://www.yogonet.com/international/news/2025/12/11/116729-cryptocom-implements-a-threesecond-delay-for-retail-users-in-its-sports-eventbetting-market ; https://www.bloomberg.com/news/articles/2025-12-08/wall-street-gets-a-3-second-head-start-over-retail-in-event-bets
- NBA–CFTC MOU, https://theblock.co/news/regulation/2026-10-26-nba-cftc-memorandum-of-understanding-prediction-markets-kalshi-polymarket-431764 ; https://www.cftc.gov/PressRoom/PressReleases/9314-26 ; https://www.espn.com/nba/story/_/id/50280364/nba-prediction-markets-kalshi-polymarket-partnership
- Kalshi enforcement, https://axios.com/2026/02/25/kalshi-insider-trading-suspension ; https://frontofficesports.com/article/kalshi-bans-fines-2-traders-who-bet-on-inside-information/ ; https://us.cnn.com/2026/08/31/politics/george-santos-kalshi-ban ; guardrails https://fortune.com/2026/03/24/kalshi-polymarket-congress-senate-updated-policies-insider-trading-gambling/
- State availability, https://www.cbssports.com/prediction/news/prediction-market-legal-states/ ; https://www.coininsider.org/news/kalshi-utah-trading-suspension-gambling-dispute/
- Tax: https://kpmg.com/kpmg-us/content/dam/kpmg/pdf/2026/taxation-sports-event-contracts.pdf ; https://www.americanbar.org/groups/taxation/resources/tax-times/2026/prediction-market-contracts-involve-financial-instuments-taxation/ ; https://awaken.tax/media/article/kalshi-taxes ; https://www.gamblinginsider.com/in-depth/116443/how-are-prediction-markets-taxed
