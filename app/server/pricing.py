"""Price grid, fee math and Kalshi wire formatting for KXNBAGAME.

All prices are dollars in [0.01, 0.99] on a 1-cent grid (price_level_structure = linear_cent).

Fees (GET /series/KXNBAGAME -> fee_type quadratic_with_maker_fees, fee_multiplier 1):
    taker = ceil_cent(0.07   * C * P * (1-P))   per order
    maker = ceil_cent(0.0175 * C * P * (1-P))   per fill event
Rounding up once per order is the conservative model (API members are actually settled to $0.0001
with a rounding rebate, so real fees are <= these).
"""
from __future__ import annotations

import math

TICK = 0.01
PMIN, PMAX = 0.01, 0.99
TAKER_RATE = 0.07
MAKER_RATE = 0.0175


def floor_c(x: float) -> float:
    return math.floor(round(x * 100, 6)) / 100


def ceil_c(x: float) -> float:
    return math.ceil(round(x * 100, 6)) / 100


def clamp_price(x: float) -> float:
    return min(PMAX, max(PMIN, x))


def fee_raw(rate: float, contracts: float, price: float) -> float:
    return rate * contracts * price * (1 - price)


def taker_fee(contracts: float, price: float) -> float:
    """Single-price taker fee for one order, rounded up to the cent."""
    raw = fee_raw(TAKER_RATE, contracts, price)
    return ceil_c(raw) if raw > 0 else 0.0


def taker_fee_lots(lots) -> float:
    """Taker fee for one order that filled at several prices: lots = [(qty, price), ...]."""
    raw = sum(fee_raw(TAKER_RATE, q, p) for q, p in lots)
    return ceil_c(raw) if raw > 0 else 0.0


def maker_fee(contracts: float, price: float) -> float:
    raw = fee_raw(MAKER_RATE, contracts, price)
    return ceil_c(raw) if raw > 0 else 0.0


def fee_per_contract(price: float, rate: float = TAKER_RATE) -> float:
    """Un-rounded per-contract fee, for edge estimates."""
    return rate * price * (1 - price)


def fmt_price(p: float) -> str:
    """Kalshi V2 `price` field: dollar string on the cent grid, e.g. '0.56'."""
    c = int(round(p * 100))
    if not 1 <= c <= 99:
        raise ValueError(f"price {p} outside 0.01-0.99")
    return f"{c / 100:.2f}"


def fmt_count(n: float) -> str:
    """Kalshi V2 `count` field: fixed-point string with 2 decimals, minimum 0.01."""
    n = math.floor(round(n * 100, 6)) / 100
    if n < 0.01:
        raise ValueError(f"count {n} below 0.01")
    return f"{n:.2f}"


def side_price(home_yes_price: float, side: int) -> float:
    """Price of the side being bought: side +1 = home YES, -1 = home NO (i.e. away wins)."""
    return home_yes_price if side == 1 else 1.0 - home_yes_price
