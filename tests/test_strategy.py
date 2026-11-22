from unittest import TestCase

import numpy as np
import pandas as pd

from etf_risk_parity.backtest import backtest
from etf_risk_parity.market import ASSETS, Market
from etf_risk_parity.strategy import scheduled_target, target_schedule


class StrategyTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.holiday = pd.Timestamp("2025-09-05")
        cls.calendar = pd.bdate_range("2024-01-02", "2025-09-15").difference([cls.holiday])
        rng = np.random.default_rng(21)
        returns = rng.normal(size=(len(cls.calendar), len(ASSETS))) * [0.012, 0.01, 0.008, 0.002]
        cls.closes = pd.DataFrame(100 * (1 + returns).cumprod(axis=0), index=cls.calendar, columns=ASSETS)

    def test_holiday_and_future_prices(self):
        as_of = pd.Timestamp("2025-09-04")
        next_trade = pd.Timestamp("2025-09-08")
        date, plan = scheduled_target(Market(self.closes.loc[:as_of], self.calendar), as_of)
        self.assertEqual(date, next_trade)
        self.assertEqual(plan.signal_date, as_of)
        self.assertAlmostEqual(plan[ASSETS[-1]], 0.5, places=14)
        self.assertAlmostEqual(plan[list(ASSETS)].sum(), 1.0, places=14)

        changed = self.closes.copy()
        changed.loc[changed.index > as_of, ASSETS[0]] *= 2
        full_schedule = target_schedule(Market(changed, self.calendar))
        pd.testing.assert_series_equal(plan, full_schedule.loc[next_trade])
        with self.assertRaisesRegex(ValueError, "next exchange session"):
            scheduled_target(Market(self.closes.loc[:as_of], self.calendar[self.calendar <= as_of]), as_of)

    def test_trimmed_prefix_produces_the_same_current_target(self):
        as_of = pd.Timestamp("2025-09-04")
        _, original = scheduled_target(Market(self.closes.loc[:as_of], self.calendar), as_of)
        _, rolling = scheduled_target(Market(self.closes.loc["2024-08-14":as_of], self.calendar), as_of)
        pd.testing.assert_series_equal(original, rolling, check_exact=False, atol=1e-12, rtol=0)

    def test_missing_session_rejected(self):
        with self.assertRaisesRegex(ValueError, "every open session"):
            Market(self.closes.drop(index=self.calendar[10]), self.calendar)
        partial = self.closes.copy()
        partial.iloc[10, 1] = np.nan
        with self.assertRaisesRegex(ValueError, "Missing close"):
            Market(partial, self.calendar)

    def test_cash_start_values_holdings_only_after_execution(self):
        entry = pd.Timestamp("2025-09-09")
        tomorrow = pd.Timestamp("2025-09-10")
        result = backtest(Market(self.closes, self.calendar), start=entry)
        self.assertEqual(result.targets.loc[entry, "signal_date"], pd.Timestamp("2025-09-04"))
        end_of_entry = result.daily.loc[entry]
        self.assertAlmostEqual(end_of_entry.equity + end_of_entry.cost, 1_000_000.0, places=6)
        self.assertAlmostEqual(end_of_entry.equity, end_of_entry.traded, places=6)
        weights = result.targets.loc[entry, list(ASSETS)].to_numpy(dtype=float)
        subsequent_return = self.closes.loc[tomorrow].to_numpy() / self.closes.loc[entry].to_numpy() - 1
        expected = end_of_entry.equity * (1 + weights @ subsequent_return)
        self.assertAlmostEqual(result.daily.loc[tomorrow, "equity"], expected, places=6)
