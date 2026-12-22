"""The two paper strategies tested in this round.

Both read only closed one-minute bars and only emit intents. The engine
owns risk limits, order tags, fills and flattening.

1. OpeningRangePullback (main):
   * observe the first 15 regular-session bars; fix opening-range high/low
     (ORH/ORL) and the volume-weighted VWAP from the open;
   * at any later bar close, record a candidate when
       - the benchmark is above its own VWAP,
       - the stock's trailing 15-minute return beats the benchmark's,
       - the close breaks above ORH;
   * inside the next 5 bars, the stock must pull back to ORH (low <= ORH)
     and close back above it; entry is the next quote after that close;
   * exit at the next quote after a close below ORH or below VWAP, or
     after 45 minutes of holding; no pullback inside 5 bars drops the
     candidate.

2. RelativeStrengthRotation (control):
   * every 15 minutes, rank the universe by trailing 30-minute excess
     return over the benchmark;
   * enter the best two names that are above their VWAP and whose quote
     spread is acceptable;
   * exit an existing holding only when it falls out of the top three or
     closes below its VWAP (hysteresis avoids small rank churn);
   * no entries after the engine's new-entry cutoff; flatten handled by
     the engine.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Optional

from .model import Bar, DayData, EntryIntent


def compute_vwap(bars: list[Optional[Bar]]) -> list[Optional[float]]:
    """Cumulative session VWAP (typical price * volume) from the regular open."""

    out: list[Optional[float]] = []
    pv = 0.0
    vv = 0.0
    for b in bars:
        if b is not None and b.volume > 0.0:
            pv += b.typical * b.volume
            vv += b.volume
        out.append(pv / vv if vv > 0.0 else None)
    return out


def extend_vwap(
    series: dict[str, list[Optional[float]]],
    pv_by_symbol: dict[str, float],
    vv_by_symbol: dict[str, float],
    data: DayData,
    i: int,
) -> None:
    """Extend each symbol's VWAP series only through closed bar ``i``."""

    for sym in data.symbols:
        row = series.setdefault(sym, [])
        pv = float(pv_by_symbol.get(sym, 0.0))
        vv = float(vv_by_symbol.get(sym, 0.0))
        while len(row) <= i:
            idx = len(row)
            bar = data.bar_at(sym, idx)
            if bar is not None and bar.volume > 0.0:
                pv += bar.typical * bar.volume
                vv += bar.volume
            row.append(pv / vv if vv > 0.0 else None)
        pv_by_symbol[sym] = pv
        vv_by_symbol[sym] = vv


@dataclass
class Candidate:
    symbol: str
    breakout_i: int
    orh: float
    orl: float
    touched: bool = False


