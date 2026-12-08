"""Authorized 8001-only continuation of the weekly 513100 order."""
from dataclasses import asdict
from datetime import date, time
from decimal import Decimal
import json
import os
from pathlib import Path

from .market import ASSETS
from .qmt_gateway import LocalGateway, Stop, Unknown, Wait, amount
from .qmt_orders import locked, save
from .sim import RUNTIME, TOKEN
from .sim_execution import WeeklySimulation, build_plan, holdings, lot_delta, market_open, now, restore
from .weekly_preview import _hashes, run as make_preview


CODE = "513100.SH"
START = date(2026, 11, 30)
PREVIEWS = Path("runs/weekly_preview")


def run():
    current = now()
    day = current.date()
    if day < START or current.time() < time(10, 30) or not market_open(current):
        return {"status": "WAIT_FOR_WINDOW"}
    root = PREVIEWS / day.isoformat()
    if (root / "nasdaq_continuation_result.json").is_file():
        return {"status": "ALREADY_TRADED", "security": CODE}
    token = os.environ[TOKEN]
    reader = LocalGateway(token)
    result = make_preview(reader, Path("inputs/first_20261123"), PREVIEWS, START)
    if result["status"] == "NOT_DUE":
        return result
    receipt = json.loads((root / "market_receipt.json").read_text(encoding="utf-8"))
    if _hashes(root) != receipt["input_sha256"] or receipt["execution_date"] != str(day):
        raise Stop("Today's weekly market inputs did not verify")
    plan = build_plan(root / "etf_closes.csv", root / "calendar.csv", date.fromisoformat(receipt["signal_date"]))
    if plan is None or plan.execution_date != day:
        raise Stop("The weekly schedule does not authorize an order today")
    g = LocalGateway(token, write=True)
    g.require_simulator(writing=True)
    s = WeeklySimulation(plan, g, RUNTIME)
    with locked(s.lock_path):
        existing = [row for row in s.orders._load()["legs"].values()
                    if row["binding"]["plan_id"] == plan.key and row["binding"]["security"] == CODE]
        if len(existing) > 1:
            raise Stop("More than one Nasdaq execution leg needs review")
        events = g.events(day.strftime("%Y%m%d"))
        if existing:
            leg = restore(existing[0]["binding"])
        else:
            if any(row.get("stock_code") == CODE for row in events["orders"] + events["trades"]):
                return {"status": "ALREADY_TRADED", "security": CODE}
            a = g.account()
            if g.intents() or a.reserved_cash or a.unsettled_sale_proceeds:
                raise Wait("Other strategy requests or proceeds need reconciliation first")
            marks = {c: s.mark(c) for c in ASSETS}
            state, _ = s._initial(a, marks)
            owned = holdings(a)[CODE]
            goal = amount(state["goals"][CODE])
            delta = lot_delta(goal, marks[CODE], owned)
            if not delta:
                return {"status": "NO_TRADE", "security": CODE}
            leg = restore(s.leg(CODE, "SELL" if delta < 0 else "BUY", owned, abs(delta)))
            save(root / "nasdaq_continuation_plan.json", {"digest": plan.digest, "binding": leg.binding(),
                                                          "goals": state["goals"]})
        snapshot_path = root / "nasdaq_continuation_plan.json"
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8")) if snapshot_path.exists() else None
        if snapshot and (snapshot["digest"] != plan.digest or snapshot["binding"] != leg.binding()):
            raise Stop("Saved Nasdaq target differs from the order journal")
        callback = (lambda account, cap: s._terms(snapshot, leg, account, cap)) if snapshot else None
        progress = s.orders.advance(leg, callback)
        output = {**asdict(progress), "security": CODE, "side": leg.side, "target_volume": leg.volume}
        if progress.status == "DONE":
            trades = [row for row in g.events(day.strftime("%Y%m%d"))["trades"]
                      if row.get("stock_code") == CODE]
            attempts = s.orders._load()["legs"][f"{leg.plan_id}/{leg.leg_id}"]["attempts"]
            matches = {row["intent_id"]: row for row in attempts if row.get("filled")}
            if (not trades or any(row["intent_id"] not in matches for row in trades)
                    or sum(row["traded_volume"] for row in trades) != progress.filled):
                raise Stop("Nasdaq fills do not reconcile to the saved order")
            gross = sum(Decimal(str(row["traded_amount"])) for row in trades)
            output.update(gross=str(gross), avg_price=str(gross / progress.filled),
                          fees=str(sum(Decimal(row["final_fee_cents"]) for row in matches.values()) / 100),
                          cash=str(g.account().available_cash))
            save(root / "nasdaq_continuation_result.json", output)
        return output


if __name__ == "__main__":
    try:
        print(json.dumps(run(), ensure_ascii=False))
    except (Stop, Wait, Unknown, OSError, ValueError, KeyError) as error:
        print(json.dumps({"status": "BLOCKED", "reason": str(error)}, ensure_ascii=False))
