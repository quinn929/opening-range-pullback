"""Market-data loading, validation and the replay day builder.

Sources used for the local study:
  * EODHD demo 1-minute intraday JSON (extended hours included; we keep
    only 09:30-15:59 America/New_York regular-session bars).
  * CNBC harmony 1D chart JSON (one trailing day of 1-minute bars, ET
    wall-clock tradeTime strings).

The loaders never touch the network; downloaded raw files live under
data/raw and their provenance is recorded next to them.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

from .model import Bar, DayData

UTC = timezone.utc
ET = ZoneInfo("America/New_York")
ALLOWED_CURRENCY = "USD"


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return dt.astimezone(UTC)


def load_eodhd_1m(path: str | Path, symbol: str) -> list[Bar]:
    """Load an EODHD /intraday 1m JSON file. Timestamps are UTC epoch seconds."""

    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"{path}: expected a JSON list, got {type(raw).__name__}")
    bars: list[Bar] = []
    for row in raw:
        ts = datetime.fromtimestamp(int(row["timestamp"]), UTC)
        vol = row.get("volume")
        bars.append(
            Bar(
                symbol=symbol,
                ts=ts,
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(vol) if vol is not None else 0.0,
                source="eodhd:demo:1m",
                currency=str(row.get("currency", "USD")),
            )
        )
    bars.sort(key=lambda b: b.ts)
    return bars


def load_cnbc_1d_chart(path: str | Path, symbol: str) -> list[Bar]:
    """Load a CNBC harmony chart-1D JSON. tradeTime is ET wall-clock."""

    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    block = raw.get("barData") or {}
    rows = block.get("priceBars") or []
    bars: list[Bar] = []
    for row in rows:
        wall = datetime.strptime(str(row["tradeTime"]), "%Y%m%d%H%M%S")
        ts = wall.replace(tzinfo=ET).astimezone(UTC)
        bars.append(
            Bar(
                symbol=symbol,
                ts=ts,
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row.get("volume") or 0.0),
                source="cnbc:harmony:1D:1m",
                currency="USD",
            )
        )
    bars.sort(key=lambda b: b.ts)
    return bars


def validate_bars(bars: Iterable[Bar]) -> list[str]:
    """Return human-readable problems; an empty list means the series is clean."""

    issues: list[str] = []
    prev_ts: Optional[datetime] = None
    seen: set[datetime] = set()
    for b in bars:
        where = f"{b.symbol}@{b.ts.isoformat()}"
        if b.ts.tzinfo is None:
            issues.append(f"{where}: timestamp is not timezone-aware")
            continue
        if b.ts.second != 0 or b.ts.microsecond != 0:
            issues.append(f"{where}: bar timestamp is not on a whole minute")
        if b.currency != ALLOWED_CURRENCY:
            issues.append(f"{where}: currency {b.currency!r} is not {ALLOWED_CURRENCY}")
        if b.ts in seen:
            issues.append(f"{where}: duplicate timestamp")
        seen.add(b.ts)
        if prev_ts is not None and b.ts <= prev_ts:
            issues.append(f"{where}: timestamps are not strictly increasing")
        prev_ts = b.ts
        vals = (b.open, b.high, b.low, b.close)
        if any((not math.isfinite(v)) or v <= 0.0 for v in vals):
            issues.append(f"{where}: non-positive or non-finite price")
            continue
        if b.high < max(b.open, b.close) or b.low > min(b.open, b.close) or b.low > b.high:
            issues.append(f"{where}: inconsistent OHLC {vals}")
        if (not math.isfinite(b.volume)) or b.volume < 0.0:
            issues.append(f"{where}: negative or non-finite volume")
    return issues


def regular_session_bar(b: Bar) -> bool:
    """True when the bar starts inside 09:30 <= t < 16:00 America/New_York."""

    local = b.ts.astimezone(ET)
    minutes = local.hour * 60 + local.minute
    return 9 * 60 + 30 <= minutes < 16 * 60


def session_bounds_utc(day: str, close_hm: tuple[int, int] = (16, 0)) -> tuple[datetime, datetime]:
    y, m, d = (int(x) for x in day.split("-"))
    open_et = datetime(y, m, d, 9, 30, tzinfo=ET)
    close_et = datetime(y, m, d, close_hm[0], close_hm[1], tzinfo=ET)
    return open_et.astimezone(UTC), close_et.astimezone(UTC)


def list_regular_days(bars: list[Bar]) -> list[str]:
    days = sorted({b.ts.astimezone(ET).date().isoformat() for b in bars if regular_session_bar(b)})
    return days


def bars_by_ny_day(bars: list[Bar]) -> dict[str, list[Bar]]:
    out: dict[str, list[Bar]] = {}
    for b in bars:
        if regular_session_bar(b):
            out.setdefault(b.ts.astimezone(ET).date().isoformat(), []).append(b)
    for day in out:
        out[day].sort(key=lambda x: x.ts)
    return out


def assemble_day(
    day: str,
    bars: dict[str, list[Bar]],
    *,
    benchmark: str,
    close_hm: tuple[int, int] = (16, 0),
    feed_delay_seconds: int = 0,
    source: str = "",
) -> DayData:
    """Align per-symbol regular-session bars onto a shared minute grid."""

    session_open, session_close = session_bounds_utc(day, close_hm)
    n = int((session_close - session_open).total_seconds() // 60)
    symbols = sorted(bars)
    if benchmark not in symbols:
        raise ValueError(f"benchmark {benchmark} missing from symbols {symbols}")
    grid: dict[str, list[Optional[Bar]]] = {}
    tradable: dict[str, list[bool]] = {}
    for sym in symbols:
        row: list[Optional[Bar]] = [None] * n
        for b in bars[sym]:
            if b.ts.tzinfo is None or b.currency != ALLOWED_CURRENCY:
                raise ValueError(f"bad bar for {sym}: {b}")
            idx = int((b.ts - session_open).total_seconds() // 60)
            offset = (b.ts - session_open).total_seconds() - idx * 60
            if offset != 0:
                raise ValueError(f"{sym} bar not minute-aligned: {b.ts}")
            if 0 <= idx < n:
                if row[idx] is not None:
                    raise ValueError(f"{sym}: duplicate bar at {b.ts}")
                row[idx] = b
        grid[sym] = row
        tradable[sym] = [True] * n
    return DayData(
        day=day,
        session_open=session_open,
        session_close=session_close,
        symbols=symbols,
        benchmark=benchmark,
        bars=grid,
        tradable=tradable,
        feed_delay_seconds=feed_delay_seconds,
        source=source,
    )


def missing_minutes(data: DayData, symbol: str) -> list[int]:
    row = data.bars.get(symbol, [])
    return [i for i in range(data.minutes) if i >= len(row) or row[i] is None]


def data_quality_report(data: DayData) -> dict:
    report: dict = {"day": data.day, "minutes": data.minutes, "symbols": {}}
    for sym in data.symbols:
        row = data.bars[sym]
        present = [b for b in row if b is not None]
        missing = missing_minutes(data, sym)
        report["symbols"][sym] = {
            "bars": len(present),
            "missing": len(missing),
            "zero_volume": sum(1 for b in present if b.volume <= 0.0),
            "first": present[0].ts.isoformat() if present else None,
            "last": present[-1].ts.isoformat() if present else None,
        }
    return report


def clone_day(
    data: DayData,
    *,
    feed_delay_seconds: Optional[int] = None,
) -> DayData:
    """Deep-ish copy so scenario tests never mutate the loaded dataset."""

    return DayData(
        day=data.day,
        session_open=data.session_open,
        session_close=data.session_close,
        symbols=list(data.symbols),
        benchmark=data.benchmark,
        bars={s: list(row) for s, row in data.bars.items()},
        tradable={s: list(row) for s, row in data.tradable.items()},
        feed_delay_seconds=data.feed_delay_seconds if feed_delay_seconds is None else feed_delay_seconds,
        source=data.source,
        notes=dict(data.notes),
    )
