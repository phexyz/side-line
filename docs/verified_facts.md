# Verified facts (checked first-hand against docs.kalshi.com / live API, 2026-11-28)

- **No documented sports order delay on Kalshi.** docs.kalshi.com/llms-full.txt has no speed bump, delay or
  courtsiding rule for order entry (searched "delay", "speed bump", "courtsid", "in-game"). There's an
  unconfirmed report of a CFTC filing, so still measure order-ack time against WebSocket trade timestamps with a tiny live order.
- **NBA game-winner fees** (`GET /series/KXNBAGAME`): `fee_type = quadratic_with_maker_fees`,
  `fee_multiplier = 1`. Taker ≈ 0.07·C·P·(1−P). **Maker fees exist** (standard maker multiplier 0.25 →
  ≈ 0.0175·C·P·(1−P)), so a resting exit order is not free. Fee rounding is to $0.000001 per the fills docs.
- **Settlement sources:** ESPN and the NBA.
- **Rate limits:** token buckets. Basic tier read budget = 200 tokens/s (a default request costs 10 tokens → ~20 req/s).
  Advanced tier is granted once 1 of your last 100 orders came via API.
- **Order writes:** V1 `/portfolio/orders` endpoints are deprecated (410); use the V2 `/portfolio/events/orders`
  shape (see docs/kalshi_api_spec.md).
- **Live game data:** Kalshi exposes `GET live-data` for milestones (scores/status) with a
  `live_data_delayed` flag. Useful to detect when the official score has landed (exit timing), and it's
  what other bots read.
- **Order book WS:** `orderbook_delta` is real-time by default (optional 100/1000 ms batching).
- **Demo exchange:** demo-api.kalshi.co (now allowed in this environment) for integration tests.
