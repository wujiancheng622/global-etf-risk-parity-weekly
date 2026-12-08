"""Check and continue already-authorized orders for the 8001 weekly strategy."""
import argparse
from datetime import date, time, timedelta
import json
import os
from pathlib import Path
import sys

import pandas as pd

from .nasdaq_rebalance import CODE, run as continue_nasdaq
from .qmt_gateway import LocalGateway, Stop, Unknown, Wait, amount
from .qmt_orders import Execution, locked
from .sim import RUNTIME, TOKEN
from .sim_execution import NEW_ORDER_END, Plan, WeeklySimulation, now, restore
from .weekly_preview import _get, signal_session


class StagedSimulation(WeeklySimulation):
    def _buy_proposals(self, state, cash, expected, sold):
        return super()._buy_proposals(state, cash, expected, {**sold, CODE: 0})


def plan_from_state(state, day):
    data = state["plan"]
    plan = Plan(date.fromisoformat(data["as_of"]), day, {k: amount(v) for k, v in data["weights"].items()})
    if plan.payload != data or state["digest"] != plan.digest:
        raise Stop("Execution state differs from the bound weekly plan")
    return plan


def position_status(journal, key):
    """List each bound leg still needing settlement or a remaining quantity."""
    remaining = []
    for row in journal["legs"].values():
        binding = row["binding"]
        if binding["plan_id"] != key:
            continue
        attempts = row["attempts"]
        filled = sum(a["filled"] for a in attempts)
        if filled > binding["volume"] or any(a.get("outcome") == "STOP" for a in attempts):
            raise Stop(f'{binding["security"]}: order journal needs manual review')
        active = any(not a.get("outcome") for a in attempts)
        if active or filled < binding["volume"]:
            remaining.append({"security": binding["security"], "side": binding["side"],
                              "remaining": binding["volume"] - filled, "unresolved": active})
    return remaining


