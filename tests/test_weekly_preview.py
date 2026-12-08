from datetime import date
from unittest import TestCase

import pandas as pd

from etf_risk_parity.weekly_preview import signal_session


class WeeklyPreviewTests(TestCase):
    def test_first_open_session_after_monday_holiday(self):
        previous_friday = date(2026, 11, 27)
        tuesday = date(2026, 12, 1)
        days = pd.DatetimeIndex([previous_friday, tuesday])
        self.assertIsNone(signal_session(days[:1], date(2026, 11, 30)))
        self.assertEqual(signal_session(days, tuesday), previous_friday)
        wednesday = date(2026, 12, 2)
        self.assertIsNone(signal_session(days.append(pd.DatetimeIndex([wednesday])), wednesday))
