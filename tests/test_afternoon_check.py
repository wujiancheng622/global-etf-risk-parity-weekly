from unittest import TestCase

from etf_risk_parity.afternoon_check import position_status
from etf_risk_parity.qmt_gateway import Stop


class AfternoonCheckTests(TestCase):
    def test_pending_and_confirmed_partial_orders_stay_distinct(self):
        binding = dict(plan_id="weekly-test", security="513100.SH", side="SELL", volume=900)
        row = dict(binding=binding, attempts=[dict(filled=300)])
        journal = {"legs": {"sell": row}}
        self.assertEqual(position_status(journal, "weekly-test"), [
            dict(security="513100.SH", side="SELL", remaining=600, unresolved=True)
        ])
        row["attempts"][0]["outcome"] = "SETTLED"
        self.assertFalse(position_status(journal, "weekly-test")[0]["unresolved"])
        row["attempts"].append(dict(filled=600, outcome="SETTLED"))
        self.assertEqual(position_status(journal, "weekly-test"), [])
        row["attempts"][-1]["outcome"] = "STOP"
        with self.assertRaises(Stop):
            position_status(journal, "weekly-test")
