"""Load dated total-return closes and the exchange trading calendar."""
from pathlib import Path

import numpy as np
import pandas as pd


ASSETS = ("515800.SH", "513100.SH", "518880.SH", "511520.SH")
PROXIES = ("H00906.CSI", "CHINABOND_POLICY_WEALTH")
ETF_SEED = pd.Timestamp("2022-11-01")
ETF_WEEKLY_FROM = pd.Timestamp("2024-01-02")
HISTORY_SEED = pd.Timestamp("2013-12-02")
HISTORY_WEEKLY_FROM = pd.Timestamp("2015-01-05")
SWITCHES = {
    ASSETS[0]: (PROXIES[0], pd.Timestamp("2020-01-02")),
    ASSETS[3]: (PROXIES[1], ETF_SEED),
}


def _check_dates(dates, label):
    if (dates.empty or dates.hasnans or dates.tz is not None or not dates.is_unique
            or not dates.is_monotonic_increasing or not dates.equals(dates.normalize())):
        raise ValueError(f"{label} must contain sorted, unique exchange dates")


class Market:
    """A contiguous price prefix on an independently supplied open-session calendar."""

    def __init__(self, prices: pd.DataFrame, calendar: pd.DatetimeIndex):
        _check_dates(prices.index, "closes")
        _check_dates(calendar, "calendar")
        fields = set(prices.columns)
        expected = set(ASSETS)
        if not prices.columns.is_unique or fields not in (expected, expected | set(PROXIES)):
            raise ValueError("Closes must contain the four ETF columns and optionally both proxy columns")
        if not prices.index.equals(calendar[(calendar >= prices.index[0]) & (calendar <= prices.index[-1])]):
            raise ValueError("Closes must cover every open session from the first to the last price date")

        self.history = fields != expected
        self.seed = HISTORY_SEED if self.history else ETF_SEED
        self.weekly_from = HISTORY_WEEKLY_FROM if self.history else ETF_WEEKLY_FROM
        self.calendar = calendar
        self.prices = prices.loc[self.seed:].astype(float)
        self.dates = self.prices.index
        if len(self.dates) < 2:
            raise ValueError(f"At least two closing dates on or after {self.seed.date()} are required")
        self.symbols = self.prices.columns.tolist()
        self.locations = {name: i for i, name in enumerate(self.symbols)}
        present = self.prices.notna().to_numpy()
        values = self.prices.to_numpy()
        if not np.all(np.isfinite(values[present]) & (values[present] > 0)):
            raise ValueError("Nonmissing prices must be finite and positive")

        self.returns = self.prices.pct_change(fill_method=None).to_numpy()
        held = np.array([self.carriers(day) for day in self.dates], dtype=int)
        marks = values[np.arange(len(self.dates))[:, None], held]
        if not np.isfinite(marks).all():
            raise ValueError("Missing close for an active asset")
        # The old carrier earns the switch day's return. The new one is bought at its close.
        self.asset_returns = self.returns[np.arange(1, len(self.dates))[:, None], held[:-1]]
        if not np.isfinite(self.asset_returns).all():
            raise ValueError("Missing close required to value a holding before rebalancing")

    def carriers(self, day: pd.Timestamp) -> tuple[int, ...]:
        names = list(ASSETS)
        if self.history:
            for i, code in enumerate(ASSETS):
                if code in SWITCHES:
                    proxy, switch = SWITCHES[code]
                    if day < switch:
                        names[i] = proxy
        return tuple(self.locations[code] for code in names)

    def next_session(self, day: pd.Timestamp) -> pd.Timestamp | None:
        position = self.calendar.searchsorted(day, side="right")
        return self.calendar[position] if position < len(self.calendar) else None


def _read_dates(values):
    return pd.DatetimeIndex(pd.to_datetime(values, format="%Y-%m-%d")).rename("date")


def read_market(closes_file: Path, calendar_file: Path, end: pd.Timestamp | None = None) -> Market:
    close = pd.read_csv(closes_file, dtype={"date": str})
    calendar = pd.read_csv(calendar_file, dtype={"date": str})
    if "date" not in close or list(calendar.columns) != ["date"]:
        raise ValueError("Closes and calendar CSVs require a date column")
    close.index = _read_dates(close.pop("date"))
    _check_dates(close.index, "closes")
    if end is not None:
        close = close.loc[:end]
    return Market(close, _read_dates(calendar.date))
