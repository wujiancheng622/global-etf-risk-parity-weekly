from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

from etf_risk_parity.market import ASSETS
from etf_risk_parity.qmt_gateway import PORT, STRATEGY_ID, Account, LocalGateway, Position, Stop, Unknown, Wait
from etf_risk_parity.qmt_orders import CN, Execution, Leg, Terms, validated_order_quote
from etf_risk_parity.sim import execute
from etf_risk_parity.sim_execution import Plan, WeeklySimulation
from etf_risk_parity.sim_reconcile import reconcile


DAY = datetime(2026, 11, 16, 10, 35, tzinfo=CN)
WEEK = Plan((DAY - timedelta(days=3)).date(), DAY.date(),
            dict(zip(ASSETS, map(D, (".18", ".16", ".16", ".50")))))
GOLD = ASSETS[2]


class Counter:
    port, strategy_id = PORT, STRATEGY_ID

    def __init__(self, clock, *, write=True):
        self.clock = clock
        self.write = write
        self.cash = D("1000")
        self.owned = {GOLD: 2000}
        self.room = {GOLD: 2000}
        self.pending_proceeds = D(0)
        self.posts = []
        self.views = {}
        self.fills = []
        self.drop_reply = False
        self.tick_age = 0
        self.refreshes = 0

    def account(self):
        positions = {c: Position(n, min(n, self.room.get(c, n)), D(4 * n), n + 100, n + 100,
                                 self.room.get(c, n), False, False) for c, n in self.owned.items()}
        mark = D(sum(4 * n for n in self.owned.values()))
        return Account(self.cash, self.cash - self.pending_proceeds, D(0), D(0), D(0), self.pending_proceeds,
                       D(0), mark, True, positions, D(str(self.clock().timestamp())))

    def quote(self, code, *, detail=False):
        if detail:
            return {"VolumeMultiple": 1, "PriceTick": .001, "InstrumentStatus": 0,
                    "DownStopPrice": 3.6, "UpStopPrice": 4.4}
        return {"stockStatus": 3, "openInt": 13, "time": int((self.clock().timestamp() - self.tick_age) * 1000),
                "lastPrice": 4.0, "askPrice": [4.001], "bidPrice": [3.999],
                "askVol": [1000], "bidVol": [1000]}

    def intents(self):
        return [v.copy() for v in self.views.values() if v["state"] != "DONE"]

    def order(self, iid):
        return self.views[iid].copy()

    def events(self, day):
        return {"event_day": day, "orders": [], "trades": list(self.fills)}

    def closing_bar(self, code, day):
        return {"time": int(self.clock().timestamp() * 1000), "volume": 100_000, "close": 4}

    def submit(self, request, *, before_post):
        assert self.write and before_post()
        iid = "i-" + str(len(self.posts))
        self.posts.append(request)
        self.views[iid] = {"intent_id": iid, "request_id": request["request_id"], "strategy_id": self.strategy_id,
                           "trade_day": self.clock().strftime("%Y%m%d"), "security": request["stock_code"],
                           "side": "BUY" if request["direction"] == 23 else "SELL", "quantity": request["volume"],
                           "state": "ACTIVE", "execution_pending": True, "filled": 0, "fees_confirmed": False}
        if self.drop_reply:
            raise Unknown("reply lost after send")
        return self.order(iid)

    def refresh(self, iid):
        assert self.write
        self.refreshes += 1
        return self.order(iid)

    def fill(self, iid, volume=None, *, done=True):
        view = self.views[iid]
        volume = view["quantity"] if volume is None else volume
        request = next(p for p in self.posts if p["request_id"] == view["request_id"])
        gross = (D(request["limit_price"]) * volume).quantize(D(".01"))
        sign = 1 if view["side"] == "BUY" else -1
        code = view["security"]
        self.owned[code] = self.owned.get(code, 0) + sign * volume
        self.cash -= sign * gross
        view["filled"] += volume
        if done:
            self.cash -= D(5)
            view.update(state="DONE", execution_pending=False, fees_confirmed=True, final_fee_cents=500)
        if volume:
            self.fills.append({"intent_id": iid, "order_id": iid, "traded_id": str(len(self.fills) + 1),
                               "stock_code": code, "traded_volume": volume, "traded_amount": str(gross)})


class SimulationTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.at = DAY
        self.gate = Counter(lambda: self.at)
        self.run = WeeklySimulation(WEEK, self.gate, self.root, clock=lambda: self.at)

    def test_preview_only_includes_strategy_owned_shares(self):
        self.gate.write = False
        self.gate.room[GOLD] = 700
        result = self.run.preview()
        gold = next(row for row in result["legs"] if row["security"] == GOLD)
        self.assertEqual((gold["owned"], gold["sellable"], gold["reference_limit"]), (2000, 700, "3.999"))
        self.assertTrue(result["buys_depend_on_confirmed_sales"])
        self.assertEqual(result["sell_constraints"], [GOLD])
        sales = D(result["reference_sales_cny"])
        self.assertEqual(sales, D("3.999") * 1600)
        reserves = sum(D(row["reserved_cash_cny"]) for row in result["legs"])
        self.assertEqual(D(result["cash_after_reservation_cny"]), D(1000) + sales - reserves)
        self.assertTrue(any(row["side"] == "BUY" for row in result["legs"]))
        self.assertEqual(self.gate.posts, [])
        self.assertEqual(list(self.root.iterdir()), [])
        with self.assertRaises(Stop):
            self.run.execute()

    def test_aged_pending_cancellation_gets_one_replacement_and_tracks_both(self):
        engine = Execution(self.gate, self.root / "orders.json", now=lambda: self.at)
        leg = Leg("week", "gold", GOLD, "SELL", 2000, 300,
                  DAY, DAY + timedelta(hours=2), None)
        def terms(account, cap):
            return Terms(cap, D("3.999"), D("20"), self.at + timedelta(seconds=20))
        initial = engine.advance(leg, terms).intent_id
        self.gate.views[initial].update(state="CANCEL_PENDING", reason="BROKER_ORDER_STILL_WORKING",
                                       cancel_requested_at=DAY.timestamp())
        self.gate.status = lambda: {"simulation_replacement_enabled": True}
        def replace_one(original, request, *, before_post):
            assert original == initial
            new = self.gate.submit(request, before_post=before_post)["intent_id"]
            self.gate.views[new]["simulation_replaces"] = original
            return self.gate.order(new)
        self.gate.simulation_replace = replace_one
        self.assertEqual(engine.advance(leg, terms).status, "WORKING")
        self.assertEqual(len(self.gate.posts), 1)
        self.at = DAY + timedelta(seconds=61)
        issued = engine.advance(leg, terms)
        self.assertEqual(issued.reason, "SIMULATION_REPLACEMENT_SUBMITTED")
        self.gate.fill(issued.intent_id)
        self.assertEqual(engine.advance(leg, terms).filled, 300)
        self.gate.fill(initial)
        finished = engine.advance(leg, terms)
        self.assertEqual((finished.status, finished.filled), ("MANUAL", 600))
        self.assertEqual(len(self.gate.posts), 2)

    def test_cash_opening_preview_prices_and_sizes_at_the_same_ask(self):
        self.gate.write = False
        self.gate.cash = D(500000)
        self.gate.owned = {}
        result = self.run.preview()
        self.assertEqual(result["available_cash"], "500000")
        self.assertEqual(result["submitted"], 0)
        self.assertEqual([r["security"] for r in result["legs"]], list(ASSETS))
        total = D(0)
        for row in result["legs"]:
            price, shares = D(row["reference_limit"]), row["estimated_delta"]
            self.assertEqual(price, D("4.001"))
            self.assertEqual(shares % 100, 0)
            self.assertLess(shares, int(D(500000) * WEEK.weights[row["security"]] / D(4)))
            self.assertEqual(D(row["reference_amount_cny"]), price * shares)
            total += D(row["reserved_cash_cny"])
        self.assertEqual(D(result["cash_after_reservation_cny"]), D(500000) - total)
        self.assertEqual(self.gate.posts, [])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_partial_sell_lunch_and_cash_confirmation_precede_buys_then_close(self):
        self.assertEqual(self.run.execute()["phase"], "SELL")
        first = self.gate.posts[0]
        self.assertEqual((first["direction"], first["volume"], first["limit_price"]), (24, 1600, "3.999"))
        self.gate.fill("i-0", 600, done=False)
        self.at = self.at.replace(hour=12)
        self.assertEqual(self.run.execute()["phase"], "SELL")
        self.assertEqual(len(self.gate.posts), 1)
        self.gate.fill("i-0", 0)
        self.at = self.at.replace(hour=13)
        self.run.execute()  # Confirm terminal partial fill.
        self.run.execute()  # Recompute and send only the 1,000-share remainder.
        self.assertEqual(self.gate.posts[1]["volume"], 1000)
        self.gate.fill("i-1")
        self.gate.pending_proceeds = D("3990")
        self.assertEqual(self.run.execute()["phase"], "SELL")
        self.assertEqual(len(self.gate.posts), 2)
        self.gate.pending_proceeds = D(0)
        self.assertEqual(self.run.execute()["phase"], "BUY")
        self.run.execute()
        for i, req in enumerate(self.gate.posts[2:], 2):
            self.assertEqual((req["direction"], req["limit_price"]), (23, "4.001"))
            self.gate.fill(f"i-{i}")
        self.assertEqual(self.run.execute()["phase"], "DONE")
        post_count = len(self.gate.posts)
        self.assertEqual(self.run.execute()["phase"], "DONE")
        self.assertEqual(len(self.gate.posts), post_count)

        self.at = self.at.replace(hour=15)
        self.gate.write = False
        closing = reconcile(self.gate, self.root, DAY.date(), self.at)
        self.assertEqual(closing["status"], "RECONCILED")
        self.assertEqual(D(closing["cash_difference"]), 0)
        self.assertEqual(D(closing["total_settled_fees"]), D(5 * post_count))
        self.gate.cash += D("1")
        with self.assertRaisesRegex(Stop, "Closing cash"):
            reconcile(self.gate, self.root, DAY.date(), self.at)

    def test_lost_reply_restart_recovers_original_request(self):
        self.gate.drop_reply = True
        result = self.run.execute()
        self.assertEqual(result["legs"][0]["status"], "UNKNOWN")
        request = self.gate.posts[0]["request_id"]
        resumed = WeeklySimulation(WEEK, self.gate, self.root, clock=lambda: self.at)
        recovered = resumed.execute()
        self.assertEqual(recovered["legs"][0]["request_id"], request)
        self.assertEqual(len(self.gate.posts), 1)
        other_weights = dict(zip(ASSETS, map(D, (".16", ".16", ".18", ".50"))))
        with self.assertRaisesRegex(Stop, "different weekly plan"):
            WeeklySimulation(replace(WEEK, weights=other_weights), self.gate, self.root,
                             clock=lambda: self.at).execute()

    def test_no_new_order_after_session_end_and_stale_preview(self):
        self.gate.tick_age = 90
        self.gate.write = False
        with self.assertRaisesRegex(Wait, "stale"):
            self.run.preview()
        self.gate.tick_age = 0
        self.gate.write = True
        self.run.execute()
        self.gate.fill("i-0")
        self.at = self.at.replace(hour=14, minute=58)
        self.assertEqual(self.run.execute()["phase"], "SELL")
        self.assertEqual(len(self.gate.posts), 1)

    def test_nasdaq_resumption_requires_fresh_continuous_book_in_band(self):
        code = "513100.SH"
        detail = {**self.gate.quote(code, detail=True), "InstrumentStatus": 9}
        tick = self.gate.quote(code)
        price, _ = validated_order_quote(detail, tick, 45, "BUY", security=code, at=self.at)
        self.assertEqual(price, D("4.001"))
        with self.assertRaises(Wait):
            validated_order_quote(detail, tick, 45, "BUY", security=GOLD, at=self.at)
        for invalid in ({"stockStatus": 7, "openInt": 1}, {"askVol": [0]},
                        {"time": tick["time"] - 60_000}, {"askPrice": [4.4]}):
            with self.subTest(invalid=invalid), self.assertRaises(Wait):
                validated_order_quote(detail, {**tick, **invalid}, 45, "BUY", security=code, at=self.at)

    def test_http_scope_and_read_only_guard(self):
        calls = []

        def open_request(request, timeout):
            url = urlsplit(request.full_url)
            calls.append((request.method, url.netloc, url.path))
            if url.path.endswith("overview"):
                body = {"meta": {"port": 8001, "real": False}, "strategies": [{"strategy_id": STRATEGY_ID}]}
            else:
                body = {"connected": True, "write_ready": False}
            stream = BytesIO(json.dumps(body).encode())
            stream.status = 200
            return stream

        gate = LocalGateway("test-key", opener=open_request)
        self.assertTrue(gate.status()["strategy_registered"])
        with self.assertRaisesRegex(Stop, "Read-only"):
            gate.submit({})
        self.assertEqual(calls, [("GET", "127.0.0.1:8001", "/api/v1/ops/overview"),
                                 ("GET", "127.0.0.1:8001", "/health")])

    def test_invalid_approval_never_constructs_a_writable_client(self):
        args = SimpleNamespace(closes=None, calendar=None, as_of=WEEK.as_of, approved_plan="wrong")
        with patch("etf_risk_parity.sim.build_plan", return_value=WEEK), patch(
            "etf_risk_parity.sim.LocalGateway"
        ) as gateway:
            with self.assertRaisesRegex(Stop, "approved target digest"):
                execute(args)
            gateway.assert_not_called()