class OpeningRangePullback:
    name = "orb"
    display_name = "开盘区间回踩（主方案）"

    def __init__(self, universe: list[str], benchmark: str, config) -> None:
        self.universe = list(universe)
        self.benchmark = benchmark
        self.cfg = config
        self.candidates: dict[str, Candidate] = {}
        self.orh: dict[str, float] = {}
        self.orl: dict[str, float] = {}
        self.vwap: dict[str, list[Optional[float]]] = {}
        self._vwap_pv: dict[str, float] = {}
        self._vwap_vv: dict[str, float] = {}
        self.day: Optional[str] = None

    def reset_day(self, data: DayData) -> None:
        self.day = data.day
        self.candidates = {}
        self.vwap = {sym: [] for sym in data.symbols}
        self._vwap_pv = {sym: 0.0 for sym in data.symbols}
        self._vwap_vv = {sym: 0.0 for sym in data.symbols}
        self.orh = {}
        self.orl = {}

    def snapshot(self) -> dict:
        return {
            "day": self.day,
            "candidates": {s: asdict(c) for s, c in self.candidates.items()},
            "vwap": {s: list(values) for s, values in self.vwap.items()},
            "vwap_pv": dict(self._vwap_pv),
            "vwap_vv": dict(self._vwap_vv),
            "orh": dict(self.orh),
            "orl": dict(self.orl),
        }

    def restore(self, snap: dict) -> None:
        self.day = snap.get("day")
        self.candidates = {s: Candidate(**c) for s, c in snap.get("candidates", {}).items()}
        self.vwap = {s: list(values) for s, values in snap.get("vwap", {}).items()}
        self._vwap_pv = {s: float(v) for s, v in snap.get("vwap_pv", {}).items()}
        self._vwap_vv = {s: float(v) for s, v in snap.get("vwap_vv", {}).items()}
        self.orh = dict(snap.get("orh", {}))
        self.orl = dict(snap.get("orl", {}))

    # ------------------------------------------------------------------ helpers
    def _vwap_at(self, symbol: str, i: int) -> Optional[float]:
        row = self.vwap.get(symbol)
        if row is None or i < 0 or i >= len(row):
            return None
        return row[i]

    def _ret15(self, data: DayData, symbol: str, i: int) -> Optional[float]:
        b = data.bar_at(symbol, i)
        ref = data.bar_at(symbol, i - 15)
        if b is None or ref is None or ref.close <= 0.0:
            return None
        return b.close / ref.close - 1.0

    def _priority(self, data: DayData, symbol: str, i: int) -> float:
        rs = self._ret15(data, symbol, i)
        rb = self._ret15(data, self.benchmark, i)
        if rs is None or rb is None:
            return 0.0
        return rs - rb

    # ------------------------------------------------------------------- events
    def on_bar_close(self, engine, i: int, data: DayData) -> list[EntryIntent]:
        extend_vwap(self.vwap, self._vwap_pv, self._vwap_vv, data, i)
        k = self.cfg.opening_range_minutes
        if i == k - 1:
            for sym in data.symbols:
                window = data.bars.get(sym, [])[:k]
                if len(window) == k and all(bar is not None for bar in window):
                    bars = [bar for bar in window if bar is not None]
                    self.orh[sym] = max(bar.high for bar in bars)
                    self.orl[sym] = min(bar.low for bar in bars)

        # 1) exits for open positions
        for sym in list(engine.portfolio.positions):
            pos = engine.portfolio.positions[sym]
            if sym not in self.orh:
                continue
            b = data.bar_at(sym, i)
            if b is None:
                continue
            vw = self._vwap_at(sym, i)
            reason = None
            if b.close < self.orh[sym]:
                reason = "orb_close_below_orh"
            elif vw is not None and b.close < vw:
                reason = "orb_close_below_vwap"
            elif (i - pos.entry_bar + 1) >= self.cfg.max_hold_minutes_orb:
                reason = "orb_max_hold_45m"
            if reason:
                engine.request_exit(sym, reason)

        intents: list[EntryIntent] = []
        for sym in self.universe:
            b = data.bar_at(sym, i)
            if b is None or not data.is_tradable(sym, i):
                self.candidates.pop(sym, None)
                continue
            if sym in engine.portfolio.positions:
                self.candidates.pop(sym, None)
                continue

            cand = self.candidates.get(sym)
            if cand is not None:
                if i <= cand.breakout_i:
                    continue
                vw = self._vwap_at(sym, i)
                if b.close < cand.orl or (vw is not None and b.close < vw):
                    del self.candidates[sym]
                    continue
                if b.low <= cand.orh:
                    cand.touched = True
                if cand.touched and b.close > cand.orh:
                    intents.append(
                        EntryIntent(
                            symbol=sym,
                            reason="orb_pullback_reclaim",
                            priority=self._priority(data, sym, i),
                            weight=self.cfg.max_symbol_weight,
                        )
                    )
                    del self.candidates[sym]
                    continue
                if i - cand.breakout_i >= self.cfg.pullback_window_bars:
                    del self.candidates[sym]
                continue

            if i < self.cfg.opening_range_minutes or sym not in self.orh:
                continue
            fill_wall = data.session_open + timedelta(minutes=i + 1, seconds=data.feed_delay_seconds)
            if not engine.can_open_new(fill_wall):
                continue
            bench_bar = data.bar_at(self.benchmark, i)
            ret_s = self._ret15(data, sym, i)
            ret_b = self._ret15(data, self.benchmark, i)
            bench_vwap = self._vwap_at(self.benchmark, i)
            if bench_bar is None or ret_s is None or ret_b is None or bench_vwap is None:
                continue
            if bench_bar.close <= bench_vwap:
                continue
            if ret_s <= ret_b:
                continue
            if b.close <= self.orh[sym]:
                continue
            self.candidates[sym] = Candidate(
                symbol=sym,
                breakout_i=i,
                orh=self.orh[sym],
                orl=self.orl[sym],
                touched=False,
            )
        return intents


