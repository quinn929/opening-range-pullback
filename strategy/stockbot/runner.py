"""Dataset assembly, multi-day replay, comparison metrics and exports."""

from __future__ import annotations

import csv
import json
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .engine import EngineConfig, ReplayEngine
from .feeds import (
    assemble_day,
    bars_by_ny_day,
    data_quality_report,
    load_cnbc_1d_chart,
    load_eodhd_1m,
    validate_bars,
)
from .model import DayData
from .scoring import cash_return, compound_return, equal_weight_open_to_close, max_drawdown, median, mppm
from .strategies import OpeningRangePullback, RelativeStrengthRotation

ROOT = Path(__file__).resolve().parents[2]
DATA_RAW = ROOT / "data" / "raw"

# Daily risk-free fraction returned by predicted.gg on a completed public
# windows sample (research/sample-window-past.json): 0.00016984127.
DAILY_RF = 0.00016984127

EODHD_FILES = {
    "VTI": "VTI.US.1m.json",
    "AAPL": "AAPL.US.1m.json",
    "MSFT": "MSFT.US.1m.json",
    "AMZN": "AMZN.US.1m.json",
    "TSLA": "TSLA.US.1m.json",
}
EODHD_BENCHMARK = "VTI"
EODHD_UNIVERSE = ["AAPL", "MSFT", "AMZN", "TSLA"]

CNBC_SYMBOLS = ["SPY", "AAPL", "NVDA", "MSFT", "AMZN", "TSLA", "VTI"]
CNBC_BENCHMARK = "SPY"
CNBC_UNIVERSE = ["AAPL", "NVDA", "MSFT", "AMZN", "TSLA"]


def load_eodhd_dataset(verbose: bool = False) -> tuple[dict[str, DayData], dict]:
    """Return complete regular sessions (all five symbols have 390 bars)."""

    per_symbol: dict[str, list] = {}
    raw_issues: dict[str, list[str]] = {}
    for symbol, filename in EODHD_FILES.items():
        bars = load_eodhd_1m(DATA_RAW / "eodhd" / filename, symbol)
        per_symbol[symbol] = bars
        raw_issues[symbol] = validate_bars(bars)

    by_day_sym: dict[str, dict[str, list]] = {}
    for symbol, bars in per_symbol.items():
        for day, rows in bars_by_ny_day(bars).items():
            by_day_sym.setdefault(day, {})[symbol] = rows

    complete_days = []
    incomplete = {}
    for day in sorted(by_day_sym):
        counts = {s: len(by_day_sym[day].get(s, [])) for s in EODHD_FILES}
        if all(c == 390 for c in counts.values()):
            complete_days.append(day)
        else:
            incomplete[day] = counts

    days: dict[str, DayData] = {}
    for day in complete_days:
        days[day] = assemble_day(day, by_day_sym[day], benchmark=EODHD_BENCHMARK, source="eodhd-demo-1m")

    info = {
        "source": "EODHD demo /api/intraday interval=1m (free demo token)",
        "symbols": list(EODHD_FILES),
        "benchmark": EODHD_BENCHMARK,
        "universe": EODHD_UNIVERSE,
        "complete_days": complete_days,
        "incomplete_days": incomplete,
        "validation_issues": {k: v for k, v in raw_issues.items() if v},
        "days": {d: data_quality_report(days[d]) for d in complete_days},
    }
    if verbose:
        print(f"loaded {len(days)} complete EODHD sessions: {complete_days[0]} .. {complete_days[-1]}")
    return days, info


def split_dev_holdout(days: list[str]) -> tuple[list[str], list[str]]:
    n = len(days)
    cut = n - n // 3  # last third (rounded down) held out
    return days[:cut], days[cut:]


def load_cnbc_day(day: str = "2026-12-21") -> DayData:
    per_symbol = {}
    for symbol in CNBC_SYMBOLS:
        bars = load_cnbc_1d_chart(DATA_RAW / "cnbc" / f"chart-1D-{symbol}.json", symbol)
        per_symbol[symbol] = bars_by_ny_day(bars).get(day, [])
    missing = {s: 390 - len(rows) for s, rows in per_symbol.items() if len(rows) != 390}
    if missing:
        raise ValueError(f"CNBC day {day} incomplete: {missing}")
    return assemble_day(day, per_symbol, benchmark=CNBC_BENCHMARK, source="cnbc-harmony-1D-1m")


