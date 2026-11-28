"""Fetch the calibration set for the fair-value model (gentle on both APIs, fully cached).

For every settled KXNBAGAME event in a date range:
  ESPN   scoreboard (date -> event id) + summary (plays, winprobability), trimmed
  Kalshi GET /markets?event_ticker=..  (home-team contract)
         GET /series/KXNBAGAME/markets/{ticker}/candlesticks?period_interval=1   (1-min OHLC + bid/ask)
Never touches /markets/trades. Kalshi requests are spaced >= 2 s and back off on 429.

Cache: data/fv_cache/{espn,kalshi}/...   Usage: python model/fetch_fv.py [max_games]
"""
import json
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parent.parent
CACHE = ROOT / "data" / "fv_cache"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
# ESPN abbreviation -> Kalshi abbreviation
E2K = {"SA": "SAS", "GS": "GSW", "NY": "NYK", "NO": "NOP", "UTAH": "UTA", "WSH": "WAS"}
_last_kalshi = [0.0]


def get(url, params=None, kalshi=False):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    for attempt in range(8):
        if kalshi:
            wait = _last_kalshi[0] + 2.05 - time.time()
            if wait > 0:
                time.sleep(wait)
            _last_kalshi[0] = time.time()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "side-line-research"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            ra = e.headers.get("Retry-After")
            w = float(ra) if ra and ra.replace(".", "").isdigit() else min(120, 5 * 2 ** attempt)
            print(f"  HTTP {e.code} -> sleep {w:.0f}s", flush=True)
            time.sleep(w)
        except Exception as e:  # noqa: BLE001
            print(f"  {e!r} -> retry", flush=True)
            time.sleep(5 * 2 ** attempt)
    raise RuntimeError(url)


def cached(path, fn):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return json.loads(path.read_text())
    d = fn()
    path.write_text(json.dumps(d, separators=(",", ":")))
    return d


def kalshi_events():
    def fn():
        evs, cur = [], None
        for _ in range(3):
            p = {"series_ticker": "KXNBAGAME", "status": "settled", "limit": 200}
            if cur:
                p["cursor"] = cur
            d = get(f"{KALSHI}/events", p, kalshi=True)
            evs += [e["event_ticker"] for e in d["events"]]
            cur = d.get("cursor")
            if not cur:
                break
        return evs
    return cached(CACHE / "kalshi" / "events.json", fn)


def espn_scoreboard(date):  # date YYYYMMDD
    def fn():
        d = get(f"{ESPN}/scoreboard", {"dates": date})
        out = []
        for e in d["events"]:
            c = e["competitions"][0]
            t = {x["homeAway"]: x for x in c["competitors"]}
            out.append({"id": e["id"], "date": e["date"], "status": c["status"]["type"]["name"],
                        "home": E2K.get(t["home"]["team"]["abbreviation"], t["home"]["team"]["abbreviation"]),
                        "away": E2K.get(t["away"]["team"]["abbreviation"], t["away"]["team"]["abbreviation"]),
                        "home_id": t["home"]["team"]["id"], "away_id": t["away"]["team"]["id"],
                        "home_score": int(t["home"].get("score") or 0), "away_score": int(t["away"].get("score") or 0)})
        return out
    return cached(CACHE / "espn" / f"scoreboard_{date}.json", fn)


def espn_summary(eid):
    def fn():
        d = get(f"{ESPN}/summary", {"event": eid})
        plays = [{"id": p["id"], "wc": p.get("wallclock"), "per": p["period"]["number"],
                  "clk": p["clock"]["displayValue"], "sp": bool(p.get("scoringPlay")),
                  "sv": p.get("scoreValue", 0), "hs": p.get("homeScore"), "as": p.get("awayScore"),
                  "type": p.get("type", {}).get("text", ""), "team": (p.get("team") or {}).get("id"),
                  "shoot": bool(p.get("shootingPlay")), "text": p.get("text", "")[:80]}
                 for p in d.get("plays", [])]
        wp = [[w["playId"], w["homeWinPercentage"]] for w in d.get("winprobability", [])]
        return {"plays": plays, "wp": wp}
    return cached(CACHE / "espn" / f"summary_{eid}.json", fn)


def kalshi_candles(ticker, a, b):
    def fn():
        d = get(f"{KALSHI}/series/KXNBAGAME/markets/{ticker}/candlesticks",
                {"start_ts": a, "end_ts": b, "period_interval": 1}, kalshi=True)
        out = []
        for c in (d or {}).get("candlesticks", []):
            f = lambda o, k: float(o[k]) if o and o.get(k) is not None else None  # noqa: E731
            out.append([c["end_period_ts"], f(c.get("yes_bid"), "close_dollars"), f(c.get("yes_ask"), "close_dollars"),
                        f(c.get("price"), "close_dollars"), float(c.get("volume_fp") or 0)])
        return out
    return cached(CACHE / "kalshi" / f"candles_{ticker}.json", fn)


MON = {"OCT": 10, "NOV": 11, "DEC": 12}


def main():
    max_games = int(sys.argv[1]) if len(sys.argv) > 1 else 80
    evs = kalshi_events()
    games = []
    for ev in evs:
        code = ev.split("-")[1]                     # 26NOV27LALSAS
        yy, mon, dd, teams = code[:2], code[2:5], code[5:7], code[7:]
        if mon not in MON:
            continue
        date = f"20{yy}{MON[mon]:02d}{dd}"
        if date < "20261101":
            continue
        games.append((date, ev, teams[:3], teams[3:]))
    games = games[:max_games]
    index = []
    for date, ev, away, home in games:
        sb = espn_scoreboard(date)
        g = next((x for x in sb if x["home"] == home and x["away"] == away), None)
        if not g or g["status"] != "STATUS_FINAL":
            print("no espn match", ev)
            continue
        espn_summary(g["id"])
        ticker = f"{ev}-{home}"
        tip = datetime.fromisoformat(g["date"].replace("Z", "+00:00"))
        a = int((tip - timedelta(minutes=40)).timestamp())
        b = int((tip + timedelta(hours=3, minutes=40)).timestamp())
        c = kalshi_candles(ticker, a, b)
        index.append({**g, "event_ticker": ev, "ticker": ticker, "n_candles": len(c)})
        print(ev, g["id"], len(c), flush=True)
    (CACHE / "index.json").write_text(json.dumps(index, indent=0))
    print("games:", len(index))


if __name__ == "__main__":
    main()
