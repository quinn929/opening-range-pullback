"""Paper broker ledger: cash, positions, fills, costs and reconciliation.

Fill model (documented assumption, see reports/DATA_SOURCES.md):
  * a strategy signal is produced only from a *closed* one-minute bar;
  * the order fills at the first quote after that bar closes (the next
    minute's bar open, used as the mid of a synthetic top-of-book quote);
  * buys pay ask * (1 + slippage), sells receive bid * (1 - slippage);
  * quoted half-spread = spread_bps / 2;
  * fee = fee_per_share * quantity, calibrated to the $0.000003/share
    observed on public predicted.gg stock fills;
  * a quote with a finite size caps the fill (partial fill). A market buy
    is IOC-like: any unfilled remainder is cancelled. A partial sell keeps
    its remainder pending.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Optional

from .model import Fill, Position, Quote


class PaperPortfolio:
    def __init__(self, starting_cash: float, fee_per_share: float = 0.000003) -> None:
        self.starting_cash = float(starting_cash)
        self.cash = float(starting_cash)
        self.fee_per_share = float(fee_per_share)
        self.positions: dict[str, Position] = {}
        self.fills: list[Fill] = []
        self.fees_paid = 0.0
        self.spread_slippage_paid = 0.0
        self.realized_pnl = 0.0
        self.buy_cost_total = 0.0
        self.sell_net_total = 0.0

    # ------------------------------------------------------------------ marks
    def mark_equity(self, bids: dict[str, float]) -> float:
        equity = self.cash
        for symbol, pos in self.positions.items():
            mark = bids.get(symbol)
            if mark is None or mark <= 0.0:
                mark = pos.last_mark if pos.last_mark > 0.0 else pos.avg_price
            equity += pos.qty * mark
        return equity

    def invested_value(self, bids: dict[str, float]) -> float:
        total = 0.0
        for symbol, pos in self.positions.items():
            mark = bids.get(symbol) or pos.last_mark or pos.avg_price
            total += pos.qty * mark
        return total

    # ------------------------------------------------------------------ fills
    def execute_buy(
        self,
        *,
        quote: Quote,
        notional: float,
        slippage_bps: float,
        ts: datetime,
        order_seq: int,
        client_order_id: str,
        reason: str,
        entry_bar: int,
        stop_orh: Optional[float] = None,
        stop_orl: Optional[float] = None,
    ) -> Optional[Fill]:
        if quote.ask <= 0.0 or notional <= 0.0:
            return None
        if quote.currency != "USD":
            raise ValueError(f"refusing non-USD quote currency {quote.currency}")
        slip = slippage_bps / 1e4
        price = quote.ask * (1.0 + slip)
        qty = math.floor(notional / price * 1e6) / 1e6
        if quote.ask_size and quote.ask_size > 0.0:
            qty = min(qty, quote.ask_size)
        affordable = math.floor(self.cash / (price + self.fee_per_share) * 1e6) / 1e6
        qty = min(qty, affordable)
        if qty <= 0.0:
            return None
        fee = qty * self.fee_per_share
        cost = qty * price + fee
        self.cash -= cost
        self.buy_cost_total += cost
        self.fees_paid += fee
        fill = Fill(
            ts=ts,
            symbol=quote.symbol,
            side="buy",
            qty=qty,
            price=price,
            fee=fee,
            client_order_id=client_order_id,
            reason=reason,
            mid_at_fill=quote.mid,
            order_seq=order_seq,
        )
        self.spread_slippage_paid += fill.spread_slippage_cost
        existing = self.positions.get(quote.symbol)
        if existing is None:
            self.positions[quote.symbol] = Position(
                symbol=quote.symbol,
                qty=qty,
                avg_price=price,
                entry_ts=ts,
                entry_bar=entry_bar,
                entry_order_id=client_order_id,
                stop_orh=stop_orh,
                stop_orl=stop_orl,
                last_mark=quote.bid,
            )
        else:  # averaging in; not used by the two strategies, kept for completeness
            new_qty = existing.qty + qty
            existing.avg_price = (existing.avg_price * existing.qty + price * qty) / new_qty
            existing.qty = new_qty
        self.fills.append(fill)
        return fill

    def execute_sell(
        self,
        *,
        quote: Quote,
        symbol: str,
        qty: float,
        slippage_bps: float,
        ts: datetime,
        order_seq: int,
        client_order_id: str,
        reason: str,
    ) -> Optional[Fill]:
        pos = self.positions.get(symbol)
        if pos is None or qty <= 0.0:
            return None
        if quote.currency != "USD":
            raise ValueError(f"refusing non-USD quote currency {quote.currency}")
        qty = min(qty, pos.qty)
        if quote.bid_size and quote.bid_size > 0.0:
            qty = min(qty, quote.bid_size)
        qty = math.floor(qty * 1e6) / 1e6
        if qty <= 0.0:
            return None
        slip = slippage_bps / 1e4
        price = quote.bid * (1.0 - slip)
        fee = qty * self.fee_per_share
        proceeds = qty * price - fee
        self.cash += proceeds
        self.sell_net_total += proceeds
        self.fees_paid += fee
        realized = (price - pos.avg_price) * qty - fee
        self.realized_pnl += realized
        fill = Fill(
            ts=ts,
            symbol=symbol,
            side="sell",
            qty=qty,
            price=price,
            fee=fee,
            client_order_id=client_order_id,
            reason=reason,
            mid_at_fill=quote.mid,
            order_seq=order_seq,
        )
        self.spread_slippage_paid += fill.spread_slippage_cost
        pos.qty = round(pos.qty - qty, 6)
        if pos.qty <= 1e-9:
            del self.positions[symbol]
        self.fills.append(fill)
        return fill

    # ------------------------------------------------------------- persistence
    def snapshot(self) -> dict:
        return {
            "starting_cash": self.starting_cash,
            "cash": self.cash,
            "fee_per_share": self.fee_per_share,
            "positions": {s: p.as_dict() for s, p in self.positions.items()},
            "fees_paid": self.fees_paid,
            "spread_slippage_paid": self.spread_slippage_paid,
            "realized_pnl": self.realized_pnl,
            "buy_cost_total": self.buy_cost_total,
            "sell_net_total": self.sell_net_total,
            "fills": [f.as_dict() for f in self.fills],
        }

    @classmethod
    def restore(cls, snap: dict) -> "PaperPortfolio":
        pf = cls(snap["starting_cash"], snap["fee_per_share"])
        pf.cash = snap["cash"]
        pf.fees_paid = snap["fees_paid"]
        pf.spread_slippage_paid = snap["spread_slippage_paid"]
        pf.realized_pnl = snap["realized_pnl"]
        pf.buy_cost_total = snap["buy_cost_total"]
        pf.sell_net_total = snap["sell_net_total"]
        for sym, p in snap["positions"].items():
            pf.positions[sym] = Position(
                symbol=sym,
                qty=p["qty"],
                avg_price=p["avg_price"],
                entry_ts=datetime.fromisoformat(p["entry_ts"]),
                entry_bar=p["entry_bar"],
                entry_order_id=p.get("entry_order_id", ""),
                stop_orh=p.get("stop_orh"),
                stop_orl=p.get("stop_orl"),
                last_mark=p.get("last_mark", 0.0),
            )
        for f in snap["fills"]:
            pf.fills.append(
                Fill(
                    ts=datetime.fromisoformat(f["ts"]),
                    symbol=f["symbol"],
                    side=f["side"],
                    qty=f["qty"],
                    price=f["price"],
                    fee=f["fee"],
                    client_order_id=f["client_order_id"],
                    reason=f.get("reason", ""),
                    mid_at_fill=f.get("mid_at_fill", 0.0),
                    order_seq=f.get("order_seq", 0),
                )
            )
        return pf

    # ----------------------------------------------------------- reconciliation
    def reconcile(self) -> list[str]:
        problems: list[str] = []
        eps = 1e-4
        expected_cash = self.starting_cash - self.buy_cost_total + self.sell_net_total
        if abs(expected_cash - self.cash) > eps:
            problems.append(f"cash drift: ledger {expected_cash:.6f} vs cash {self.cash:.6f}")
        if self.cash < -eps:
            problems.append(f"negative cash: {self.cash:.6f}")
        fill_fees = sum(f.fee for f in self.fills)
        if abs(fill_fees - self.fees_paid) > 1e-9:
            problems.append(f"fee drift: {fill_fees:.9f} vs {self.fees_paid:.9f}")
        fill_slip = sum(f.spread_slippage_cost for f in self.fills)
        if abs(fill_slip - self.spread_slippage_paid) > 1e-6:
            problems.append(f"cost drift: {fill_slip:.6f} vs {self.spread_slippage_paid:.6f}")
        qty_by_symbol: dict[str, float] = {}
        for f in self.fills:
            signed = f.qty if f.side == "buy" else -f.qty
            qty_by_symbol[f.symbol] = qty_by_symbol.get(f.symbol, 0.0) + signed
        for sym, pos in self.positions.items():
            implied = qty_by_symbol.get(sym, 0.0)
            if abs(implied - pos.qty) > 1e-6:
                problems.append(f"{sym}: position qty {pos.qty} but fills imply {implied}")
        for sym, qty in qty_by_symbol.items():
            if sym not in self.positions and abs(qty) > 1e-6:
                problems.append(f"{sym}: fills imply {qty} shares but no position is held")
            if qty < -1e-6:
                problems.append(f"{sym}: fills imply a short position {qty}")
        return problems
