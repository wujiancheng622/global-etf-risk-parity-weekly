"""Replay next-session closes with the frozen notional and fee model."""
from dataclasses import dataclass

import numpy as np
import pandas as pd

from .market import ASSETS, Market
from .strategy import target_schedule


INITIAL_CAPITAL = 1_000_000.0
COMMISSION = 0.00005
MIN_COMMISSION = 5.0
SLIPPAGE = 0.0005


@dataclass(frozen=True)
class Replay:
    daily: pd.DataFrame
    targets: pd.DataFrame
    summary: dict


def _fee_and_turnover(changes):
    amount = np.abs(changes[:-1])  # The final slot is uninvested cash.
    fee = np.maximum(MIN_COMMISSION, np.round(amount * COMMISSION, 2)) + amount * SLIPPAGE
    return np.where(amount > 1e-6, fee, 0.0).sum(), amount.sum()


def _rebalance(state, target):
    equity = state.sum()
    low, high = 0.0, equity
    # Fee-inclusive fixed point. Search the feasible side of the minimum-fee step.
    for _ in range(45):
        mid = (low + high) / 2
        fee, _ = _fee_and_turnover(target * mid - state)
        if mid + fee <= equity:
            low = mid
        else:
            high = mid
    updated = target * low
    fee, turnover = _fee_and_turnover(updated - state)
    residual = equity - updated.sum() - fee
    if residual < -1e-7:
        raise ArithmeticError("Rebalancing exceeded cash available for fees")
    updated[-1] += max(0.0, residual)
    return updated, fee, turnover


def summarize(daily):
    equity = daily.equity
    days = equity.pct_change().dropna()
    years = (equity.index[-1] - equity.index[0]).days / 365.2425
    drawdown = 1 - equity / equity.cummax()
    volatility = days.std() * np.sqrt(252) if len(days) > 1 else None
    excess = days.mean() - (1.02 ** (1 / 252) - 1)
    cagr = (equity.iloc[-1] / equity.iloc[0]) ** (1 / years) - 1
    trough = drawdown.idxmax()
    peak = equity.loc[:trough].idxmax()
    recovered = equity.loc[trough:].iloc[1:]
    recovered = recovered[recovered >= equity.loc[peak]]
    return {
        "baseline_date": equity.index[0].date().isoformat(),
        "first_trade": equity.index[1].date().isoformat(),
        "last_date": equity.index[-1].date().isoformat(),
        "initial_capital_cny": float(equity.iloc[0]),
        "final_equity_cny": float(equity.iloc[-1]),
        "net_cagr": float(cagr),
        "max_drawdown": float(drawdown.max()),
        "drawdown_peak": peak.date().isoformat(),
        "drawdown_trough": trough.date().isoformat(),
        "drawdown_recovered": None if recovered.empty else recovered.index[0].date().isoformat(),
        "annual_volatility": None if volatility is None else float(volatility),
        "sharpe_rf2": None if not volatility else float(252 * excess / volatility),
        "total_return": float(equity.iloc[-1] / equity.iloc[0] - 1),
        "total_cost_cny": float(daily.cost.sum()),
        "annual_fee_bp": float((daily.cost / equity.shift()).sum() * 10_000 / years),
        "annual_gross_turnover": float((daily.traded / equity.shift()).sum() / years),
        "target_count": int(daily.signal_rebalance.sum()),
    }


def backtest(market: Market, start: pd.Timestamp | None = None, capital: float = INITIAL_CAPITAL) -> Replay:
    if not np.isfinite(capital) or capital <= 0:
        raise ValueError("Initial capital must be finite and positive")
    schedule = target_schedule(market).loc[:market.dates[-1]]
    if schedule.empty:
        raise ValueError("No target with sufficient history and an observed execution close")
    if start is None:
        start = schedule.index[0]
    if start not in market.dates or start == market.dates[0] or start < schedule.index[0]:
        raise ValueError("Start must be an observed close on or after the first eligible target")

    # A new account can start between rebalances with the last effective target.
    opening = schedule.loc[:start].iloc[[-1]].copy()
    opening.index = pd.DatetimeIndex([start], name="date")
    targets = pd.concat([opening, schedule.loc[schedule.index > start]])
    by_day = {day: row for day, row in targets[list(ASSETS)].iterrows()}
    first = market.dates.get_loc(start)
    state = np.zeros(len(market.symbols) + 1)
    state[-1] = capital
    base = market.dates[first - 1]
    previous = market.carriers(base)
    rows = [(base, capital, 0.0, 0.0, np.nan, False)]

    for i in range(first, len(market.dates)):
        day = market.dates[i]
        held = np.flatnonzero(state[:-1] > 0)
        state[held] *= 1 + market.returns[i, held]
        active = market.carriers(day)
        weights = by_day.get(day)
        fee = turnover = 0.0
        if weights is not None or active != previous:
            target = np.zeros_like(state)
            if weights is None:
                # Switch the historical carrier without rebalancing the other sleeves.
                gross = state.sum()
                target[list(active)] = state[list(previous)] / gross
                target[-1] = state[-1] / gross
            else:
                target[list(active)] = weights.to_numpy(dtype=float)
            state, fee, turnover = _rebalance(state, target)
        equity = state.sum()
        rows.append((day, equity, fee, turnover, state[active[-1]] / equity, weights is not None))
        previous = active
    ledger = pd.DataFrame(rows, columns=["date", "equity", "cost", "traded", "bond_weight", "signal_rebalance"])
    ledger = ledger.set_index("date")
    return Replay(ledger, targets, summarize(ledger))
