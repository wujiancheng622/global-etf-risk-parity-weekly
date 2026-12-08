"""Prepare, preview and reconcile the dedicated 8001 simulation account."""
import argparse
from datetime import date
import json
import os
from pathlib import Path
from time import sleep

from .qmt_gateway import LocalGateway, Stop, Unknown, Wait
from .sim_execution import WeeklySimulation, build_plan, now
from .sim_reconcile import reconcile


RUNTIME = Path.home() / ".global-etf-risk-parity-weekly" / "sim-8001"
TOKEN = "ETF_RISK_PARITY_QMT_TOKEN"


def _day(value):
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("Use an ISO trade date, YYYY-MM-DD") from error


def preview(args, gate, *, runtime=RUNTIME, clock=now):
    info = gate.status()
    failure = []
    if not info["connected"]:
        failure.append("8001 simulated broker is disconnected")
    if not info["write_ready"]:
        failure.append("8001 write channel is not ready")
    if info["strategy_registered"] is False:
        failure.append("Dedicated strategy ID is absent from the 8001 status view")
    if not info["token_configured"]:
        failure.append("Dedicated strategy token is not configured")
    plan = None
    try:
        plan = build_plan(args.closes, args.calendar, args.as_of)
    except (OSError, ValueError, Stop) as error:
        failure.append(str(error))
    result = {"mode": "read_only", "gateway": info, "status": "BLOCKED" if failure else "NOT_DUE",
              "reasons": failure, "submitted": 0}
    if plan is not None:
        result.update(plan=plan.payload, plan_digest=plan.digest)
        if info["connected"] and info["strategy_registered"] is not False and info["token_configured"]:
            try:
                view = WeeklySimulation(plan, gate, runtime, clock=clock).preview()
            except (Wait, Stop, Unknown) as error:
                failure.append(str(error))
                result["status"] = "BLOCKED"
            else:
                result.update(view)
                if failure:
                    result["status"] = "BLOCKED"
    return result


def execute(args):
    plan = build_plan(args.closes, args.calendar, args.as_of)
    if plan is None or args.approved_plan != plan.digest or now().date() != plan.execution_date:
        raise Stop("Execution requires the approved target digest on its exact plan date")
    gate = LocalGateway(os.environ.get(TOKEN), write=True)
    gate.require_simulator(writing=True)
    sim = WeeklySimulation(plan, gate, RUNTIME)
    while now().date() == plan.execution_date:
        try:
            result = sim.execute()
        except (Wait, Unknown) as error:
            result = {"phase": "WAIT", "reason": str(error)}
        if result["phase"] == "DONE" or now().hour >= 15:
            return result
        sleep(2)
    raise Stop("Execution date elapsed; reconcile the original requests")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="task", required=True)
    sub.add_parser("status", help="Read health and the dedicated strategy's registration")
    inspect = sub.add_parser("preview", help="Use GET only to show planned buy and sell legs")
    live = sub.add_parser("execute", help="Execute an explicitly approved same-day target on 8001")
    live.add_argument("--approved-plan", required=True, help="Digest of the authorized preview plan")
    for command in (inspect, live):
        command.add_argument("--closes", type=Path, required=True)
        command.add_argument("--calendar", type=Path, required=True)
        command.add_argument("--as-of", type=_day, required=True)
    close = sub.add_parser("reconcile", help="Reconcile closing fills/fees and account using GET only")
    close.add_argument("--date", type=_day, required=True)
    args = parser.parse_args(argv)
    try:
        if args.task == "execute":
            result = execute(args)
        else:
            gate = LocalGateway(os.environ.get(TOKEN))
            if args.task == "status":
                result = gate.status()
            elif args.task == "preview":
                result = preview(args, gate)
            else:
                gate.require_simulator()
                result = reconcile(gate, RUNTIME, args.date, now())
    except (Stop, Wait, Unknown, OSError, ValueError, KeyError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
