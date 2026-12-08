"""Run one weekly plan in a dedicated 8001 simulation account."""
from dataclasses import asdict, dataclass
from datetime import date, datetime, time
from decimal import Decimal, ROUND_CEILING
from hashlib import sha256
import json
from pathlib import Path

import pandas as pd

from . import __version__
from .market import ASSETS, read_market
from .qmt_gateway import PORT, STRATEGY_ID, Stop, Wait, amount
from .qmt_orders import (CENT, CN, ETF_PRICE_TICK, Execution, Leg, Terms, buy_reserve, locked,
                         save, validated_mark, validated_order_quote)
from .strategy import scheduled_target


LOT = 100
QUOTE_AGE = 45
NEW_ORDER_END = time(14, 57)


@dataclass(frozen=True)
class Plan:
    as_of: date
    execution_date: date
    weights: dict[str, Decimal]

    @property
    def payload(self):
        return {"strategy_id": STRATEGY_ID, "port": PORT, "strategy_version": __version__,
                "as_of": self.as_of.isoformat(), "execution_date": self.execution_date.isoformat(),
                "weights": {code: str(self.weights[code]) for code in ASSETS}}

    @property
    def digest(self):
        return sha256(json.dumps(self.payload, sort_keys=True).encode("ascii")).hexdigest()

    @property
    def key(self):
        return f"weekly-{self.execution_date.isoformat()}"


def build_plan(closes, calendar, as_of):
    market = read_market(closes, calendar, pd.Timestamp(as_of))
    if market.history:
        raise Stop("Simulator signals require the four real ETF price histories")
    outcome = scheduled_target(market, pd.Timestamp(as_of))
    if outcome is None:
        return None
    day, target = outcome
    return Plan(as_of, day.date(), {code: amount(target[code]) for code in ASSETS})


def now():
    return datetime.now(CN)


def market_open(at):
    clock = at.astimezone(CN).time()
    return time(9, 30) <= clock < time(11, 30) or time(13) <= clock < NEW_ORDER_END


def holdings(account):
    return {code: account.positions[code].quantity if code in account.positions else 0 for code in ASSETS}


def fee_ceiling(shares, price):
    # Use the existing shared gateway's conservative execution reserve. Reconcile actual fees later.
    return (max(Decimal(5), shares * price * Decimal(".00015")) * Decimal("1.1")).quantize(
        CENT, ROUND_CEILING)


def affordable(cap, price, budget):
    low, high = 0, cap // LOT
    while low < high:
        mid = (low + high + 1) // 2
        shares = mid * LOT
        if buy_reserve(shares, price, fee_ceiling(shares, price)) <= budget:
            low = mid
        else:
            high = mid - 1
    return low * LOT


def lot_delta(goal, price, owned):
    return int((goal / price - owned) / LOT) * LOT


def restore(row):
    return Leg(**{**row, "starts_at": datetime.fromisoformat(row["starts_at"]),
                  "deadline": datetime.fromisoformat(row["deadline"])})


