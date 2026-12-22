"""Replay engine: risk gates, order lifecycle, ledger and persistence.

Design notes
------------
* Signals come only from closed one-minute bars. An intent emitted at the
  close of bar i is filled at the first quote of minute i+1 (mid = that
  bar's open), never at a price from inside bar i.
* The engine clock is wall time = source time + feed_delay_seconds. A quote
  whose age exceeds max_quote_age_seconds is stale: it cannot fill anything
  and no new entry can be queued while the feed is stale.
* New entries stop `stop_new_minutes_before_close` before the session close
  (15:30 ET on a normal day) and every open position is flattened at the
  first quote at or after `flatten_minutes_before_close` (15:50 ET).
* Equity is marked at the bid touch (mid - half spread). If the marked
  equity falls 0.6% below the day's high-water mark, new entries stop for
  the rest of the day.
"""

from __future__ import annotations

import copy
import math
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Optional

from .broker import PaperPortfolio
from .model import Bar, DayData, EntryIntent, Order, Quote
from .scoring import max_drawdown

ORDER_ID_RE = re.compile(r"^mf1\.([0-9a-f]{8})\.(\d+)$")

DEFAULT_SPREADS_BPS: dict[str, float] = {
    "SPY": 0.3,
    "VTI": 0.4,
    "QQQ": 0.4,
    "AAPL": 1.0,
    "MSFT": 1.0,
    "AMZN": 1.0,
    "TSLA": 1.0,
    "NVDA": 1.0,
}


@dataclass
class EngineConfig:
    initial_equity: float = 100000.0
    max_symbol_weight: float = 0.10
    max_portfolio_weight: float = 0.30
    max_positions: int = 3
    max_daily_drawdown_stop: float = 0.006
    stop_new_minutes_before_close: int = 30
    flatten_minutes_before_close: int = 10
    fee_per_share: float = 0.000003
    slippage_bps: float = 0.5
    spreads_bps: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_SPREADS_BPS))
    cost_multiplier: float = 1.0
    max_quote_age_seconds: float = 30.0
    entry_order_ttl_seconds: float = 60.0
    entry_min_weight: float = 0.05
    liquidity_cap_qty: float = 0.0
    commit8: str = "00000000"
    opening_range_minutes: int = 15
    pullback_window_bars: int = 5
    max_hold_minutes_orb: int = 45
    rs_check_interval_minutes: int = 15
    rs_lookback_minutes: int = 30
    rs_holdings: int = 2
    rs_exit_rank: int = 3
    rs_max_spread_bps: float = 3.0

    def scaled_costs(self, multiplier: float) -> "EngineConfig":
        return replace(self, cost_multiplier=multiplier)


