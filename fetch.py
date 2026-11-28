"""Fetch tick-level market data + timestamped play-by-play for one NBA game.

Sources (all public, no auth):
  - ESPN summary API: play-by-play with `wallclock` (UTC, 1s resolution)
  - Kalshi trade API: every fill, matching-engine timestamp (microseconds)
  - Polymarket data-api v2: every fill, on-chain timestamp (1s resolution)

Usage: python fetch.py  [writes data/<game>/*.json]
"""
import json
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

GAMES = {
    "lal-sas-2026-11-27": {
        "espn_event": "401909333",
        "kalshi_tickers": ["KXNBAGAME-26NOV27LALSAS-SAS"],
        "poly_event_slug": "nba-lal-sas-2026-11-27",
        "poly_question": "Lakers vs. Spurs",
        "window": (1795831200, 1795843500),  # 2026-11-28 02:00Z .. 05:25Z
    },
    "atl-bos-2026-11-27": {
        "espn_event": "401909330",
        "kalshi_tickers": ["KXNBAGAME-26NOV27ATLBOS-BOS"],
        "poly_event_slug": "nba-atl-bos-2026-11-27",
        "poly_question": "Hawks vs. Celtics",
        "window": (1795825800, 1795838100),  # 2026-11-28 00:30Z .. 03:55Z
    },
    "nop-lac-2026-11-27": {  # LAC won 105-104
        "espn_event": "401909335", "kalshi_tickers": ["KXNBAGAME-26NOV27NOPLAC-LAC"],
        "poly_event_slug": "nba-nop-lac-2026-11-27", "poly_question": "Pelicans vs. Clippers",
        "window": (1795831200, 1795843500),
    },
    "dal-phx-2026-11-27": {  # PHX won 113-109
        "espn_event": "401909332", "kalshi_tickers": ["KXNBAGAME-26NOV27DALPHX-PHX"],
        "poly_event_slug": "nba-dal-phx-2026-11-27", "poly_question": "Mavericks vs. Suns",
        "window": (1795829400, 1795841700),
    },
    "mem-min-2026-11-27": {  # MIN won 114-109
        "espn_event": "401909331", "kalshi_tickers": ["KXNBAGAME-26NOV27MEMMIN-MIN"],
        "poly_event_slug": "nba-mem-min-2026-11-27", "poly_question": "Grizzlies vs. Timberwolves",
        "window": (1795827600, 1795839900),
    },
}
NAME = next((a for a in sys.argv[1:] if not a.startswith("-")), "lal-sas-2026-11-27")
GAME = {"name": NAME, **GAMES[NAME]}

OUT = pathlib.Path(__file__).parent / "data" / GAME["name"]


def get(url, params=None):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    attempt = 0
    while True:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "side-line-research"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 and attempt >= 6:
                raise
            ra = e.headers.get("Retry-After")
            wait = float(ra) if ra and ra.replace(".", "").isdigit() else min(90, 5 * 2 ** min(attempt, 4))
        except Exception as e:  # noqa: BLE001  (network blips)
            if attempt >= 6:
                raise
            wait = 5 * 2 ** attempt
        attempt += 1
        print(f"  retry {attempt} in {wait:.0f}s")
        time.sleep(wait)


def fetch_espn():
    d = get("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary",
            {"event": GAME["espn_event"]})
    keep = {k: d[k] for k in ("header", "plays", "winprobability") if k in d}
    return keep


def fetch_kalshi(ticker, slice_s=600):
    """Resumable: pulls the window in 10-min slices, each cached to data/<game>/kalshi_cache/."""
    cache = OUT / "kalshi_cache"
    cache.mkdir(exist_ok=True)
    lo, hi = GAME["window"]
    trades = []
    for a in range(lo, hi, slice_s):
        b = min(a + slice_s, hi)
        f = cache / f"{ticker}_{a}_{b}.json"
        if not f.exists():
            f.write_text(json.dumps(_kalshi_slice(ticker, a, b)))
        trades += json.loads(f.read_text())
        trades = list({t["trade_id"]: t for t in trades}.values())  # slices share boundary seconds
        print(f"  kalshi {ticker} through {a - lo}s: {len(trades)}")
    return trades


def _kalshi_slice(ticker, a, b):
    trades, cursor = [], None
    while True:
        p = {"ticker": ticker, "limit": 1000, "min_ts": a, "max_ts": b}
        if cursor:
            p["cursor"] = cursor
        d = get("https://api.elections.kalshi.com/trade-api/v2/markets/trades", p)
        trades += d["trades"]
        cursor = d.get("cursor")
        time.sleep(1.0)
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
        try:
            (OUT / "poly_trades.json").write_text(json.dumps(fetch_poly()))
        except Exception as e:  # noqa: BLE001  polymarket is optional
            print("  polymarket skipped:", e)
    kal = {}
    for t in GAME["kalshi_tickers"]:
        kal[t] = fetch_kalshi(t)
        (OUT / "kalshi_trades.json").write_text(json.dumps(kal))
    print("done ->", OUT)


if __name__ == "__main__":
    main()