class WeeklySimulation:
    def __init__(self, plan, gate, runtime, *, clock=now):
        self.plan, self.gate, self.clock = plan, gate, clock
        self.runtime = Path(runtime)
        self.state_path = self.runtime / f"{plan.execution_date.isoformat()}-execution.json"
        self.orders = Execution(gate, self.runtime / "orders.json", now=clock)

    def mark(self, code):
        tick = self.gate.quote(code)
        return validated_mark(tick, QUOTE_AGE, at=self.clock())[0]

    def price(self, code, side):
        detail = self.gate.quote(code, detail=True)
        if (type(detail.get("VolumeMultiple")) is not int or detail["VolumeMultiple"] != 1
                or amount(detail.get("PriceTick")) != ETF_PRICE_TICK):
            raise Stop(f"{code}: unexpected ETF contract or price tick")
        tick = self.gate.quote(code)
        return validated_order_quote(detail, tick, QUOTE_AGE, side, security=code, at=self.clock())

    def leg(self, code, side, owned, size):
        day = self.plan.execution_date
        return Leg(self.plan.key, f"{side}-{code}", code, side, owned, size,
                   datetime.combine(day, time(9, 30), CN), datetime.combine(day, NEW_ORDER_END, CN),
                   None).binding()

    def _initial(self, account, marks):
        owned = holdings(account)
        if any(row.blocked for row in account.positions.values()):
            raise Stop("A scoped ETF position needs reconciliation")
        if account.reserved_cash or account.unsettled_sale_proceeds or self.gate.intents():
            raise Wait("Existing orders, reservations or sale proceeds require reconciliation")
        nav = account.cash + account.dividend_receivable + sum(owned[c] * marks[c] for c in ASSETS)
        if nav <= 0:
            raise Stop("The dedicated strategy account has no investment capital")
        goals = {code: nav * self.plan.weights[code] for code in ASSETS}
        delta = {code: lot_delta(goals[code], marks[code], owned[code]) for code in ASSETS}
        sells = [self.leg(c, "SELL", owned[c], -delta[c]) for c in ASSETS if delta[c] < 0]
        return {"plan": self.plan.payload, "digest": self.plan.digest, "phase": "SELL",
                "opening": {"shares": owned, "cash_plus_receivable": str(account.cash + account.dividend_receivable)},
                "goals": {code: str(goal) for code, goal in goals.items()},
                "legs": {"SELL": sells, "BUY": []}}, delta

    def preview(self):
        if self.gate.write:
            raise Stop("Preview requires a read-only client")
        if self.clock().date() != self.plan.execution_date or not market_open(self.clock()):
            raise Wait("Current session is outside this plan's continuous trading window")
        account = self.gate.account()
        marks = {code: self.mark(code) for code in ASSETS}
        state, _ = self._initial(account, marks)
        owned = state["opening"]["shares"]
        expected = owned.copy()
        sold = {}
        rows = []
        expires = []
        gross_sales = sale_fee_reserve = Decimal(0)
        sell_constraints = []
        for binding in state["legs"]["SELL"]:
            code, size = binding["security"], binding["volume"]
            position = account.positions[code]
            price, expiry = self.price(code, "SELL")
            proceeds = size * price
            fee = fee_ceiling(size, price)
            sold[code] = size
            expected[code] -= size
            gross_sales += proceeds
            sale_fee_reserve += fee
            expires.append(expiry)
            if position.symbol_busy or position.sellable < size:
                sell_constraints.append(code)
            rows.append({"security": code, "side": "SELL", "weight": str(self.plan.weights[code]),
                         "owned": owned[code], "estimated_delta": -size, "sellable": position.sellable,
                         "symbol_busy": position.symbol_busy, "reference_limit": str(price),
                         "reference_amount_cny": str(proceeds), "reserved_cash_cny": str(fee)})
        cash_after_sales = account.available_cash + gross_sales - sale_fee_reserve
        buys = self._buy_proposals(state, cash_after_sales, expected, sold)
        gross_buys = buy_reserve_total = Decimal(0)
        for code, (volume, price, expiry, reserve) in buys.items():
            if not volume:
                continue
            gross_buys += price * volume
            buy_reserve_total += reserve
            expires.append(expiry)
            rows.append({"security": code, "side": "BUY", "weight": str(self.plan.weights[code]),
                         "owned": owned[code], "estimated_delta": volume, "reference_limit": str(price),
                         "reference_amount_cny": str(price * volume), "reserved_cash_cny": str(reserve)})
        instant = self.clock()
        if expires and instant >= min(expires):
            raise Wait("A quote expired during the basket preview")
        return {"status": "PREVIEW", "as_of_time": instant.isoformat(), "plan_digest": self.plan.digest,
                "trading_enabled": account.trading_enabled, "available_cash": str(account.available_cash),
                "reference_total_cny": str(gross_buys), "reference_sales_cny": str(gross_sales),
                "cash_after_reservation_cny": str(cash_after_sales - buy_reserve_total),
                "legs": rows, "sell_constraints": sell_constraints,
                "buys_depend_on_confirmed_sales": bool(sold), "submitted": 0}

    def _active(self):
        return self.clock().date() == self.plan.execution_date and market_open(self.clock())

    def start(self):
        if self.state_path.exists():
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            if state["digest"] != self.plan.digest or state["plan"] != self.plan.payload:
                raise Stop("Existing execution journal belongs to a different weekly plan")
            return state
        if not self._active():
            raise Wait("Wait for continuous trading on the plan date")
        recovered = self.orders.recover_pending()
        if any(p.status not in ("DONE", "READY") for p in recovered.values()):
            raise Stop("An earlier strategy request still needs reconciliation")
        account = self.gate.account()
        if not account.trading_enabled:
            raise Stop("The 8001 strategy account is not enabled for trading")
        state, _ = self._initial(account, {c: self.mark(c) for c in ASSETS})
        save(self.state_path, state)
        return state

    def _funded_buys(self, state, account):
        sold = {r["security"]: r["volume"] for r in state["legs"]["SELL"]}
        expected = {c: n - sold.get(c, 0) for c, n in state["opening"]["shares"].items()}
        if holdings(account) != expected:
            raise Stop("Strategy positions do not match confirmed sell fills")
        return [self.leg(code, "BUY", expected[code], size)
                for code, (size, _, _, _) in self._buy_proposals(
                    state, account.available_cash, expected, sold).items() if size]

    def _buy_proposals(self, state, cash, expected, sold):
        proposals = {}
        for code in ASSETS:
            if not cash:
                break
            if code in sold:
                continue
            price, expiry = self.price(code, "BUY")
            remaining = max(Decimal(0), amount(state["goals"][code]) - expected[code] * price)
            need = max(0, lot_delta(amount(state["goals"][code]), price, expected[code]))
            size = affordable(need, price, min(cash, remaining))
            reserve = buy_reserve(size, price, fee_ceiling(size, price)) if size else Decimal(0)
            proposals[code] = size, price, expiry, reserve
            cash -= reserve
        return proposals

    def _terms(self, state, leg, account, cap):
        price, expiry = self.price(leg.security, leg.side)
        if leg.side == "SELL":
            return Terms(cap, price, fee_ceiling(cap, price), expiry)
        remaining = max(Decimal(0), amount(state["goals"][leg.security]) - holdings(account)[leg.security] * price)
        budget = min(remaining, account.available_cash)
        size = affordable(cap, price, budget)
        if not size:
            raise Wait("Current ask and available cash cannot fund the remaining lot")
        return Terms(size, price, fee_ceiling(size, price), expiry, budget)

    def step(self, state):
        phase = state["phase"]
        if phase == "DONE":
            return {"phase": "DONE", "legs": []}
        progress = []
        for row in state["legs"][phase]:
            leg = restore(row)
            price = (lambda a, cap: self._terms(state, leg, a, cap)) if self._active() else None
            event = self.orders.advance(leg, price)
            progress.append({"security": leg.security, **asdict(event)})
            if event.status == "MANUAL":
                raise Stop(f"{leg.security}: {event.reason}")
            if event.status == "UNKNOWN":
                break
        result = {"phase": phase, "legs": progress}
        if not all(row["status"] == "DONE" for row in progress) or self.gate.intents():
            return result
        account = self.gate.account()
        if account.unsettled_sale_proceeds or account.reserved_cash:
            return {**result, "waiting": "Cash, sale proceeds or fees are still reserved"}
        if phase == "SELL":
            if not self._active():
                return {**result, "waiting": "Buy sizing awaits continuous trading"}
            state["legs"]["BUY"] = self._funded_buys(state, account)
        state["phase"] = "BUY" if phase == "SELL" else "DONE"
        save(self.state_path, state)
        return {**result, "phase": state["phase"]}

    @property
    def lock_path(self):
        return self.runtime / "weekly.lock"

    def execute(self):
        if not self.gate.write or self.clock().date() != self.plan.execution_date:
            raise Stop("An approved writable client on the plan date is required")
        with locked(self.lock_path):
            state = self.start()
            return self.step(state)
