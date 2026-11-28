# Kalshi Trade API v2 — spec for the courtside relay (researched 2026-11-28)

How this was verified, from most to least reliable:

- **[LIVE]**: checked against the production API from this sandbox on 2026-11-28 using unauthenticated requests. No credentials were used and no order was ever accepted.
- **[SPEC]**: Kalshi's own OpenAPI spec v3.38.0 (`openapi.yaml`) and AsyncAPI spec (`asyncapi.yaml`). The copies used are mirrored in the `kalshi-sdk` 22.17.0 sdist on PyPI (uploaded 2026-11-26), which syncs them from upstream. The same models appear in Kalshi's official generated SDK `kalshi_python_sync` 3.38.0 (PyPI, 2026-11-26, repo `github.com/Kalshi/exchange-infra`), including its `auth.py`.
- **[WEB]**: search-engine snippets of docs.kalshi.com, kalshi.com, CFTC filings and third-party guides. The sandbox cannot reach docs.kalshi.com directly (DNS blocked), so these were never read in full. Treat them as second-hand.

> **The big change: V1 order endpoints are gone.** `POST /portfolio/orders` and `POST /portfolio/orders/batched` now return
> `410 {"error":{"code":"deprecated_v1_order_endpoint","message":"Please switch to the V2 endpoints"}}` **[LIVE]**.
> Fields such as `action`, `yes_price`, `yes_price_dollars`, `count_fp` and `buy_max_cost` only exist on the dead V1 body.
> All new code must use **`POST /portfolio/events/orders`** (V2). It takes a single YES-book `side: bid|ask`, `price` as a dollar string and `count` as a string.

---

## 0. Hosts

