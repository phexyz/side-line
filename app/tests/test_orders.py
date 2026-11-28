import pytest

from app.server.orders import (build_templates, entry_template, exit_template, flatten_template, make_coid,
                               yes_book, OrderTemplate)
from app.server.pricing import (fmt_count, fmt_price, maker_fee, taker_fee, taker_fee_lots, floor_c, ceil_c)

HOME = "KXNBAGAME-26NOV27LALSAS-SAS"


def test_yes_book_mapping():
    assert yes_book(1, "buy", 0.56) == ("bid", 0.56)       # buy home YES
    assert yes_book(-1, "buy", 0.44) == ("ask", 0.56)      # buy home NO at .44 = sell YES at >= .56
    assert yes_book(1, "sell", 0.60) == ("ask", 0.60)
    assert yes_book(-1, "sell", 0.40) == ("bid", 0.60)


def test_entry_body_home_and_away():
    b = entry_template(HOME, 1).body(0.66, 150, "cs-abc-e1")
    assert b == {"ticker": HOME, "side": "bid", "count": "150.00", "price": "0.66",
                 "time_in_force": "immediate_or_cancel", "self_trade_prevention_type": "maker",
                 "client_order_id": "cs-abc-e1"}
    a = entry_template(HOME, -1).body(0.38, 10, "cs-abc-e2")
    assert a["ticker"] == HOME and a["side"] == "ask" and a["price"] == "0.62"
    for k in ("action", "yes_price", "buy_max_cost", "count_fp"):   # V1-only fields must not appear
        assert k not in a


def test_exit_and_flatten_bodies():
    x = exit_template(HOME, 1).body(0.70, 100, "cs-abc-x1", expiration_time=1800000000)
    assert x["side"] == "ask" and x["price"] == "0.70" and x["time_in_force"] == "good_till_canceled"
    assert x["post_only"] is True and x["cancel_order_on_pause"] is True and x["expiration_time"] == 1800000000
    assert "reduce_only" not in x
    f = flatten_template(HOME, -1).body(0.36, 100, "cs-abc-r1")   # long YES -> buy NO <= .36 = sell YES >= .64
    assert f["side"] == "ask" and f["price"] == "0.64" and f["reduce_only"] is True
    assert f["time_in_force"] == "immediate_or_cancel"
    assert f["self_trade_prevention_type"] == "maker"     # never cancel the flatten itself on a self-cross
    with pytest.raises(ValueError):
        OrderTemplate(HOME, 1, "buy", "good_till_canceled", reduce_only=True).body(0.5, 1, "cs-a-e1")
    t = build_templates(HOME)
    assert set(t) == {"entry", "exit", "rest", "flatten"} and set(t["entry"]) == {1, -1}
    rb = t["rest"][-1].body(0.20, 50, "cs-a-b1", 1_800_000_000)      # buy NO <= 0.20 == sell YES >= 0.80
    assert rb["side"] == "ask" and rb["price"] == "0.80" and rb["post_only"] is True
    assert rb["time_in_force"] == "good_till_canceled" and rb["cancel_order_on_pause"] is True


def test_price_and_count_format():
    assert fmt_price(0.5) == "0.50" and fmt_price(0.07) == "0.07" and fmt_price(0.99) == "0.99"
    for bad in (0.0, 1.0, 0.004):
        with pytest.raises(ValueError):
            fmt_price(bad)
    assert fmt_count(12) == "12.00" and fmt_count(0.019) == "0.01"
    with pytest.raises(ValueError):
        fmt_count(0.001)


def test_client_order_id():
    assert make_coid("ab12", "f00d-3") == "cs-ab12-ef00d-3"
    with pytest.raises(ValueError):
        make_coid("ab 12", 1)
    with pytest.raises(ValueError):
        make_coid("a" * 70, 1)


def test_fee_math():
    assert taker_fee(100, 0.50) == 1.75             # 0.07*100*.25
    assert taker_fee(1, 0.50) == 0.02               # 0.0175 rounds up to the cent
    assert taker_fee(10, 0.30) == 0.15              # 0.147 -> 0.15
    assert maker_fee(100, 0.50) == 0.44             # 0.4375 -> 0.44
    assert taker_fee_lots([(100, 0.5), (100, 0.6)]) == 3.43   # 1.75 + 1.68 = 3.43
    assert taker_fee(0, 0.5) == 0.0
    assert floor_c(0.6799999) == 0.67 and floor_c(0.68) == 0.68 and ceil_c(0.1 * 6.8) == 0.68 and ceil_c(0.681) == 0.69
