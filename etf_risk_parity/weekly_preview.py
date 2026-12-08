"""Build the first-session weekly signal and preview it on the 8001 simulator."""
import argparse
from datetime import date, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

import numpy as np
import pandas as pd

from .market import ASSETS, Market, read_market
from .qmt_gateway import LocalGateway, Stop, Unknown, Wait, amount
from .qmt_orders import CN
from .sim import RUNTIME, TOKEN
from .sim_execution import WeeklySimulation, build_plan, market_open, now


def _get(gate, path, **params):
    return gate._request("GET", "/api/v1/" + path + "?" + urlencode(params))


def exchange_dates(gate, anchor, today):
    payload = _get(gate, "trading_dates", market="SH", start_time=anchor.strftime("%Y%m%d"),
                   end_time=today.strftime("%Y%m%d"))
    dates = pd.DatetimeIndex(pd.to_datetime(payload["calendar"], format="%Y%m%d"), name="date")
    if (payload.get("historical_only") is not True or not len(dates) or dates[0] != anchor
            or dates[-1].date() > today or not dates.is_unique or not dates.is_monotonic_increasing):
        raise Stop("The 8001 exchange date sequence could not be verified")
    return dates


def signal_session(dates, today):
    if dates[-1].date() != today:
        return None
    known = dates[-2].date()
    return known if known.isocalendar()[:2] != today.isocalendar()[:2] else None


def daily_closes(gate, code, dates):
    options = dict(stock_code=code, period="1d", count=-1, dividend_type="front_ratio",
                   fill_data="false", subscribe="false",
                   start_time=dates[0].strftime("%Y%m%d"), end_time=dates[-1].strftime("%Y%m%d"))
    for refresh in ("false", "true"):
        bars = _get(gate, "market_data", download=refresh, **options)["bars"]
        observed = [datetime.fromtimestamp(r["time"] / 1000, CN).date() for r in bars]
        if observed == dates.date.tolist() and all(amount(r["volume"]) > 0 and amount(r["close"]) > 0 for r in bars):
            return pd.Series([float(r["close"]) for r in bars], index=dates, name=code)
    raise Wait(f"{code}: complete finalized daily history is unavailable")


def updated_market(gate, seed, dates):
    prior = seed.prices
    verified = dates[:-1]
    if not verified[:2].equals(prior.index[-2:]):
        raise Stop("Current exchange calendar differs from the verified market-data anchors")
    suffix = pd.DataFrame({code: daily_closes(gate, code, verified) for code in ASSETS})
    # QMT front_ratio uses an end-date base. Align it to the stored scale using
    # the shared close and verify the preceding overlapping return.
    suffix *= prior.iloc[-1] / suffix.loc[prior.index[-1]]
    if not np.allclose(suffix.loc[prior.index[-2:]], prior.iloc[-2:], rtol=1e-7, atol=1e-9):
        raise Stop("QMT and the saved adjusted history disagree on the overlapping return")
    combined = pd.concat([prior, suffix.loc[suffix.index > prior.index[-1]]])
    calendar = prior.index[:-2].append(dates)
    return Market(combined, calendar)


def _hashes(root):
    return {file: sha256((root / file).read_bytes()).hexdigest() for file in ("etf_closes.csv", "calendar.csv")}


def latest_seed(base, out, today):
    possible = sorted((p for p in out.glob("????-??-??") if p.name < today.isoformat()
                       and (p / "preview.json").is_file()), reverse=True)
    seed = possible[0] if possible else base
    meta = json.loads((seed / "market_receipt.json").read_text(encoding="utf-8"))
    if _hashes(seed) != meta["input_sha256"]:
        raise Stop("The most recent verified market-data seed has changed")
    return read_market(seed / "etf_closes.csv", seed / "calendar.csv")


def run(gate, base, out, starts, *, clock=now):
    today = clock().date()
    if today < starts or today.weekday() >= 5:
        return {"status": "NOT_DUE", "date": str(today)}
    destination = out / today.isoformat()
    if (destination / "preview.json").is_file():
        return {"status": "ALREADY_PREVIEWED", "date": str(today)}
    if gate.write:
        raise Stop("Weekly preview requires a read-only gateway")
    ops = gate._request("GET", "/api/v1/ops/overview")
    if ops["meta"]["port"] != 8001 or ops["meta"]["real"] is not False:
        raise Stop("Expected the 8001 simulation gateway")
    seed = latest_seed(base, out, today)
    dates = exchange_dates(gate, seed.dates[-2], today)
    known = signal_session(dates, today)
    if known is None:
        if dates[-1].date() != today and ops["trading"].get("trading_day") is not False:
            raise Wait("The current session is missing from the exchange calendar")
        return {"status": "NOT_DUE", "date": str(today)}
    if not market_open(clock()):
        raise Wait("The exchange is outside continuous trading")
    gate.require_simulator()
    market = updated_market(gate, seed, dates)
    out.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out, prefix=".weekly-preview-") as temp:
        bundle = Path(temp) / "bundle"
        bundle.mkdir()
        market.prices.to_csv(bundle / "etf_closes.csv")
        market.calendar.to_frame(index=False, name="date").to_csv(bundle / "calendar.csv", index=False)
        plan = build_plan(bundle / "etf_closes.csv", bundle / "calendar.csv", known)
        if plan is None or plan.execution_date != today:
            raise Stop("No target with today's exact execution date")
        report = WeeklySimulation(plan, gate, RUNTIME, clock=clock).preview()
        assert report["status"] == "PREVIEW" and report["submitted"] == 0
        report.update(mode="read_only", plan=plan.payload, order_submission_authorized=False)
        (bundle / "market_receipt.json").write_text(json.dumps(
            {"input_sha256": _hashes(bundle), "signal_date": str(known), "execution_date": str(today),
             "source": "8001 historical exchange calendar and front-ratio daily closes"},
            indent=2, allow_nan=False) + "\n", encoding="utf-8")
        (bundle / "preview.json").write_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False)
                                             + "\n", encoding="utf-8")
        bundle.rename(destination)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from-date", type=date.fromisoformat, default=date(2026, 11, 30))
    parser.add_argument("--seed", type=Path, default=Path("inputs/first_20261123"))
    parser.add_argument("--out", type=Path, default=Path("runs/weekly_preview"))
    args = parser.parse_args()
    try:
        result = run(LocalGateway(os.environ.get(TOKEN)), args.seed, args.out, args.from_date)
    except (Stop, Unknown, Wait, OSError, ValueError, KeyError, AssertionError) as error:
        result = {"status": "BLOCKED", "date": now().date().isoformat(), "reason": str(error), "submitted": 0}
    print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