| Purpose | URL | Status |
|---|---|---|
| REST prod (primary in spec) | `https://external-api.kalshi.com/trade-api/v2` | [SPEC] (not reachable from this sandbox's allowlist) |
| REST prod (shared, "also supported") | `https://api.elections.kalshi.com/trade-api/v2` | [LIVE] works |
| WS prod (primary in spec) | `wss://external-api-ws.kalshi.com/trade-api/ws/v2` | [SPEC] |
| WS prod (shared) | `wss://api.elections.kalshi.com/trade-api/ws/v2` | [LIVE] handshake returns `401 token_authentication_failure` without auth |
| REST demo | `https://demo-api.kalshi.co/trade-api/v2` (alt `https://external-api.demo.kalshi.co/trade-api/v2`) | [SPEC] |
| WS demo | `wss://demo-api.kalshi.co/trade-api/ws/v2` | [SPEC/3rd-party SDK] |

- Prod sits behind AWS CloudFront. From this sandbox the edge POP was `ORD51` (Chicago) **[LIVE]**. The origin is commonly reported as AWS us-east.
- Measure RTT from candidate relay regions (us-east-2 Ohio, us-east-1, Chicago) to both prod hostnames before you choose one.
- Keep one HTTP/2 keep-alive connection warm so that no TLS handshake happens on the hot path.

## 1. Authentication

The REST and WS schemes are the same.

**Supported key types [SPEC]:**
- **RSA**: RSA-PSS, SHA-256, MGF1(SHA-256), salt length = digest length (32).
- **Ed25519**: plain Ed25519 signature over the same message.

The `ApiKeyType` enum is `rsa | ed25519`. The official SDK detects the key type from the PEM. The user's Ed25519 key is fine to use. It is also roughly 20–50× faster to sign (~0.05 ms) than RSA-2048 (~1–3 ms), which helps the hot path.

**Headers (on every authenticated request and on the WS upgrade GET):**
```
KALSHI-ACCESS-KEY:        <key id (uuid)>
KALSHI-ACCESS-TIMESTAMP:  <unix time in MILLISECONDS, as a decimal string>
KALSHI-ACCESS-SIGNATURE:  base64( sign( timestamp + METHOD + path ) )
```

**Signing rules:**
- `path` is the full URL path, including `/trade-api/v2`, with no query string. Example: `/trade-api/v2/portfolio/events/orders`.
- For the WS handshake, the signed message is `ts + "GET" + "/trade-api/ws/v2"`.
- `METHOD` is upper case. The body is **not** signed.
- Strip any trailing slash, and do not sign `?query` or `#fragment` (third-party SDK notes these cause 401s).
- Keep the clock NTP-synced. The skew tolerance is not documented, so a few seconds is the safe assumption.

**API key scopes [SPEC]:** `read`, `write`, `read::portfolio_balance`, `write::trade`, `write::transfer`, and others. For the relay, create a key with **`read` + `write::trade` only**, with no transfer scope.

Demo keys only work on demo hosts and prod keys only on prod hosts [WEB].

```python
# kalshi_auth.py — supports Ed25519 and RSA PEMs. The key is loaded at runtime from a file or env var, never hardcoded.
import base64, os, time
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

class KalshiSigner:
    def __init__(self, key_id: str, pem_bytes: bytes):
        self.key_id = key_id
        self.key = serialization.load_pem_private_key(pem_bytes, password=None)
        if not isinstance(self.key, (Ed25519PrivateKey, RSAPrivateKey)):
            raise ValueError("Kalshi keys must be Ed25519 or RSA")

    def _sign(self, msg: bytes) -> bytes:
        if isinstance(self.key, Ed25519PrivateKey):
            return self.key.sign(msg)
        return self.key.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                              salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())

    def headers(self, method: str, path: str) -> dict:
        path = path.split("?", 1)[0]
        ts = str(int(time.time() * 1000))
        sig = self._sign((ts + method.upper() + path).encode())
        return {"KALSHI-ACCESS-KEY": self.key_id,
                "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()}

def signer_from_env():
    kid, pem_path = os.environ.get("KALSHI_API_KEY_ID"), os.environ.get("KALSHI_PRIVATE_KEY_PATH")
    if not (kid and pem_path):
        return None                       # -> PAPER MODE (default)
    return KalshiSigner(kid, open(pem_path, "rb").read())
```

## 2. Orders (V2)

### 2.1 Create — `POST /trade-api/v2/portfolio/events/orders` → `201`

**Body (`CreateOrderV2Request`) [SPEC]:**

| field | type | req | notes |
|---|---|---|---|
| `ticker` | string | yes | e.g. `KXNBAGAME-26NOV27LALSAS-SAS` |
| `side` | `"bid"` \| `"ask"` | yes | **YES leg only.** `bid` = buy YES, `ask` = sell YES. Selling YES with no position opens NO exposure at `1 - price`. |
| `count` | string | yes | Fixed-point contracts, 0–2 decimals (`"10"`, `"10.00"`). Fractional counts are allowed, minimum 0.01. |
| `price` | string | yes | Dollar string, 2–4 decimals (`"0.56"`, `"0.5600"`). Must be on the market's tick grid (KXNBAGAME = $0.01). This is the **limit**. |
| `time_in_force` | `fill_or_kill` \| `good_till_canceled` \| `immediate_or_cancel` | yes | `GTT` is not valid. To make GTC expiring, add `expiration_time`. |
| `self_trade_prevention_type` | `taker_at_cross` \| `maker` | yes | `taker_at_cross` cancels the incoming taker order (partial fills already matched stand). `maker` cancels the resting order and keeps matching. |
| `client_order_id` | string | no | ≤64 chars from `[A-Za-z0-9_-:+=/]`. Must be unique per subaccount per shard while the order is open. Use it as the idempotency key. |
| `expiration_time` | int (unix **seconds**) | no | Only with GTC. Cannot be combined with IOC. |
| `post_only` | bool | no | Maker-only. |
| `reduce_only` | bool | no | Caps the count at the current position. **Only accepted with `immediate_or_cancel`.** |
| `cancel_order_on_pause` | bool | no | Cancels the resting order if trading is paused. |
| `subaccount` | int ≥0 | no | 0 = primary. Numbered subaccounts (1–63) need the Advanced tier. |
| `order_group_id` | string | no | Order groups (a contracts-filled limit that auto-cancels the group). |
| `exchange_index` | int | no | Shard. Omit it (or pass `-1`) and the ticker auto-routes. NBA is shard **3** "Tennis, Baseball, Basketball" [LIVE]. |

**Response (`CreateOrderV2Response`):**
```json
{"order_id":"3b23c1c7-...","client_order_id":"...","fill_count":"10.00","remaining_count":"0.00","ts_ms":1715793600123}
```
- `201` means the order was accepted, **not** that it filled. Check `fill_count` and `remaining_count`. For IOC, `remaining_count` is the part that was cancelled.
- `ts_ms` is the **matching-engine timestamp**. Log it next to your local send time to measure true latency and to detect any undisclosed speed bump.
- Error statuses: 400, 401, 403, 409 (e.g. duplicate `client_order_id`), 429, 500, 503.
- The legacy `buy_max_cost` (cents, implied FoK) **does not exist in V2**.

### 2.2 "IOC limit buy that can never pay above a cap"

Use a marketable limit order with IOC. You fill against resting asks at **their** prices, never above `price`, and anything unfilled is cancelled at once.

```python
# Fast-path order for "HOME just scored" (buy home-win exposure). Prices are dollars.
body = {
  "ticker": f"{event}-{HOME}",          # e.g. KXNBAGAME-26NOV27LALSAS-SAS
  "side": "bid",                         # buy YES
  "count": f"{n:.2f}",
  "price": f"{cap:.2f}",                 # hard cap per contract; cap = min(0.99, pre_price + max_slip)
  "time_in_force": "immediate_or_cancel",
  "self_trade_prevention_type": "taker_at_cross",
  "client_order_id": f"cs-{game}-{seq}", # idempotent
}
# worst-case cash out = n*cap + taker_fee(n, cap)
```

Each game has **two independent order books**, one per team [LIVE]. For example, at the same moment ORL was 0.59/0.60 and WAS 0.40/0.41. That gives two equivalent ways to buy "home wins":
- (a) `bid` on `-HOME` at `cap`
- (b) `ask` on `-AWAY` at `1 - cap`. This sells AWAY YES, i.e. buys AWAY NO.

The two books are not linked, so the relay can fire on whichever has more resting liquidity below the cap, or split across both.

To make the whole order all-or-nothing, use `fill_or_kill`.

**Exit (flatten):**
- Holding YES: `{"side":"ask","price":floor,"time_in_force":"immediate_or_cancel","reduce_only":true,...}` on the same ticker.
- Long via route (b): `bid` on `-AWAY` with `reduce_only: true`.
- For a passive exit, use a GTC `post_only` ask (the maker fee is ¼ of the taker fee).

### 2.3 Other order endpoints [SPEC]

| action | method + path | body / params | cost (tokens) |
|---|---|---|---|
| Cancel one | `DELETE /portfolio/events/orders/{order_id}?market_ticker=...` | Pass `market_ticker` for auto-routing; without it a wrong-shard cancel returns 404. Response `{order_id, client_order_id, reduced_by, ts_ms}` | 2 |
| Cancel all | `DELETE /portfolio/events/orders[?subaccount=]` | All shards. **Also cancels orders placed during the following minute.** Returns 204 | 2 |
| Amend | `POST /portfolio/events/orders/{order_id}/amend` | `{ticker, side, price, count, client_order_id?, updated_client_order_id?, expiration_time?, exchange_index?}` | default 10 |
| Decrease | `POST /portfolio/events/orders/{order_id}/decrease` | `{reduce_by}` or `{reduce_to}` | 2 |
| Batch create | `POST /portfolio/events/orders/batched` | `{"orders":[CreateOrderV2Request,...]}`. Max size scales with tier. **Not atomic**: processed in order, per-item `error`. A timeout error on an item does not prove the order was not placed. | 10 × N |
| Batch cancel | `DELETE /portfolio/events/orders/batched` | `{"orders":[{"order_id":...}]}` | 2 × N |
| Get orders / one order | `GET /portfolio/orders`, `GET /portfolio/orders/{id}` | Read endpoints are still on the V1 path | 10 |
| Fills / positions / balance | `GET /portfolio/fills`, `GET /portfolio/positions`, `GET /portfolio/balance` | Balance has its own bucket: **1/s** on Basic/Advanced, 5/s higher | 10 |

The `Order` and `Fill` objects now carry `outcome_side` (yes/no) and `book_side` (bid/ask). `side`/`action` are deprecated. Money fields are `*_dollars` strings and counts are `*_fp`. The Fill object has `is_taker` and `fee_cost`.

## 3. WebSocket [SPEC]

**Connection:**
- `wss://<host>/trade-api/ws/v2`. **The connection always requires the auth headers**, even if you only use public channels. Without them you get HTTP 401 [LIVE].
- 429 `too_many_requests` means you hit the concurrent-connection cap (≈200 per user on Basic/Advanced/Expert per [WEB]) or reconnected too fast.
- The server sends a Ping with body `heartbeat` after 10 s without data. Reply with Pong.
- If a message is still undelivered 15 s after the server received it, the slow reader is disconnected (close code 1008). Reconnect with backoff and resubscribe; `sid`s do not survive a reconnect.

**Commands:**
```json
{"id":1,"cmd":"subscribe","params":{"channels":["orderbook_delta","trade"],"market_tickers":["KXNBAGAME-26NOV27LALSAS-SAS","KXNBAGAME-26NOV27LALSAS-LAL"]}}
{"id":2,"cmd":"update_subscription","params":{"sids":[1],"market_tickers":["..."],"action":"add_markets"}}   // also delete_markets, get_snapshot
{"id":3,"cmd":"unsubscribe","params":{"sids":[1]}}
{"id":4,"cmd":"list_subscriptions"}
```
Replies: `{"id":1,"type":"subscribed","msg":{"channel":"orderbook_delta","sid":1}}`, `ok`, `unsubscribed`, `error {code,msg}`.

**Channels:**

| channel | auth beyond connection | key fields |
|---|---|---|
| `orderbook_delta` | yes (stated "Authentication required") | Sends a snapshot first, then deltas. Snapshot `msg:{market_ticker, clock, yes_dollars_fp:[["0.0800","300.00"],...], no_dollars_fp:[...]}`. Delta `msg:{market_ticker, clock, price_dollars, delta_fp, side:"yes"|"no", ts_ms}`. Check `seq` for gaps. Optional `update_interval_ms` 0/100/1000 (conflation; use 0). |
| `trade` | no | `msg:{trade_id, market_ticker, yes_price_dollars, no_price_dollars, count_fp, taker_side, taker_outcome_side, taker_book_side, is_block_trade, ts, ts_ms}` |
| `ticker` | no | Flushed **once per second**, so it is too slow for signals. `price_dollars, yes_bid_dollars, yes_ask_dollars, yes_bid_size_fp, yes_ask_size_fp, volume_fp, open_interest_fp, ts_ms` |
| `fill` | yes (private) | `msg:{trade_id, order_id, client_order_id, market_ticker, is_taker, outcome_side, book_side, yes_price_dollars, count_fp, fee_cost, post_position_fp, ts_ms, subaccount}` |
| `user_orders` | yes (private) | Order created/updated: `status, fill_count_fp, remaining_count_fp, taker_fees_dollars, ...` |
| `market_positions` | yes (private) | Position updates, not ordered against `fill` |
| `market_lifecycle_v2` | no | `event_type`: created, activated, deactivated, close_date_updated, determined, settled, price_level_structure_updated. No ticker filter. |
| `order_group_updates`, `communications` | yes | Not needed here |

Book semantics (REST and WS): both sides are listed as **bids**. A YES bid at X is equivalent to a NO ask at 1−X, so the best YES ask = 1 − best NO bid. Levels are sorted ascending, so the best level is the **last** element [SPEC+LIVE].

REST snapshot: `GET /markets/{ticker}/orderbook?depth=N` returns `{"orderbook_fp":{"yes_dollars":[["0.4600","257.00"],...],"no_dollars":[...]}}` [LIVE]. `GET /markets/orderbooks?tickers=a,b` returns several books in one call.

## 4. Rate limits

The current model is **token buckets** [SPEC]:
- Separate **Read** and **Write** buckets. Default cost **10 tokens** per request.
- Order create = 10 (batch: 10 per order). Cancel / decrease / cancel-all = 2.
- Exceeding a bucket returns HTTP 429.
- The ground truth for your account is `GET /account/limits`, which returns `{usage_tier, read:{refill_rate,bucket_capacity}, write:{...}, grants}`. Non-default endpoint costs come from `GET /account/endpoint_costs`.

| tier | read tok/s | write tok/s | ≈ orders/s | how to get it |
|---|---|---|---|---|
| Basic | 200 | 100 | 10 | default |
| Advanced | 300 | 300 (2 s burst bucket) | 30 | `POST /account/api_usage_level/upgrade` (30 tokens). Needs ≥1 of your last 100 orders to have been placed via the API. Permanent grant. **[SPEC]** |
| Expert / Premier / Paragon / Prime / Prestige | ~600 / 1000–1200 / 2000 / 4000–4800 / 8000–9600 [WEB, sources disagree] | same | 60–960 | Volume-based on a trailing 30-day share of exchange volume (e.g. Premier ≈0.125%, Prestige ≈1%) or manual assignment by Kalshi [WEB] |

This strategy needs fewer than 5 writes per scoring play, so Basic is enough. Get Advanced anyway for the 2-second burst bucket.

## 5. Fees (KXNBAGAME)

`GET /series/KXNBAGAME` returns `"fee_type":"quadratic_with_maker_fees","fee_multiplier":1` [LIVE]. No series or event fee changes are scheduled (`/series/fee_changes`, `/events/fee_changes` are empty) [LIVE]. The `FeeType` doc says this type means the "General Trading Fees Table" plus a maker fee at **0.25×** the taker coefficient [SPEC].

```
taker_fee = roundup( 0.07   * C * P * (1-P) )      # P = fill price in $, C = contracts
maker_fee = roundup( 0.0175 * C * P * (1-P) )      # charged when your resting order is hit; no maker rebate
```

**Rounding [WEB, docs page "fee_rounding"]:**
- The fee is computed per order/fill, not per contract.
- The retail displayed fee is rounded up to $0.01. Direct (API) members' balances are aligned to $0.0001.
- The over-collection goes into a per-order accumulator and is rebated in $0.0001 increments, capped so the net fee is never negative.
- WS/REST `fee_cost` is reported to 6 decimals.

**Modeling recommendation:**
- Use `ceil(0.07*C*P*(1-P)*100)/100` per order as a conservative upper bound.
- Use the exact `0.07*C*P*(1-P)` for large orders (rounding loss ≤ $0.01 per order).
- The maximum is 1.75¢ per contract at P=0.50. At P=0.30 or 0.70 it is 1.47¢.
- There is no settlement fee.
- Some markets show `fee_waiver_expiration_time`. Check it per market.

## 6. Position / exposure limits

- BASKETBALLGAMEWIN contract terms: **Position Accountability Level = $25,000 per strike, per Member** [WEB, assets.kalshi.com/contract_terms/BASKETBALLGAMEWIN.pdf].
- An accountability level is not a hard wall. Above it, Kalshi may demand information or order a reduction. Some guides describe it as a $25k max-loss cap.
- The two team tickers of one game are different strikes, but treat **$25k combined max loss per game** as the safe cap.
- Kalshi also enforces account balance/collateral: every buy is fully collateralized (cost = C·P + fee).
- The maximum resting-order value can be queried via `GET /portfolio/summary/total_resting_order_value`.

## 7. Demo / paper environment

- Sign up at `https://demo.kalshi.co` (mock funds). Create a **separate** API key there from Account → API keys.
- Point the base URL at `https://demo-api.kalshi.co/trade-api/v2` and the WS at `wss://demo-api.kalshi.co/trade-api/ws/v2`.
- The demo book is thin and not representative of prod liquidity. Use it to test signing, the order lifecycle, IOC/reduce_only behaviour, error handling and latency. Use **prod read-only market data plus a local fill simulator** for P&L paper trading.
- The demo does not enforce the subaccount tier requirement [SPEC].
- Never let a prod key and demo URLs (or the reverse) be configured at the same time. Assert the host/key pairing at startup.

## 8. KXNBAGAME market structure

**Tickers and identity [LIVE]:**
- Event: `KXNBAGAME-{YY}{MON}{DD}{AWAY}{HOME}`, e.g. `KXNBAGAME-26NOV27LALSAS` (LAL at SAS).
- Each event has **two markets**, `...-LAL` and `...-SAS`. Each is "<team> wins", with its own order book. The event is `mutually_exclusive: true`.
- `market_type: binary`, `notional_value_dollars: 1.00`.
- Discover markets with `GET /events?series_ticker=KXNBAGAME&status=open&with_nested_markets=true`. Each market has `yes_sub_title` = team name and `custom_strike.basketball_team` = uuid.
- Rules: "If <Team> wins the <A> vs <B> Pro Basketball game originally scheduled for <date>, then the market resolves to Yes." The settlement sources are ESPN and the league.

**Ticks and size:**
- `price_level_structure: "linear_cent"`, `price_ranges:[{"start":"0.0000","end":"1.0000","step":"0.0100"}]`. That is a 1¢ tick, with valid prices $0.01–$0.99 and no subpenny.
- Contracts can be fractional down to 0.01.

**Trading hours and lifecycle:**
- Markets open about 5 days before tip (LAL-SAS opened 2026-11-22T03:06Z for the 11-27 game). They trade continuously **through the game**: LAL-SAS SAS traded 10.45M contracts.
- `can_close_early: true`: "This market will close and expire after a winner is declared." LAL-SAS closed at 05:15:45Z.
- `settlement_timer_seconds: 45`. `latest_expiration_time` is one week after the game.

**Exchange schedule [LIVE]:**
- `/exchange/schedule` shows 24/7 trading except a weekly **Thursday 03:00–05:00** maintenance close (times likely ET). `/exchange/status` shows the status per shard.
- Kalshi "reserves the right to pause at any time". Market status `paused` exists in the API. Set `cancel_order_on_pause: true` on any resting exit orders.

**In-game delays:**
- I found **no documented taker delay or speed bump** for Kalshi sports markets.
- A Dec-2025 report (gambling911) says Kalshi filed a CFTC proposal for order-execution delays. Approval and implementation are unconfirmed.
- Crypto.com applies a roughly 3 s delay to retail sports orders, explicitly to fight courtsiding.
- **Measure it.** Compare local send time, the response `ts_ms`, and the WS `trade.ts_ms` on demo and on tiny prod orders before you scale.

**Competition:**
- Kalshi runs a "Data Feed Program" (CFTC filings 2026-09-09 and an amendment effective ≥2026-10-27, which added NBA). It gives approved members a programmatic live score, clock and game-state feed.
- Kalshi also streams its L1/L2 order book over DoubleZero fiber to institutions.
- Expect fast, well-fed professional competitors on in-game repricing [WEB].

## 9. Rules, ToS and compliance relevant to trading on in-person observation

**Series-level prohibitions** (from `GET /series/KXNBAGAME` `additional_prohibitions`, verbatim, [LIVE]):
> "Current players, coaches, and staff of the league, association, or organization(s) governing the event…", "Paid employees of the league and league participants", "Owners of teams and the league", "and household members and immediate family of all above", "Persons who are employed by any of the Source Agencies are not permitted to trade on the Contract.", **"Persons who hold any material, non-public information on the Underlying are not permitted to trade on the Contract."**

**Rulebook insider definition** [WEB, CFTC-filed Kalshi rulebook v1.x]:
> An Insider is "any person who has access to or is in a position to have access to material nonpublic information before such information is made publicly available".

**Kalshi market-integrity page** [WEB]:
> "if you have material non-public information by virtue of your relationship with someone connected to sports, trading on such information may constitute both a violation of Kalshi's CFTC-approved rules and a violation of federal law."

**Kalshi Q3-2026 integrity report** [WEB]:
> Markets with "publicly observable outcomes such as live sports" carry lower MNPI risk.

**Assessment:**
- A basket seen by thousands of spectators is arguably *public* information that the data feeds have not yet carried. It is not inside information obtained through a relationship. Kalshi does not explicitly address "courtsiding" in anything I could find. This reading is **not legal advice**.
- Gray areas:
  - Exchanges treat latency arbitrage on sports as a known abuse vector (see the Crypto.com delay and Kalshi's delay proposal). Kalshi can flag or limit accounts, or ban them under its ToS, at its discretion.
  - NBA ticket terms commonly restrict transmitting game data or accounts for commercial or gambling purposes. Check the ticket back or ToS.
  - Kalshi sports contracts are **geo-restricted** in some states (e.g. 2026 Michigan court orders required geofencing). The trader's physical location (the arena's state) must be an allowed jurisdiction. Using a remote relay to work around geolocation could breach the ToS.
  - Kalshi screens athletes, officials and team staff at onboarding, and in 2026 started collecting employment info for some markets. If the user works for a team, the league or a data vendor (Sportradar, Genius, Statscore, ESPN), trading is prohibited.
- Practical: trade only from an allowed state, as yourself, with your own funds. Do not combine with people who have privileged access (team or league staff, official scorers, data-vendor spotters). Keep sizes under the $25k accountability level.

## 10. Coding checklist for the relay

1. Default to **PAPER**. Go live only if `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY_PATH` (plus an explicit `KALSHI_ENV=prod` and `LIVE_TRADING=1`) are present at runtime.
2. Keep a warm HTTP/2 session to the REST host. Pre-build both order bodies (home-scored and away-scored) per button so only `count`/`price`/`client_order_id` need to change. Sign at send time; Ed25519 takes ~50 µs.
3. Entry: IOC `bid` on the scoring team's ticker, or `ask` on the other team's ticker, with `price = min(0.99, last_mid + max_slip)`. Use `self_trade_prevention_type: "taker_at_cross"` and a unique `client_order_id`.
4. Confirm via the response (`fill_count`, `ts_ms`) and the WS `fill` channel. Exit with an IOC `reduce_only` order on the opposite side once the book has repriced, or with a `post_only` GTC resting exit that sets `cancel_order_on_pause: true`.
5. Keep WS `orderbook_delta` (real-time, `update_interval_ms` 0) and `trade` subscriptions on both team tickers to compute the cap and the exit.
6. Enforce a per-play $ cap, a per-game max loss of ≤ $25k across both tickers, and a daily loss stop. Back off with jitter on 429.
