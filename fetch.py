"""Fetch tick-level market data + timestamped play-by-play for one NBA game.

Sources (all public, no auth):
  - ESPN summary API: play-by-play with `wallclock` (UTC, 1s resolution)
  - Kalshi trade API: every fill, matching-engine timestamp (microseconds)
  - Polymarket data-api v2: every fill, on-chain timestamp (1s resolution)

Usage: python fetch.py  [writes data/<game>/*.json]
"""
import json
import pathlib
import time
import urllib.parse
import urllib.request

GAME = {
    "name": "lal-sas-2026-11-27",
    "espn_event": "401909333",
    "kalshi_tickers": ["KXNBAGAME-26NOV27LALSAS-SAS", "KXNBAGAME-26NOV27LALSAS-LAL"],
    "poly_event_slug": "nba-lal-sas-2026-11-27",
    "poly_question": "Lakers vs. Spurs",
    # only pull fills inside this window (unix seconds): 30 min pre-tip -> after settlement
    "window": (1795831200, 1795843500),  # 2026-11-28 02:00Z .. 05:25Z
}

OUT = pathlib.Path(__file__).parent / "data" / GAME["name"]


def get(url, params=None):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    for attempt in range(8):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "side-line-research"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            if attempt == 7:
                raise
            wait = min(60, 3 * 2 ** attempt)
            print(f"  retry in {wait}s ({e})")
            time.sleep(wait)


def fetch_espn():
    d = get("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary",
            {"event": GAME["espn_event"]})
    keep = {k: d[k] for k in ("header", "plays", "winprobability") if k in d}
    return keep


def fetch_kalshi(ticker):
    trades, cursor = [], None
    while True:
        p = {"ticker": ticker, "limit": 1000,
             "min_ts": GAME["window"][0], "max_ts": GAME["window"][1]}
        if cursor:
            p["cursor"] = cursor
        d = get("https://api.elections.kalshi.com/trade-api/v2/markets/trades", p)
        trades += d["trades"]
        cursor = d.get("cursor")
        print(f"  kalshi {ticker}: {len(trades)}")
        time.sleep(2.0)
        if not cursor or not d["trades"]:
            return trades


def fetch_poly():
    ev = get("https://gamma-api.polymarket.com/events", {"slug": GAME["poly_event_slug"]})[0]
    mkt = next(m for m in ev["markets"] if m["question"] == GAME["poly_question"])
    trades, cursor = [], None
    while True:
        p = {"condition": mkt["conditionId"], "limit": 1000}
        if cursor:
            p["cursor"] = cursor
        d = get("https://data-api.polymarket.com/v2/trades", p)
        trades += d["data"]
        pg = d.get("pagination", {})
        print(f"  poly: {len(trades)}")
        # newest-first; stop once we are before the window
        if not pg.get("has_more") or not d["data"] or d["data"][-1]["timestamp"] < GAME["window"][0]:
            break
        time.sleep(0.3)
        cursor = pg["next_cursor"]
    lo, hi = GAME["window"]
    trades = [t for t in trades if lo <= t["timestamp"] <= hi]
    slim = [{k: t[k] for k in ("side", "token_id", "size", "price", "timestamp",
                               "outcome", "transaction_hash", "proxy_wallet")} for t in trades]
    return {"market": {k: mkt.get(k) for k in ("conditionId", "outcomes", "clobTokenIds",
                                                "gameStartTime", "volume")},
            "trades": slim}


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    if not (OUT / "espn.json").exists():
        print("espn...")
        (OUT / "espn.json").write_text(json.dumps(fetch_espn()))
    if not (OUT / "poly_trades.json").exists():
        print("polymarket...")
        (OUT / "poly_trades.json").write_text(json.dumps(fetch_poly()))
    kal = {}
    for t in GAME["kalshi_tickers"]:
        kal[t] = fetch_kalshi(t)
        (OUT / "kalshi_trades.json").write_text(json.dumps(kal))
    print("done ->", OUT)


if __name__ == "__main__":
    main()
