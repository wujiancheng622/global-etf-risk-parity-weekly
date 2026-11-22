"""CLI for a dated allocation plan and an offline account replay."""
import argparse
from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from . import __version__
from .backtest import INITIAL_CAPITAL, backtest
from .market import ASSETS, read_market
from .strategy import scheduled_target


def _day(value):
    try:
        return pd.Timestamp(date.fromisoformat(value))
    except ValueError as error:
        raise argparse.ArgumentTypeError("Use an ISO date, for example 2026-11-13") from error


def _write_replay(result, output):
    if output.exists():
        raise ValueError("Replay output directory already exists")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent, prefix=".replay-") as staging:
        bundle = Path(staging) / "replay"
        bundle.mkdir()
        result.daily.to_csv(bundle / "daily.csv")
        result.targets.to_csv(bundle / "targets.csv")
        summary = json.dumps(result.summary, indent=2, allow_nan=False)
        (bundle / "summary.json").write_text(summary + "\n", encoding="utf-8")
        bundle.rename(output)
    print(summary)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="Calculate the dated next-close target when due")
    plan.add_argument("--as-of", type=_day, required=True)
    replay = commands.add_parser("backtest", help="Replay the weekly target on closing prices")
    replay.add_argument("--start", type=_day)
    replay.add_argument("--end", type=_day)
    replay.add_argument("--capital", type=float, default=INITIAL_CAPITAL)
    replay.add_argument("--output", type=Path, required=True)
    for command in (plan, replay):
        command.add_argument("--closes", type=Path, required=True)
        command.add_argument("--calendar", type=Path, required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            market = read_market(args.closes, args.calendar, args.as_of)
            outcome = scheduled_target(market, args.as_of)
            plan_data = {"strategy": "global-etf-risk-parity-weekly", "version": __version__,
                         "as_of": args.as_of.date().isoformat(), "status": "not_due"}
            if outcome is not None:
                execution, target = outcome
                if any(market.symbols[idx] not in ASSETS for idx in market.carriers(execution)):
                    raise ValueError("ETF plans require the four real ETF carriers")
                plan_data.update(status="ready", execution_date=execution.date().isoformat(),
                                 reference="next_session_close",
                                 weights={code: float(target[code]) for code in ASSETS})
            print(json.dumps(plan_data, indent=2, allow_nan=False))
        else:
            market = read_market(args.closes, args.calendar, args.end)
            _write_replay(backtest(market, args.start, args.capital), args.output)
    except (ValueError, OSError, ArithmeticError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
