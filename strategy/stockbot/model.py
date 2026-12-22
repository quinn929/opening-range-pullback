"""Data model shared by feeds, strategies, broker and engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional


@dataclass(frozen=True, slots=True)
class Bar:
    """One closed one-minute OHLCV bar.

    ts is the bar start instant (UTC, aware). The bar closes at ts + 60s.
    currency is carried so a feed mixing USD and USDT is refused.
    """

    symbol: str
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    source: str = ""
    received_at: Optional[datetime] = None
    currency: str = "USD"

    @property
    def typical(self) -> float:
        return (self.high + self.low + self.close) / 3.0

    @property
    def close_time(self) -> datetime:
        return self.ts + timedelta(seconds=60)


@dataclass(frozen=True, slots=True)
class Quote:
    """Top-of-book bid/ask at a source timestamp."""

    symbol: str
    ts: datetime
    bid: float
    ask: float
    bid_size: float = 0.0
    ask_size: float = 0.0
    source: str = ""
    received_at: Optional[datetime] = None
    tradable: bool = True
    currency: str = "USD"

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread_bps(self) -> float:
        mid = self.mid
        if mid <= 0.0:
            return float("inf")
        return (self.ask - self.bid) / mid * 1e4

    def age_seconds(self, now: datetime) -> float:
        return (now - self.ts).total_seconds()


@dataclass
class Fill:
    ts: datetime
    symbol: str
    side: str
    qty: float
    price: float
    fee: float
    client_order_id: str
    reason: str = ""
    mid_at_fill: float = 0.0
    order_seq: int = 0

    @property
    def spread_slippage_cost(self) -> float:
        signed = (self.price - self.mid_at_fill) * self.qty
        return signed if self.side == "buy" else -signed

    def as_dict(self) -> dict:
        return {
            "ts": self.ts.isoformat(),
            "symbol": self.symbol,
            "side": self.side,
            "qty": self.qty,
            "price": self.price,
            "fee": self.fee,
            "client_order_id": self.client_order_id,
            "reason": self.reason,
            "mid_at_fill": self.mid_at_fill,
            "order_seq": self.order_seq,
        }


@dataclass
class Position:
    symbol: str
    qty: float
    avg_price: float
    entry_ts: datetime
    entry_bar: int
    entry_order_id: str = ""
    stop_orh: Optional[float] = None
    stop_orl: Optional[float] = None
    last_mark: float = 0.0

    def as_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "qty": self.qty,
            "avg_price": self.avg_price,
            "entry_ts": self.entry_ts.isoformat(),
            "entry_bar": self.entry_bar,
            "entry_order_id": self.entry_order_id,
            "stop_orh": self.stop_orh,
            "stop_orl": self.stop_orl,
            "last_mark": self.last_mark,
        }


@dataclass
class Order:
    client_order_id: str
    seq: int
    symbol: str
    side: str
    reason: str
    created_at: datetime
    qty: Optional[float] = None
    notional: Optional[float] = None
    expires_at: Optional[datetime] = None
    status: str = "new"
    filled_qty: float = 0.0
    avg_price: float = 0.0
    fill_ts: Optional[datetime] = None

    def as_dict(self) -> dict:
        return {
            "client_order_id": self.client_order_id,
            "seq": self.seq,
            "symbol": self.symbol,
            "side": self.side,
            "reason": self.reason,
            "created_at": self.created_at.isoformat(),
            "qty": self.qty,
            "notional": self.notional,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "status": self.status,
            "filled_qty": self.filled_qty,
            "avg_price": self.avg_price,
            "fill_ts": self.fill_ts.isoformat() if self.fill_ts else None,
        }


@dataclass(frozen=True)
class EntryIntent:
    """A request from a strategy to open a long position at the next quote."""

    symbol: str
    reason: str
    priority: float = 0.0
    weight: float = 0.10


@dataclass
class DayData:
    """One regular NYSE session on a single America/New_York date.

    bars[symbol][i] is the bar starting at session_open + i minutes, or None
    for a missing bar (feed outage / halt). tradable[symbol][i] is False when
    the venue marks the instrument non-tradable at that minute.
    """

    day: str
    session_open: datetime
    session_close: datetime
    symbols: list[str]
    benchmark: str
    bars: dict[str, list[Optional[Bar]]]
    tradable: dict[str, list[bool]]
    feed_delay_seconds: int = 0
    source: str = ""
    notes: dict = field(default_factory=dict)

    @property
    def minutes(self) -> int:
        return int((self.session_close - self.session_open).total_seconds() // 60)

    def bar_at(self, symbol: str, index: int) -> Optional[Bar]:
        row = self.bars.get(symbol)
        if row is None or index < 0 or index >= len(row):
            return None
        return row[index]

    def is_tradable(self, symbol: str, index: int) -> bool:
        row = self.tradable.get(symbol)
        if row is None:
            return True
        if index < 0 or index >= len(row):
            return False
        return bool(row[index])
