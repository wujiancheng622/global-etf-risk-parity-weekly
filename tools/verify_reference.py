"""Replay the selected strategy against the original, local research ledgers."""
import argparse
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from etf_risk_parity.backtest import backtest
from etf_risk_parity.market import ASSETS, ETF_SEED, Market


def load_research(research_dir):
    sys.path.insert(0, str(research_dir / "frequency_comparison" / "extension_2026"))
    from extend_2026 import extend
    from compare_frequency import CASH, market_panel

    prices, _ = market_panel()
    prices, _ = extend(prices)
    return prices.drop(columns=CASH), research_dir / "cppi_frequency_20261121"


def verify(account, reference, sample):
    daily = pd.read_csv(reference / f"{sample}_daily.csv", header=[0, 1], parse_dates=True, index_col=0)
    frozen = daily["fixed_weekly"]
    pd.testing.assert_index_equal(account.daily.index, frozen.index)
    pd.testing.assert_series_equal(account.daily.signal_rebalance, frozen.signal_rebalance)
    pd.testing.assert_frame_equal(account.daily, frozen, check_exact=False, atol=2e-6, rtol=0)

    frozen_targets = pd.read_csv(reference / f"{sample}_targets.csv", parse_dates=["date", "signal_date"])
    frozen_targets = frozen_targets.loc[frozen_targets.variant == "fixed_weekly"].drop(columns="variant").set_index("date")
    pd.testing.assert_index_equal(account.targets.index, frozen_targets.index)
    pd.testing.assert_series_equal(account.targets.signal_date, frozen_targets.signal_date)
    np.testing.assert_allclose(account.targets[list(ASSETS)], frozen_targets[list(ASSETS)], atol=5.1e-10, rtol=0)
    return {
        "daily_rows": len(frozen),
        "target_rows": len(frozen_targets),
        "max_equity_delta_cny": float((account.daily.equity - frozen.equity).abs().max()),
        "net_cagr": account.summary["net_cagr"],
        "max_drawdown": account.summary["max_drawdown"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--research-dir", type=Path, required=True)
    parser.add_argument("--export-inputs", type=Path)
    args = parser.parse_args()
    panel, reference = load_research(args.research_dir.resolve(strict=True))
    panel.index = panel.index.rename("date")
    etf = panel.loc[ETF_SEED:, list(ASSETS)]
    history = Market(panel, panel.index)
    strict = Market(etf, panel.index)
    cases = (
        ("full", history, None),
        ("etf_execution", history, ETF_SEED),
        ("etf_signals_and_execution", strict, None),
    )
    checks = {sample: verify(backtest(market, start), reference, sample) for sample, market, start in cases}
    if args.export_inputs:
        args.export_inputs.mkdir(parents=True, exist_ok=True)
        panel.to_csv(args.export_inputs / "history_closes.csv")
        etf.to_csv(args.export_inputs / "etf_closes.csv")
        panel.index.to_frame(index=False).to_csv(args.export_inputs / "calendar.csv", index=False)
    print(json.dumps(checks, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