def make_strategy(name: str, cfg: EngineConfig, universe: list[str], benchmark: str):
    if name == "orb":
        return OpeningRangePullback(universe, benchmark, cfg)
    if name == "rs":
        return RelativeStrengthRotation(universe, benchmark, cfg)
    raise ValueError(f"unknown strategy {name!r}")


def run_backtest(strategy_name: str, cfg: EngineConfig, day_data: list[DayData],
                 universe: list[str], benchmark: str, initial_equity: float = 100000.0) -> dict:
    cfg = replace(cfg, initial_equity=initial_equity)
    strategy = make_strategy(strategy_name, cfg, universe, benchmark)
    engine = ReplayEngine(cfg, strategy)
    rows: list[dict] = []
    for data in day_data:
        summary = engine.run_day(data)
        rows.append(summary)
        if engine.portfolio.positions or engine.pending:
            raise RuntimeError(
                f"{strategy_name} {data.day}: book not flat after flatten deadline; positions="
                f"{sorted(engine.portfolio.positions)} pending={[o.client_order_id for o in engine.pending]}"
            )
    problems = engine.reconcile()
    if problems:
        raise RuntimeError(f"reconciliation failed for {strategy_name}: {problems}")
    return {"engine": engine, "rows": rows, "config": asdict(cfg)}


def summarise_rows(rows: list[dict], initial_equity: float = 100000.0) -> dict:
    if not rows:
        return {"days": 0}
    returns = [r["return"] for r in rows]
    rfs = [DAILY_RF] * len(rows)
    equity_closes = [r["end_equity"] for r in rows]
    fills = [r["fills"] for r in rows]
    costs = [r["cost"] for r in rows]
    return {
        "days": len(rows),
        "first_day": rows[0]["day"],
        "last_day": rows[-1]["day"],
        "start_equity": round(rows[0]["start_equity"], 4),
        "end_equity": round(rows[-1]["end_equity"], 4),
        "net_pnl": round(rows[-1]["end_equity"] - rows[0]["start_equity"], 4),
        "total_return": compound_return(returns),
        "avg_daily_return": sum(returns) / len(returns),
        "median_daily_return": median(returns),
        "win_days": sum(1 for r in returns if r > 0.0),
        "mppm_gamma10": mppm(returns, rfs, 10.0, 252),
        "mppm_gamma3": mppm(returns, rfs, 3.0, 252),
        "max_drawdown_daily_close": max_drawdown([initial_equity] + equity_closes),
        "worst_intraday_drawdown": max(r["max_intraday_drawdown"] for r in rows),
        "total_fills": sum(fills),
        "mean_fills_per_day": sum(fills) / len(fills),
        "median_fills_per_day": median(fills),
        "min_fills_per_day": min(fills),
        "max_fills_per_day": max(fills),
        "days_with_ge_10_fills": sum(1 for f in fills if f >= 10),
        "total_cost_usd": round(sum(costs), 4),
        "turnover_cost_bps_of_start": sum(costs) / initial_equity * 1e4,
        "drawdown_halt_days": sum(1 for r in rows if r["drawdown_halted"]),
        "total_buys": sum(r["buys"] for r in rows),
        "total_sells": sum(r["sells"] for r in rows),
    }


def benchmark_rows(day_data: list[DayData], cfg: EngineConfig,
                   names: list[str] | None = None) -> list[dict]:
    out = []
    for data in day_data:
        ew = equal_weight_open_to_close(
            data,
            cost_multiplier=cfg.cost_multiplier,
            spread_bps=cfg.spreads_bps,
            slippage_bps=cfg.slippage_bps,
            fee_per_share=cfg.fee_per_share,
            names=names,
        )
        out.append({
            "day": data.day,
            "names": ew["names"],
            "ew_gross": ew["gross"],
            "ew_net": ew["net"],
            "cash_rf": DAILY_RF,
        })
    return out


def summarise_benchmarks(rows: list[dict], initial_equity: float = 100000.0) -> dict:
    if not rows:
        return {"days": 0}
    ew = [r["ew_net"] for r in rows]
    ewg = [r["ew_gross"] for r in rows]
    rf = [r["cash_rf"] for r in rows]
    eq_curve = []
    level = initial_equity
    for r in ew:
        level *= 1.0 + r
        eq_curve.append(level)
    return {
        "days": len(rows),
        "equal_weight_gross_total_return": compound_return(ewg),
        "equal_weight_net_total_return": compound_return(ew),
        "equal_weight_net_mppm_gamma10": mppm(ew, rf, 10.0, 252),
        "equal_weight_max_drawdown_daily_close": max_drawdown([initial_equity] + eq_curve),
        "equal_weight_avg_daily_return": sum(ew) / len(ew),
        "cash_total_return": compound_return(rf),
        "cash_mppm_gamma10": mppm(rf, rf, 10.0, 252),
        "daily_rf": DAILY_RF,
    }


