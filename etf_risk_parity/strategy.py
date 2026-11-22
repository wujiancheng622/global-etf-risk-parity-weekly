"""Build weekly equal-risk targets from three fixed-half virtual portfolios."""
from collections import deque

import numpy as np
import pandas as pd

from .market import ASSETS, Market


RISK_FRACTION = 0.50
RISK_WINDOW = 252
RISK_HALFLIFE = 60
_DECAY = np.exp2(np.arange(1 - RISK_WINDOW, 1) / RISK_HALFLIFE)
_DECAY /= _DECAY.sum()


def risk_parity(returns: np.ndarray) -> np.ndarray:
    centered = returns - _DECAY @ returns
    cov = (centered.T * _DECAY) @ centered
    diag = np.diag(cov)
    if not (diag > 0).all():
        raise ValueError("Risk parity requires positive variance in each virtual portfolio")
    scaled = cov / diag.mean()
    budget = 1 / len(scaled)
    weights = np.sqrt(budget / np.diag(scaled))
    for _ in range(400):
        for i in range(len(weights)):
            own = scaled[i, i]
            cross = scaled[i] @ weights - own * weights[i]
            weights[i] = (-cross + np.sqrt(cross * cross + 4 * own * budget)) / (2 * own)
        if np.max(np.abs(weights * (scaled @ weights) - budget)) < 1e-10:
            return weights / weights.sum()
    raise ValueError("Risk parity did not converge")


def _period_end(day, tomorrow, weekly_from):
    if day < weekly_from:
        return day.to_period("M") != tomorrow.to_period("M")
    return day.to_period("W-FRI") != tomorrow.to_period("W-FRI")


def target_schedule(market: Market) -> pd.DataFrame:
    """Use observation closes through each signal, with weights effective one close later."""
    count = len(ASSETS) - 1
    risky = np.full(count, RISK_FRACTION)
    safer = 1 - risky
    prior_nav = np.ones(count)
    history = deque(maxlen=RISK_WINDOW)

    # A clipped prefix can start midweek with unknown virtual holdings. The
    # first real reset makes subsequent returns exact, independent of that seed.
    exact_history = market.dates[0] == market.seed
    prefix = market.calendar.searchsorted(market.dates[0])
    if prefix:
        prior_day = market.calendar[prefix - 1]
        exact_history |= _period_end(prior_day, market.dates[0], market.weekly_from)

    first = market.dates[0]
    tomorrow = market.next_session(first)
    pending = _period_end(first, tomorrow, market.weekly_from)
    rows = []
    for day, returns in zip(market.dates[1:], market.asset_returns):
        risky *= 1 + returns[:-1]
        safer *= 1 + returns[-1]
        nav = risky + safer
        if exact_history:
            history.append(nav / prior_nav - 1)
        prior_nav = nav
        if pending:
            risky, safer = nav * RISK_FRACTION, nav * (1 - RISK_FRACTION)
            exact_history = True
        tomorrow = market.next_session(day)
        pending = tomorrow is not None and _period_end(day, tomorrow, market.weekly_from)
        if pending and tomorrow >= market.weekly_from and len(history) == RISK_WINDOW:
            risk = RISK_FRACTION * risk_parity(np.asarray(history))
            rows.append((tomorrow, day, *risk, 1 - float(risk.sum())))

    frame = pd.DataFrame(rows, columns=["date", "signal_date", *ASSETS])
    frame["date"] = pd.to_datetime(frame["date"])
    return frame.set_index("date")


def scheduled_target(market: Market, as_of: pd.Timestamp) -> tuple[pd.Timestamp, pd.Series] | None:
    if as_of != market.dates[-1]:
        raise ValueError("A closing price for every asset on --as-of is required")
    tomorrow = market.next_session(as_of)
    if tomorrow is None:
        raise ValueError("Calendar must include the next exchange session after --as-of")
    if tomorrow < market.weekly_from or not _period_end(as_of, tomorrow, market.weekly_from):
        return None
    targets = target_schedule(market)
    if tomorrow not in targets.index:
        raise ValueError("Insufficient history for a complete 252-session risk window")
    return tomorrow, targets.loc[tomorrow]