class RelativeStrengthRotation:
    name = "rs"
    display_name = "相对强度轮动（对照）"

    def __init__(self, universe: list[str], benchmark: str, config) -> None:
        self.universe = list(universe)
        self.benchmark = benchmark
        self.cfg = config
        self.vwap: dict[str, list[Optional[float]]] = {}
        self._vwap_pv: dict[str, float] = {}
        self._vwap_vv: dict[str, float] = {}
        self.day: Optional[str] = None
        self.checkpoints = 0

    def reset_day(self, data: DayData) -> None:
        self.day = data.day
        self.vwap = {sym: [] for sym in data.symbols}
        self._vwap_pv = {sym: 0.0 for sym in data.symbols}
        self._vwap_vv = {sym: 0.0 for sym in data.symbols}
        self.checkpoints = 0

    def snapshot(self) -> dict:
        return {
            "day": self.day,
            "checkpoints": self.checkpoints,
            "vwap": {s: list(values) for s, values in self.vwap.items()},
            "vwap_pv": dict(self._vwap_pv),
            "vwap_vv": dict(self._vwap_vv),
        }

    def restore(self, snap: dict) -> None:
        self.day = snap.get("day")
        self.checkpoints = int(snap.get("checkpoints", 0))
        self.vwap = {s: list(values) for s, values in snap.get("vwap", {}).items()}
        self._vwap_pv = {s: float(v) for s, v in snap.get("vwap_pv", {}).items()}
        self._vwap_vv = {s: float(v) for s, v in snap.get("vwap_vv", {}).items()}

    def _vwap_at(self, symbol: str, i: int) -> Optional[float]:
        row = self.vwap.get(symbol)
        if row is None or i < 0 or i >= len(row):
            return None
        return row[i]

    def _return_over(self, data: DayData, symbol: str, i: int, lookback: int) -> Optional[float]:
        b = data.bar_at(symbol, i)
        if b is None:
            return None
        if i - lookback >= 0:
            ref = data.bar_at(symbol, i - lookback)
            base = ref.close if ref is not None else None
        else:
            first = data.bar_at(symbol, 0)
            base = first.open if first is not None else None
        if base is None or base <= 0.0:
            return None
        return b.close / base - 1.0

    def on_bar_close(self, engine, i: int, data: DayData) -> list[EntryIntent]:
        extend_vwap(self.vwap, self._vwap_pv, self._vwap_vv, data, i)
        interval = self.cfg.rs_check_interval_minutes
        if (i + 1) % interval != 0 or (i + 1) < self.cfg.rs_lookback_minutes:
            return []
        self.checkpoints += 1
        scores: dict[str, dict] = {}
        for sym in self.universe:
            b = data.bar_at(sym, i)
            if b is None or not data.is_tradable(sym, i):
                continue
            ret = self._return_over(data, sym, i, self.cfg.rs_lookback_minutes)
            bret = self._return_over(data, self.benchmark, i, self.cfg.rs_lookback_minutes)
            if ret is None or bret is None:
                continue
            vw = self._vwap_at(sym, i)
            scores[sym] = {
                "excess": ret - bret,
                "above_vwap": bool(vw is not None and b.close > vw),
                "below_vwap": bool(vw is not None and b.close < vw),
            }
        if not scores:
            return []
        ranked = sorted(scores, key=lambda s: (-scores[s]["excess"], s))
        rank_of = {s: k + 1 for k, s in enumerate(ranked)}

        # exits: out of top-3 or below VWAP
        for sym in list(engine.portfolio.positions):
            info = scores.get(sym)
            if info is None:
                continue
            if rank_of[sym] > self.cfg.rs_exit_rank:
                engine.request_exit(sym, "rs_rank_out_of_top3")
            elif info["below_vwap"]:
                engine.request_exit(sym, "rs_close_below_vwap")

        fill_wall = data.session_open + timedelta(minutes=i + 1, seconds=data.feed_delay_seconds)
        if not engine.can_open_new(fill_wall):
            return []
        eligible = []
        for sym in ranked:
            if not scores[sym]["above_vwap"]:
                continue
            spread = engine.latest_spread_bps(sym)
            if spread is None or spread > self.cfg.rs_max_spread_bps:
                continue
            eligible.append(sym)
        top = eligible[: self.cfg.rs_holdings]
        held = set(engine.portfolio.positions)
        staying = {s for s in held if not engine.has_pending_sell(s)}
        intents: list[EntryIntent] = []
        for sym in top:
            if sym in held:
                continue
            if len(staying) + len(intents) >= self.cfg.rs_holdings:
                break
            intents.append(
                EntryIntent(
                    symbol=sym,
                    reason="rs_top2_above_vwap",
                    priority=scores[sym]["excess"],
                    weight=self.cfg.max_symbol_weight,
                )
            )
        return intents