def write_fills_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = ["day", "ts", "symbol", "side", "qty", "price", "fee", "reason", "client_order_id", "order_seq", "mid_at_fill"]
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            for fill in row["fills_detail"]:
                writer.writerow({"day": row["day"], **{k: fill.get(k) for k in fields if k != "day"}})


def strip_details(rows: list[dict]) -> list[dict]:
    return [{k: v for k, v in r.items() if k != "fills_detail"} for r in rows]


def run_full_comparison(out_path: Optional[Path] = None) -> dict:
    days_map, info = load_eodhd_dataset()
    # The study uses the most recent 15 complete regular sessions (10-20 range).
    all_days = sorted(days_map)[-15:]
    dev_days, hold_days = split_dev_holdout(all_days)
    phases = {"dev": dev_days, "holdout": hold_days, "all": all_days}
    base_cfg = EngineConfig()
    results: dict = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "dataset": {
            "name": "eodhd-demo-1m",
            "symbols": info["symbols"],
            "benchmark": info["benchmark"],
            "universe": info["universe"],
            "complete_days": all_days,
            "dev_days": dev_days,
            "holdout_days": hold_days,
            "validation_issue_counts": {k: len(v) for k, v in info["validation_issues"].items()},
            "incomplete_days": info["incomplete_days"],
            "quality": info["days"],
        },
        "config": asdict(base_cfg),
        "daily_rf": DAILY_RF,
        "phases": {},
    }
    fills_dir = ROOT / "reports" / "fills"
    fills_dir.mkdir(parents=True, exist_ok=True)
    for mult in (0.0, 1.0, 1.5, 2.0):
        cfg = base_cfg.scaled_costs(mult)
        tag = f"cost{mult:g}x"
        results["phases"][tag] = {}
        results["phases"][tag]["costs"] = {
            "multiplier": mult,
            "effective_fee_per_share": cfg.fee_per_share * cfg.cost_multiplier,
            "effective_slippage_bps": cfg.slippage_bps * cfg.cost_multiplier,
            "effective_spreads_bps": {
                symbol: spread * cfg.cost_multiplier
                for symbol, spread in cfg.spreads_bps.items()
            },
        }
        for phase, day_names in phases.items():
            day_data = [days_map[d] for d in day_names]
            block = {"days": day_names, "strategies": {}, "benchmarks": {}}
            for strat in ("orb", "rs"):
                run = run_backtest(strat, cfg, day_data, info["universe"], info["benchmark"])
                rows = run["rows"]
                block["strategies"][strat] = {
                    "summary": summarise_rows(rows),
                    "daily": strip_details(rows),
                }
                write_fills_csv(fills_dir / f"{tag}_{phase}_{strat}.csv", rows)
            brows = benchmark_rows(day_data, cfg)
            block["benchmarks"] = {"summary": summarise_benchmarks(brows), "daily": brows}
            results["phases"][tag][phase] = block
    # CNBC single-session cross-check with SPY as benchmark and NVDA included
    try:
        cnbc_day = load_cnbc_day("2026-12-21")
        cnbc_block = {"day": "2026-12-21", "symbols": cnbc_day.symbols, "benchmark": CNBC_BENCHMARK,
                      "universe": CNBC_UNIVERSE, "strategies": {}}
        for strat in ("orb", "rs"):
            run = run_backtest(strat, base_cfg, [cnbc_day], CNBC_UNIVERSE, CNBC_BENCHMARK)
            cnbc_block["strategies"][strat] = {"summary": summarise_rows(run["rows"]), "daily": strip_details(run["rows"])}
            write_fills_csv(fills_dir / f"cnbc-20261221_{strat}.csv", run["rows"])
        cnbc_benchmark_rows = benchmark_rows([cnbc_day], base_cfg, names=CNBC_UNIVERSE)
        cnbc_block["benchmarks"] = {
            "summary": summarise_benchmarks(cnbc_benchmark_rows),
            "daily": cnbc_benchmark_rows,
        }
        results["cnbc_single_day"] = cnbc_block
    except Exception as exc:  # keep the main report usable if the supplemental source breaks
        results["cnbc_single_day"] = {"error": repr(exc)}
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(results, indent=1), encoding="utf-8")
    return results