class ReplayEngine:
    def __init__(self, cfg: EngineConfig, strategy) -> None:
        self.cfg = cfg
        self.strategy = strategy
        self.portfolio = PaperPortfolio(
            cfg.initial_equity,
            cfg.fee_per_share * cfg.cost_multiplier,
        )
        self.hwm = cfg.initial_equity
        self.day_start_equity = cfg.initial_equity
        self.halted_new = False
        self.seq = 0
        self.pending: list[Order] = []
        self.order_log: list[dict] = []
        self.events: list[dict] = []
        self.i_done = -1
        self.day: Optional[str] = None
        self.cutoff_new_time: Optional[datetime] = None
        self.flatten_time: Optional[datetime] = None
        self.last_bids: dict[str, float] = {}
        self.last_mids: dict[str, float] = {}
        self.current_quotes: dict[str, Quote] = {}
        self.current_stale = False
        self.equity_curve: list[tuple[str, float]] = []
        self.day_start_fill_index = 0
        self.unclosed: list[str] = []
        self.now: Optional[datetime] = None
        self.stats: dict[str, int] = {
            "entries": 0,
            "exits": 0,
            "blocked_entries": 0,
            "cancelled_orders": 0,
            "stale_blocks": 0,
            "drawdown_stops": 0,
            "unclosed_days": 0,
            "partial_fills": 0,
        }

    # ------------------------------------------------------------------ config
    def _spread_bps(self, symbol: str) -> float:
        return float(self.cfg.spreads_bps.get(symbol, 1.0)) * self.cfg.cost_multiplier

    def _slip_bps(self) -> float:
        return self.cfg.slippage_bps * self.cfg.cost_multiplier

    # --------------------------------------------------------------- day setup
    def start_day(self, data: DayData) -> None:
        if self.portfolio.positions or self.pending:
            raise RuntimeError("start_day requires a flat book and no pending orders")
        self.day = data.day
        self.i_done = -1
        self.day_start_equity = self.portfolio.cash
        self.hwm = self.day_start_equity
        self.halted_new = False
        self.cutoff_new_time = data.session_close - timedelta(minutes=self.cfg.stop_new_minutes_before_close)
        self.flatten_time = data.session_close - timedelta(minutes=self.cfg.flatten_minutes_before_close)
        self.last_bids = {}
        self.last_mids = {}
        self.current_quotes = {}
        self.current_stale = data.feed_delay_seconds > self.cfg.max_quote_age_seconds
        self.equity_curve = []
        self.day_start_fill_index = len(self.portfolio.fills)
        self.unclosed = []
        self.now = data.session_open + timedelta(seconds=data.feed_delay_seconds)
        self.strategy.reset_day(data)

    # --------------------------------------------------------------- questions
    def entry_block_reason(self, fill_wall_time: datetime) -> Optional[str]:
        if self.current_stale:
            return "stale_feed"
        if self.halted_new:
            return "drawdown_halt"
        if self.cutoff_new_time is None:
            return "no_session"
        if fill_wall_time >= self.cutoff_new_time:
            return "cutoff_new_entry_time"
        return None

    def can_open_new(self, fill_wall_time: datetime) -> bool:
        return self.entry_block_reason(fill_wall_time) is None

    def latest_spread_bps(self, symbol: str) -> Optional[float]:
        quote = self.current_quotes.get(symbol)
        if quote is None:
            return None
        return quote.spread_bps

    def has_pending_sell(self, symbol: str) -> bool:
        return any(o.side == "sell" and o.symbol == symbol for o in self.pending)

    def has_pending_buy(self, symbol: str) -> bool:
        return any(o.side == "buy" and o.symbol == symbol for o in self.pending)

    # ------------------------------------------------------------------ orders
    def _new_order(self, *, symbol: str, side: str, reason: str, qty: Optional[float] = None,
                   notional: Optional[float] = None) -> Order:
        self.seq += 1
        now = self.now or datetime(1970, 1, 1)
        oid = f"mf1.{self.cfg.commit8}.{self.seq}"
        expires = None
        if side == "buy":
            expires = now + timedelta(seconds=self.cfg.entry_order_ttl_seconds)
        order = Order(
            client_order_id=oid,
            seq=self.seq,
            symbol=symbol,
            side=side,
            reason=reason,
            created_at=now,
            qty=qty,
            notional=notional,
            expires_at=expires,
        )
        self.order_log.append({"event": "created", "ts": now.isoformat(), **order.as_dict()})
        return order

    def _cancel_order(self, order: Order, reason: str, wall: datetime) -> None:
        if order not in self.pending:
            return
        order.status = "cancelled"
        self.pending.remove(order)
        self.stats["cancelled_orders"] += 1
        self.order_log.append(
            {"event": "cancelled", "ts": wall.isoformat(), "client_order_id": order.client_order_id, "reason": reason}
        )

    def request_exit(self, symbol: str, reason: str) -> None:
        pos = self.portfolio.positions.get(symbol)
        if pos is None or self.has_pending_sell(symbol):
            return
        order = self._new_order(symbol=symbol, side="sell", reason=reason, qty=pos.qty)
        self.pending.append(order)

    def _queue_intents(self, intents: list[EntryIntent], fill_wall: datetime) -> None:
        if not intents:
            return
        ranked = sorted(intents, key=lambda it: (-it.priority, it.symbol))
        seen: set[str] = set()
        for intent in ranked:
            if intent.symbol in seen:
                self.stats["blocked_entries"] += 1
                self.events.append(
                    {"ts": fill_wall.isoformat(), "type": "entry_blocked", "symbol": intent.symbol,
                     "reason": "duplicate_intent_in_batch"}
                )
                continue
            seen.add(intent.symbol)
            block_reason = self.entry_block_reason(fill_wall)
            if block_reason is not None:
                self.stats["blocked_entries"] += 1
                self.events.append(
                    {"ts": fill_wall.isoformat(), "type": "entry_blocked", "symbol": intent.symbol,
                     "reason": block_reason}
                )
                continue
            if intent.symbol in self.portfolio.positions or self.has_pending_buy(intent.symbol):
                self.stats["blocked_entries"] += 1
                self.events.append(
                    {"ts": fill_wall.isoformat(), "type": "entry_blocked", "symbol": intent.symbol,
                     "reason": "duplicate_signal_or_already_held"}
                )
                continue
            equity = self.portfolio.mark_equity(self.last_bids)
            invested = self.portfolio.invested_value(self.last_bids) + sum(
                o.notional or 0.0 for o in self.pending if o.side == "buy"
            )
            room = max(0.0, self.cfg.max_portfolio_weight * equity - invested)
            notional = min(intent.weight * equity, room)
            if notional < self.cfg.entry_min_weight * equity:
                self.stats["blocked_entries"] += 1
                self.events.append(
                    {"ts": fill_wall.isoformat(), "type": "entry_blocked", "symbol": intent.symbol,
                     "reason": "portfolio_room"}
                )
                continue
            pending_buy_symbols = {o.symbol for o in self.pending if o.side == "buy" and o.symbol not in self.portfolio.positions}
            active = len(self.portfolio.positions) + len(pending_buy_symbols)
            if active >= self.cfg.max_positions:
                self.stats["blocked_entries"] += 1
                self.events.append(
                    {"ts": fill_wall.isoformat(), "type": "entry_blocked", "symbol": intent.symbol,
                     "reason": "max_positions"}
                )
                continue
            order = self._new_order(symbol=intent.symbol, side="buy", reason=intent.reason, notional=round(notional, 2))
            self.pending.append(order)

    # ------------------------------------------------------------------ quotes
    def _quote_for(self, symbol: str, bar: Bar, ts: datetime, delay_seconds: int) -> Quote:
        half = self._spread_bps(symbol) / 2.0 / 1e4
        mid = bar.open
        return Quote(
            symbol=symbol,
            ts=ts,
            bid=mid * (1.0 - half),
            ask=mid * (1.0 + half),
            bid_size=self.cfg.liquidity_cap_qty,
            ask_size=self.cfg.liquidity_cap_qty,
            source="replay:bar_open_mid",
            received_at=ts + timedelta(seconds=delay_seconds),
            tradable=True,
            currency=bar.currency,
        )

    def _quote_is_fresh(self, quote: Optional[Quote], wall: datetime) -> bool:
        if quote is None or not quote.tradable:
            return False
        age = quote.age_seconds(wall)
        return -1e-6 <= age <= self.cfg.max_quote_age_seconds

    def _process_quotes(self, i: int, T: datetime, quotes: dict[str, Quote], data: DayData) -> None:
        delay = data.feed_delay_seconds
        wall = T + timedelta(seconds=delay)
        self.now = wall
        self.current_quotes = quotes
        benchmark = getattr(self.strategy, "benchmark", None)
        if benchmark is not None:
            self.current_stale = not self._quote_is_fresh(quotes.get(benchmark), wall)
        else:
            self.current_stale = not any(self._quote_is_fresh(q, wall) for q in quotes.values())

        # risk-reducing flatten at the deadline
        if self.flatten_time is not None and wall >= self.flatten_time:
            for symbol in list(self.portfolio.positions):
                self.request_exit(symbol, "flatten_time")

        # a buy can never fill at or after the new-entry cutoff
        for order in list(self.pending):
            if order.side == "buy" and self.cutoff_new_time is not None and wall >= self.cutoff_new_time:
                self._cancel_order(order, "cutoff_new_entry_time", wall)

        sells = sorted([o for o in self.pending if o.side == "sell"], key=lambda o: o.seq)
        buys = sorted([o for o in self.pending if o.side == "buy"], key=lambda o: o.seq)
        for order in sells + buys:
            if order not in self.pending:
                continue
            if order.side == "buy" and order.expires_at is not None and wall >= order.expires_at:
                self._cancel_order(order, "entry_ttl_expired", wall)
                continue
            quote = quotes.get(order.symbol)
            if quote is None or not quote.tradable:
                continue
            if not self._quote_is_fresh(quote, wall):
                self.stats["stale_blocks"] += 1
                continue

            if order.side == "buy":
                fill = self.portfolio.execute_buy(
                    quote=quote,
                    notional=order.notional or 0.0,
                    slippage_bps=self._slip_bps(),
                    ts=wall,
                    order_seq=order.seq,
                    client_order_id=order.client_order_id,
                    reason=order.reason,
                    entry_bar=i,
                )
                if fill is None:
                    self._cancel_order(order, "not_filled", wall)
                    continue
                order.filled_qty = fill.qty
                order.avg_price = fill.price
                order.fill_ts = wall
                theoretical = (order.notional or 0.0) / fill.price
                partial = fill.qty < theoretical * 0.999
                order.status = "partially_filled" if partial else "filled"
                self.pending.remove(order)
                self.stats["entries"] += 1
                self.order_log.append(
                    {"event": "filled", "ts": wall.isoformat(), "client_order_id": order.client_order_id,
                     "symbol": order.symbol, "side": "buy", "qty": fill.qty, "price": fill.price,
                     "partial": partial}
                )
                if partial:
                    self.stats["partial_fills"] += 1
                    self.order_log.append(
                        {"event": "buy_remainder_cancelled", "ts": wall.isoformat(),
                         "client_order_id": order.client_order_id}
                    )
            else:
                fill = self.portfolio.execute_sell(
                    quote=quote,
                    symbol=order.symbol,
                    qty=order.qty or 0.0,
                    slippage_bps=self._slip_bps(),
                    ts=wall,
                    order_seq=order.seq,
                    client_order_id=order.client_order_id,
                    reason=order.reason,
                )
                if fill is None:
                    continue
                order.filled_qty += fill.qty
                order.avg_price = fill.price
                order.fill_ts = wall
                order.qty = round((order.qty or 0.0) - fill.qty, 6)
                partial = order.qty > 1e-6
                order.status = "partially_filled" if partial else "filled"
                if partial:
                    self.stats["partial_fills"] += 1
                else:
                    self.stats["exits"] += 1
                self.order_log.append(
                    {"event": "filled", "ts": wall.isoformat(), "client_order_id": order.client_order_id,
                     "symbol": order.symbol, "side": "sell", "qty": fill.qty, "price": fill.price,
                     "partial": partial, "filled_qty": order.filled_qty, "remaining_qty": order.qty}
                )
                if not partial:
                    self.pending.remove(order)

    def _mark_and_risk(self, i: int, T: datetime, data: DayData) -> None:
        wall_close = T + timedelta(seconds=60 + data.feed_delay_seconds)
        self.now = wall_close
        for symbol in data.symbols:
            bar = data.bar_at(symbol, i)
            if bar is None:
                continue
            self.last_mids[symbol] = bar.close
            half = self._spread_bps(symbol) / 2.0 / 1e4
            self.last_bids[symbol] = bar.close * (1.0 - half)
            pos = self.portfolio.positions.get(symbol)
            if pos is not None:
                pos.last_mark = self.last_bids[symbol]
        equity = self.portfolio.mark_equity(self.last_bids)
        self.equity_curve.append((wall_close.isoformat(), round(equity, 4)))
        if equity > self.hwm:
            self.hwm = equity
        if self.hwm > 0.0:
            drawdown = (self.hwm - equity) / self.hwm
            if drawdown >= self.cfg.max_daily_drawdown_stop and not self.halted_new:
                self.halted_new = True
                self.stats["drawdown_stops"] += 1
                self.events.append(
                    {"ts": wall_close.isoformat(), "type": "drawdown_halt", "drawdown": drawdown,
                     "equity": equity, "hwm": self.hwm}
                )

    # -------------------------------------------------------------------- loop
    def run_day(self, data: DayData, stop_after_bar: Optional[int] = None) -> dict:
        if self.day != data.day:
            self.start_day(data)
        n = data.minutes
        last = n - 1 if stop_after_bar is None else min(stop_after_bar, n - 1)
        for i in range(self.i_done + 1, last + 1):
            T = data.session_open + timedelta(minutes=i)
            quotes: dict[str, Quote] = {}
            for symbol in data.symbols:
                bar = data.bar_at(symbol, i)
                if bar is None or not data.is_tradable(symbol, i):
                    continue
                quotes[symbol] = self._quote_for(symbol, bar, T, data.feed_delay_seconds)
            self._process_quotes(i, T, quotes, data)
            self._mark_and_risk(i, T, data)
            intents = self.strategy.on_bar_close(self, i, data)
            wall_close = T + timedelta(seconds=60 + data.feed_delay_seconds)
            self._queue_intents(intents, wall_close)
            self.i_done = i
        if stop_after_bar is None:
            self.unclosed = sorted(self.portfolio.positions)
            if self.unclosed:
                self.stats["unclosed_days"] += 1
                self.events.append(
                    {"ts": (data.session_close + timedelta(seconds=data.feed_delay_seconds)).isoformat(),
                     "type": "unclosed_positions", "symbols": list(self.unclosed)}
                )
        return self.day_summary(data)

    def day_summary(self, data: DayData) -> dict:
        fills = self.portfolio.fills[self.day_start_fill_index:]
        buys = [f for f in fills if f.side == "buy"]
        sells = [f for f in fills if f.side == "sell"]
        end_equity = self.equity_curve[-1][1] if self.equity_curve else self.day_start_equity
        start_equity = self.day_start_equity
        net = end_equity - start_equity
        curve_values = [start_equity] + [eq for _, eq in self.equity_curve]
        completed_sell_orders = {
            f.client_order_id for f in sells if f.symbol not in self.portfolio.positions
        }
        return {
            "day": data.day,
            "start_equity": round(start_equity, 4),
            "end_equity": round(end_equity, 4),
            "net_pnl": round(net, 4),
            "return": net / start_equity if start_equity else 0.0,
            "fills": len(fills),
            "buys": len(buys),
            "sells": len(sells),
            "round_trips": len(completed_sell_orders),
            "fees": round(sum(f.fee for f in fills), 6),
            "spread_slippage": round(sum(f.spread_slippage_cost for f in fills), 6),
            "cost": round(sum(f.fee for f in fills) + sum(f.spread_slippage_cost for f in fills), 6),
            "max_intraday_drawdown": max_drawdown(curve_values),
            "exit_reasons": dict(Counter(f.reason for f in sells)),
            "entry_reasons": dict(Counter(f.reason for f in buys)),
            "drawdown_halted": self.halted_new,
            "unclosed": list(self.unclosed),
            "fills_detail": [f.as_dict() for f in fills],
        }

    # ------------------------------------------------------------- persistence
    def snapshot(self) -> dict:
        return {
            "version": 2,
            "day": self.day,
            "i_done": self.i_done,
            "seq": self.seq,
            "hwm": self.hwm,
            "day_start_equity": self.day_start_equity,
            "halted_new": self.halted_new,
            "cutoff_new_time": self.cutoff_new_time.isoformat() if self.cutoff_new_time else None,
            "flatten_time": self.flatten_time.isoformat() if self.flatten_time else None,
            "last_bids": dict(self.last_bids),
            "last_mids": dict(self.last_mids),
            "pending": [o.as_dict() for o in self.pending],
            "portfolio": self.portfolio.snapshot(),
            "strategy": self.strategy.snapshot(),
            "stats": dict(self.stats),
            "day_start_fill_index": self.day_start_fill_index,
            "equity_curve": list(self.equity_curve),
            "current_stale": self.current_stale,
            "unclosed": list(self.unclosed),
            "now": self.now.isoformat() if self.now else None,
            "order_log": copy.deepcopy(self.order_log),
            "events": copy.deepcopy(self.events),
        }

    @classmethod
    def from_snapshot(cls, snap: dict, cfg: EngineConfig, strategy) -> "ReplayEngine":
        engine = cls(cfg, strategy)
        engine.day = snap["day"]
        engine.i_done = snap["i_done"]
        engine.seq = snap["seq"]
        engine.hwm = snap["hwm"]
        engine.day_start_equity = snap["day_start_equity"]
        engine.halted_new = snap["halted_new"]
        engine.cutoff_new_time = datetime.fromisoformat(snap["cutoff_new_time"]) if snap["cutoff_new_time"] else None
        engine.flatten_time = datetime.fromisoformat(snap["flatten_time"]) if snap["flatten_time"] else None
        engine.last_bids = dict(snap["last_bids"])
        engine.last_mids = dict(snap["last_mids"])
        engine.portfolio = PaperPortfolio.restore(snap["portfolio"])
        engine.stats = {key: int(snap["stats"].get(key, 0)) for key in engine.stats}
        engine.day_start_fill_index = snap["day_start_fill_index"]
        engine.equity_curve = [tuple(x) for x in snap["equity_curve"]]
        engine.current_stale = snap["current_stale"]
        engine.unclosed = list(snap.get("unclosed", []))
        engine.now = datetime.fromisoformat(snap["now"]) if snap.get("now") else None
        engine.order_log = copy.deepcopy(snap.get("order_log", []))
        engine.events = copy.deepcopy(snap.get("events", []))
        for o in snap["pending"]:
            engine.pending.append(
                Order(
                    client_order_id=o["client_order_id"],
                    seq=o["seq"],
                    symbol=o["symbol"],
                    side=o["side"],
                    reason=o["reason"],
                    created_at=datetime.fromisoformat(o["created_at"]),
                    qty=o["qty"],
                    notional=o["notional"],
                    expires_at=datetime.fromisoformat(o["expires_at"]) if o["expires_at"] else None,
                    status=o["status"],
                    filled_qty=o["filled_qty"],
                    avg_price=o["avg_price"],
                    fill_ts=datetime.fromisoformat(o["fill_ts"]) if o["fill_ts"] else None,
                )
            )
        strategy.restore(snap["strategy"])
        return engine

    # ------------------------------------------------------------------ audit
    def reconcile(self) -> list[str]:
        problems = self.portfolio.reconcile()
        seen: dict[str, int] = {}
        for entry in self.order_log:
            if entry["event"] == "created":
                oid = entry["client_order_id"]
                m = ORDER_ID_RE.match(oid)
                if not m:
                    problems.append(f"bad client_order_id format: {oid}")
                elif m.group(1) != self.cfg.commit8:
                    problems.append(f"{oid}: commit8 differs from configured {self.cfg.commit8}")
                if oid in seen:
                    problems.append(f"duplicate client_order_id created: {oid}")
                seen[oid] = entry["seq"]
                if entry["seq"] != len(seen):
                    problems.append(f"{oid}: sequence not contiguous ({entry['seq']} vs {len(seen)})")
        for fill in self.portfolio.fills:
            if fill.client_order_id not in seen:
                problems.append(f"fill for unknown order {fill.client_order_id}")
        for sym in self.unclosed:
            if sym not in self.portfolio.positions:
                problems.append(f"{sym} listed unclosed but no position")
        return problems

    def clone_for_restart(self, snap: dict) -> "ReplayEngine":
        return ReplayEngine.from_snapshot(copy.deepcopy(snap), self.cfg, type(self.strategy)(self.strategy.universe, self.strategy.benchmark, self.cfg))