def run(resume=False):
    at = now()
    day = at.date()
    if day.weekday() >= 5 or at.time() < time(14, 45):
        return {"status": "NOT_DUE", "date": str(day)}
    token = os.environ[TOKEN]
    gate = LocalGateway(token)
    gate.status()  # Verify the loopback endpoint is the simulator.
    dates = _get(gate, "trading_dates", market="SH", start_time=(day - timedelta(days=10)).strftime("%Y%m%d"),
                 end_time=day.strftime("%Y%m%d"))
    index = pd.DatetimeIndex(pd.to_datetime(dates["calendar"], format="%Y%m%d"))
    if (dates.get("historical_only") is not True or len(index) < 2 or not index.is_unique
            or not index.is_monotonic_increasing or index[-1].date() > day):
        raise Stop("Cannot verify the exchange calendar")
    if signal_session(index, day) is None:
        return {"status": "NOT_DUE", "date": str(day)}
    key = f"weekly-{day}"
    path = RUNTIME / f"{day}-execution.json"
    with locked(RUNTIME / "weekly.lock"):
        state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        plan = plan_from_state(state, day) if state else None
        if plan and plan.as_of != signal_session(index, day):
            raise Stop("Saved order signal does not match the exchange calendar")
        journal_path = RUNTIME / "orders.json"
        orders = Execution(gate, journal_path)
        journal = orders._load()
        pending = position_status(journal, key)
        intents = gate.intents()
        known_requests = {attempt["request"]["request_id"]
                          for row in journal["legs"].values() if row["binding"]["plan_id"] == key
                          for attempt in row["attempts"]}
        if any(row.get("request_id") not in known_requests for row in intents):
            raise Stop("An unmatched on-the-books order needs manual review")
        nasdaq_due = (any(row["security"] == CODE for row in pending)
                      or bool(state and state.get("deferred_security") == CODE
                              and not any(r["binding"]["plan_id"] == key and r["binding"]["security"] == CODE
                                          for r in journal["legs"].values())))
        main_pending = bool(state and state["phase"] != "DONE")
        if state and not pending and not intents and not main_pending and not nasdaq_due:
            account = gate.account()
            if account.reserved_cash or account.unsettled_sale_proceeds:
                raise Stop("A cash reservation or unsettled sale still needs review")
            return {"status": "DONE", "date": str(day), "available_cash": str(account.available_cash)}
        if not state and not nasdaq_due:
            preview = Path("runs/weekly_preview") / str(day) / "preview.json"
            if preview.is_file():
                legs = json.loads(preview.read_text(encoding="utf-8"))["legs"]
                completed = {(row["binding"]["security"], row["binding"]["side"])
                             for row in journal["legs"].values()
                             if row["binding"]["plan_id"] == key and row["attempts"]
                             and sum(attempt["filled"] for attempt in row["attempts"]) == row["binding"]["volume"]}
                if not pending and not intents and all((row["security"], row["side"]) in completed for row in legs):
                    account = gate.account()
                    if account.reserved_cash or account.unsettled_sale_proceeds:
                        raise Stop("A cash reservation or unsettled sale still needs review")
                    return {"status": "DONE", "date": str(day), "available_cash": str(account.available_cash)}
            return {"status": "AWAITING_APPROVAL", "date": str(day),
                    "reason": "No approved whole-portfolio execution plan"}
        if not resume or at.time() >= NEW_ORDER_END:
            return {"status": "INCOMPLETE", "date": str(day), "remaining": pending,
                    "main_pending": main_pending, "nasdaq_pending": nasdaq_due}
        if main_pending:
            deferred = state.get("deferred_security")
            if deferred and (deferred != CODE or any(row["security"] == CODE
                                                    for rows in state["legs"].values() for row in rows)):
                raise Stop("Staged execution scope differs from the saved plan")
            writable = LocalGateway(token, write=True)
            writable.require_simulator(writing=True)
            sim = (StagedSimulation if deferred else WeeklySimulation)(plan, writable, RUNTIME)
            # Resolve all active attempts first. Unknown identities or fees never
            # authorize replacement orders or further legs.
            for entry in journal["legs"].values():
                leg = restore(entry["binding"])
                attempts = entry["attempts"]
                if leg.plan_id == key and attempts and not attempts[-1].get("outcome"):
                    result = sim.orders.advance(leg)
                    if result.status in ("UNKNOWN", "MANUAL", "FEE_PENDING"):
                        raise Stop(f"{leg.security}: {result.reason}")
            return {"status": "RESUMING", "date": str(day), **sim.step(state)}
    if nasdaq_due:
        return {"date": str(day), **continue_nasdaq()}
    raise Stop("Unsettled requests remain after the execution plan ended")


def notify(result):
    """Reuse the user's existing local SMTP route and daily delivery marker."""
    repo = Path("D:/src/new_policy_test/v12_engine_v1")
    sys.path.insert(0, str(repo))
    from v12.operations import configuration, mail

    cfg = configuration(repo / "runtime/daily_sim/settings.json")
    cfg["mail"]["subject_prefix"] = "四资产ETF 8001 尾盘验收"
    day = result["date"]
    return mail(cfg, Path("runs/afternoon_check") / day, day, result["status"],
                json.dumps(result, ensure_ascii=False, indent=2), error=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resume-once", action="store_true")
    parser.add_argument("--notify", action="store_true")
    args = parser.parse_args()
    try:
        result = run(args.resume_once)
    except (Stop, Wait, Unknown, OSError, ValueError, KeyError) as exc:
        result = {"status": "STOPPED", "date": str(now().date()), "reason": str(exc)}
    if args.notify and result["status"] in ("INCOMPLETE", "AWAITING_APPROVAL", "STOPPED", "BLOCKED"):
        try:
            result["mail_status"] = notify(result)
        except (OSError, ValueError, KeyError, RuntimeError, ImportError):
            result["mail_status"] = "UNCONFIRMED"
    print(json.dumps(result, ensure_ascii=False))
