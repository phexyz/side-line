"""Position and P&L in home-YES units (one signed position on the home ticker).

Equity accounting: buying side s, q contracts at price p (price of side s):
    direction d = s (buy) or -s (sell);  yes_px = p if s == +1 else 1-p
    position += d*q ;  equity_cash -= d*q*yes_px ;  equity_cash -= fee
P&L (marked) = equity_cash + position * home_mid.  At settlement home_mid -> 1 or 0.
This is exactly Kalshi's YES/NO netting: a home-NO purchase at p equals selling home YES at 1-p.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict, field


@dataclass
class Fill:
    t: float
    side: int            # +1 home YES, -1 home NO
    action: str          # buy | sell (of `side`)
    price: float         # price of `side`
    qty: float
    fee: float
    liquidity: str       # taker | maker
    order_id: str
    trade_id: str
    play: int | None = None
    kind: str = "entry"  # entry | exit | flatten | undo

    @property
    def direction(self) -> int:
        return self.side if self.action == "buy" else -self.side

    @property
    def yes_price(self) -> float:
        return self.price if self.side == 1 else 1 - self.price

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class Ledger:
    position: float = 0.0
    cash: float = 0.0
    fees: float = 0.0
    volume: float = 0.0
    n_fills: int = 0
    seen: set = field(default_factory=set)
    fills: list = field(default_factory=list)

    def apply(self, f: Fill) -> bool:
        """Apply a fill once (dedupe by trade_id). Returns False if it was already applied."""
        if f.trade_id in self.seen:
            return False
        self.seen.add(f.trade_id)
        d = f.direction
        self.position = round(self.position + d * f.qty, 4)
        self.cash -= d * f.qty * f.yes_price + f.fee
        self.fees += f.fee
        self.volume += f.qty * f.price
        self.n_fills += 1
        self.fills.append(f)
        return True

    def pnl(self, home_mid: float | None) -> float:
        m = home_mid if home_mid is not None else 0.5
        return self.cash + self.position * m

    def exposure_usd(self, home_mid: float | None) -> float:
        """Marked value at risk of the open position (what is lost if it goes to zero)."""
        m = home_mid if home_mid is not None else 0.5
        if self.position > 0:
            return self.position * m
        return -self.position * (1 - m)

    def play_pnl(self, play: int, home_mid: float | None) -> float:
        m = home_mid if home_mid is not None else 0.5
        return sum(f.direction * f.qty * (m - f.yes_price) - f.fee for f in self.fills if f.play == play)

    def side_qty(self) -> tuple[int, float]:
        if self.position > 0:
            return 1, self.position
        if self.position < 0:
            return -1, -self.position
        return 0, 0.0
