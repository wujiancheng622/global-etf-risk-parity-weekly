"""Reconcile scoped simulated fills and fees against the observed closing account."""
from collections import defaultdict
from datetime import datetime, time
from decimal import Decimal
import json

from .qmt_gateway import PORT, STRATEGY_ID, Stop, Wait, amount, identity, quantity
from .qmt_orders import CENT, CN, Execution, locked, save
from .sim_execution import holdings


def report(state, journal, trades, account):
    if journal["scope"] != {"port": PORT, "strategy_id": STRATEGY_ID}:
        raise Stop("Wrong order journal scope")
    day = state["plan"]["execution_date"]
    by_intent = defaultdict(list)
    seen = set()
    for trade in trades:
        key = tuple(trade.get(field) for field in ("intent_id", "order_id", "traded_id"))
        if any(value in (None, "") for value in key) or key in seen:
            raise Stop("Missing or duplicate broker trade identity")
        seen.add(key)
        by_intent[key[0]].append(trade)

    expected = dict(state["opening"]["shares"])
    expected_cash = amount(state["opening"]["cash_plus_receivable"])
    results = []
    for row in journal["legs"].values():
        leg = row["binding"]
        if leg["plan_id"] != f"weekly-{day}":
            continue
        code, side = leg["security"], leg["side"]
        sign = 1 if side == "BUY" else -1
        for attempt in row["attempts"]:
            iid = attempt.get("intent_id")
            outcome = attempt.get("outcome")
            if not identity(iid) or outcome not in ("SETTLED", "NOT_SUBMITTED", "STOP"):
                raise Wait("An order or its fee is still unresolved")
            fills = by_intent.pop(iid, [])
            if any(t.get("stock_code") != code for t in fills):
                raise Stop("Scoped trade security differs from the journal")
            volume = sum(quantity(t["traded_volume"]) for t in fills)
            if volume != attempt["filled"] or (outcome != "SETTLED" and volume):
                raise Stop("Scoped fill volume differs from the order ledger")
            gross = sum((amount(t["traded_amount"]) for t in fills), Decimal(0))
            # Filled trades need the actual final fee, never a backtest estimate.
            fee = Decimal(quantity(attempt.get("final_fee_cents"))) * CENT if volume else Decimal(0)
            expected[code] += sign * volume
            expected_cash -= sign * gross + fee
            results.append({"security": code, "side": side, "requested": attempt["request"]["volume"],
                            "filled": volume, "traded_amount": str(gross),
                            "average_price": str(gross / volume) if volume else None,
                            "settled_fee": str(fee), "outcome": outcome})
    if by_intent:
        raise Stop("Broker trades include activity outside this execution journal")
    delta = account.cash + account.dividend_receivable - expected_cash
    if holdings(account) != expected or abs(delta) > CENT:
        raise Stop("Closing cash or owned shares do not match confirmed trades and fees")
    return {"status": "RECONCILED", "date": day, "phase": state["phase"],
            "cash_difference": str(delta), "holdings": expected, "accounting_cash": str(account.cash),
            "dividend_receivable": str(account.dividend_receivable),
            "equity_with_receivables": str(account.cash + account.dividend_receivable + account.market_value),
            "total_settled_fees": str(sum((amount(row["settled_fee"]) for row in results), Decimal(0))),
            "orders": results, "submitted": 0}


def reconcile(gate, runtime, day, current):
    if gate.write or current.date() != day or current.time() < time(15):
        raise Stop("Use a read-only client after the requested trading day's close")
    state_path = runtime / f"{day.isoformat()}-execution.json"
    if not state_path.exists():
        raise Stop("No execution journal for the requested day")
    with locked(runtime / "weekly.lock"):
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if state["plan"]["execution_date"] != day.isoformat():
            raise Stop("Execution date and closing report date differ")
        order_path = runtime / "orders.json"
        # Update local observations of the same identities via GET only.
        orders = Execution(gate, order_path, now=lambda: current)
        orders.recover_pending()
        account = gate.account()
        observed = account.broker_observation_at
        close = datetime.combine(day, time(15), CN).timestamp()
        if observed is None or not close <= observed <= current.timestamp():
            raise Wait("Awaiting a same-session closing broker observation")
        if gate.intents() or account.reserved_cash or account.unsettled_sale_proceeds:
            raise Wait("Orders, fees or proceeds still pending at close")
        if order_path.exists():
            journal = json.loads(order_path.read_text(encoding="utf-8"))
        else:
            journal = {"scope": {"port": PORT, "strategy_id": STRATEGY_ID}, "legs": {}}
        trades = gate.events(day.strftime("%Y%m%d"))["trades"]
        result = report(state, journal, trades, account)
        prices = {}
        for code, shares in result["holdings"].items():
            if not shares:
                continue
            bar = gate.closing_bar(code, day.strftime("%Y%m%d"))
            stamp = amount(bar.get("time"))
            if (datetime.fromtimestamp(float(stamp / 1000), CN).date() != day
                    or not amount(bar.get("volume")) or not amount(bar.get("close"))):
                raise Wait(f"{code}: final same-day unadjusted close is unavailable")
            prices[code] = amount(bar["close"])
        mark = sum((prices[c] * result["holdings"][c] for c in prices), Decimal(0))
        if abs(mark - account.market_value) > Decimal(".10"):
            raise Wait("Broker market value does not match the final unadjusted closes")
        result["closing_prices"] = {code: str(value) for code, value in prices.items()}
        result["broker_observation_at"] = str(observed)
        save(runtime / f"{day.isoformat()}-close.json", result)
        return result
