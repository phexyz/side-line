import pytest

from app.server.book import OrderBook, QuoteHistory
from app.server.feeds import parse_scoreboard, ws_book_handler
from app.server.kalshi_client import parse_events
from app.server.paper import PaperMarket
from app.server.strategy import Quote

REST = {"orderbook_fp": {"yes_dollars": [["0.4800", "100.00"], ["0.5000", "300.00"]],
                         "no_dollars": [["0.4700", "50.00"], ["0.4900", "200.00"]]}}


def test_book_from_rest_and_sides():
    b = OrderBook.from_rest("T", REST, t=10.0)
    assert b.best_bid() == 0.50 and b.best_ask() == 0.51          # best YES ask = 1 - best NO bid
    assert b.asks(1) == [(0.51, 200.0), (0.53, 50.0)]              # buy home YES
    assert b.asks(-1) == [(0.50, 300.0), (0.52, 100.0)]            # buy home NO = lift YES bids
    assert b.bids(1)[0] == (0.50, 300.0) and b.bids(-1)[0] == (0.49, 200.0)
    b.apply_delta("no", "0.4900", -200, t=11.0)
    assert b.best_ask() == 0.53


def test_paper_ioc_share_consumption_and_resting():
    b = OrderBook.from_rest("T", REST, t=10.0)
    h = QuoteHistory()
    h.push(b.quote(10.0))
    m = PaperMarket(b, h, share=0.5)
    lots = m.ioc_buy(10.1, 1, 0.53, 1000)
    assert lots == [(100.0, 0.51), (25.0, 0.53)]
    assert m.ioc_buy(10.2, 1, 0.53, 1000) == []                   # consumed until the book updates
    assert m.ioc_buy(10.2, 1, 0.50, 10) == []                     # limit below the ask
    oid = m.place_resting(10.3, 1, 0.55, 40)
    assert m.advance(10.4) == []
    b.apply_snapshot([["0.5500", "10"]], [["0.4000", "10"]], t=12.0)
    f = m.advance(12.1)
    assert f and f[0][0] == oid and f[0][2] == 40 and f[0][4] == pytest.approx(0.18)  # maker fee ceil(.17325)
    assert m.book_age(12.5) == pytest.approx(0.5)
    m.liveness = lambda: True
    assert m.book_age(99.0) == 0.0


def test_quote_history_lookup():
    h = QuoteHistory()
    h.push(Quote(1.0, 0.40, 0.41))
    h.push(Quote(2.0, 0.40, 0.41))                                 # unchanged -> not stored
    h.push(Quote(3.0, 0.45, 0.46))
    assert h.at(2.5).ask == 0.41 and h.at(3.0).ask == 0.46 and h.at(0.5).ask == 0.41


def test_ws_handler_snapshot_delta_fill():
    b, h, got = OrderBook("T"), QuoteHistory(), []
    on = ws_book_handler("T", b, h, on_fill=got.append)
    on({"type": "orderbook_snapshot", "sid": 1, "seq": 1, "msg": {"market_ticker": "T",
        "yes_dollars_fp": [["0.6000", "10.00"]], "no_dollars_fp": [["0.3800", "5.00"]]}})
    assert b.best_bid() == 0.60 and b.best_ask() == 0.62
    on({"type": "orderbook_delta", "sid": 1, "seq": 2, "msg": {"market_ticker": "T", "price_dollars": "0.3900",
        "delta_fp": "7.00", "side": "no"}})
    assert b.best_ask() == 0.61
    on({"type": "fill", "msg": {"trade_id": "x"}})
    assert got == [{"trade_id": "x"}]


def test_parse_events_home_detection():
    ev = [{"event_ticker": "KXNBAGAME-26NOV28ORLWAS", "title": "Orlando vs Washington", "markets": [
        {"ticker": "KXNBAGAME-26NOV28ORLWAS-ORL", "yes_sub_title": "Orlando", "occurrence_datetime": "2026-11-29T01:00:00Z"},
        {"ticker": "KXNBAGAME-26NOV28ORLWAS-WAS", "yes_sub_title": "Washington", "occurrence_datetime": "2026-11-29T01:00:00Z"}]}]
    g = parse_events(ev)[0]
    assert g["home_ticker"].endswith("-WAS") and g["away_code"] == "ORL" and g["home_name"] == "Washington"


def test_parse_scoreboard_maps_codes():
    data = {"events": [{"status": {"period": 4, "clock": 95.5, "type": {"state": "in"}},
                        "competitions": [{"competitors": [
                            {"homeAway": "home", "team": {"abbreviation": "WSH"}, "score": "99"},
                            {"homeAway": "away", "team": {"abbreviation": "ORL"}, "score": "97"}]}]}]}
    gc = parse_scoreboard(data, "WAS", "ORL")
    assert gc.period == 4 and gc.seconds_left == 95.5 and gc.source == "espn" and gc.home_score == 99
    data["events"][0]["status"]["type"]["state"] = "pre"
    assert parse_scoreboard(data, "WAS", "ORL").source == "espn:pre"
    assert parse_scoreboard(data, "SAS", "LAL") is None
