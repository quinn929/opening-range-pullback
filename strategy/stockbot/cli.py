"""Command line entry point: PYTHONPATH=engine python3 -m stockbot.cli ..."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .engine import EngineConfig
from .runner import (
    EODHD_BENCHMARK,
    EODHD_UNIVERSE,
    ROOT,
    load_cnbc_day,
    load_eodhd_dataset,
    run_backtest,
    run_full_comparison,
    split_dev_holdout,
    strip_details,
    summarise_rows,
)


def _cmd_compare(args: argparse.Namespace) -> int:
    out = Path(args.out)
    results = run_full_comparison(out)
    for tag in ("cost0x", "cost1x", "cost1.5x", "cost2x"):
        for phase in ("dev", "holdout", "all"):
            block = results["phases"][tag][phase]
            print(f"== {tag} / {phase} ({block['days'][0]}..{block['days'][-1]}, {len(block['days'])}d)")
            for strat in ("orb", "rs"):
                s = block["strategies"][strat]["summary"]
                print(
                    f"   {strat}: ret={s['total_return']*100:+.4f}% pnl=${s['net_pnl']:+.2f} "
                    f"mppm10={s['mppm_gamma10']:+.4f} fills={s['total_fills']} "
                    f"median/day={s['median_fills_per_day']} days>=10={s['days_with_ge_10_fills']} "
                    f"maxDD={s['max_drawdown_daily_close']*100:.3f}% cost=${s['total_cost_usd']}"
                )
            b = block["benchmarks"]["summary"]
            print(
                f"   equal-weight net={b['equal_weight_net_total_return']*100:+.4f}% "
                f"gross={b['equal_weight_gross_total_return']*100:+.4f}% cash={b['cash_total_return']*100:+.4f}%"
            )
    print(f"written: {out}")
    return 0


def _cmd_replay(args: argparse.Namespace) -> int:
    cfg = EngineConfig().scaled_costs(args.cost_mult)
    if args.dataset == "eodhd":
        days_map, _info = load_eodhd_dataset()
        days = sorted(days_map)[-15:]
        dev, hold = split_dev_holdout(days)
        chosen = {"dev": dev, "holdout": hold, "all": days}[args.phase]
        day_data = [days_map[d] for d in chosen]
        universe, benchmark = EODHD_UNIVERSE, EODHD_BENCHMARK
    else:
        day_data = [load_cnbc_day(args.day)]
        universe, benchmark = ["AAPL", "NVDA", "MSFT", "AMZN", "TSLA"], "SPY"
    run = run_backtest(args.strategy, cfg, day_data, universe, benchmark)
    summary = summarise_rows(run["rows"])
    print(json.dumps({"strategy": args.strategy, "cost_multiplier": args.cost_mult, "summary": summary}, indent=1))
    for row in strip_details(run["rows"]):
        print(row["day"], f"fills={row['fills']}", f"ret={row['return']*100:+.3f}%",
              f"pnl=${row['net_pnl']:+.2f}", f"maxDD={row['max_intraday_drawdown']*100:.3f}%",
              f"cost=${row['cost']:.2f}", json.dumps(row["exit_reasons"]))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="stockbot")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("compare", help="run both strategies on dev/holdout/all at 1x and 2x costs")
    p.add_argument("--out", default=str(ROOT / "reports" / "results.json"))
    p.set_defaults(func=_cmd_compare)

    p = sub.add_parser("replay", help="replay one strategy and print per-day rows")
    p.add_argument("--strategy", choices=["orb", "rs"], default="orb")
    p.add_argument("--phase", choices=["dev", "holdout", "all"], default="all")
    p.add_argument("--dataset", choices=["eodhd", "cnbc"], default="eodhd")
    p.add_argument("--day", default="2026-12-21")
    p.add_argument("--cost-mult", type=float, default=1.0)
    p.set_defaults(func=_cmd_replay)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
