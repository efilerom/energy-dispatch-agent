"""Compare fixed peak/valley dispatch with EMHASS on CityLearn replay days."""

import argparse
import csv
import hashlib
import json
import math
import sqlite3
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from functools import partial
from pathlib import Path

from energy_dispatch.data import BUILDING, DEFAULT_DB, FIRST_FULL_DAY, LAST_FULL_DAY, REVISION, read_day
from energy_dispatch.emhass import (
    COMPARISON_TOLERANCE, GRID_LIMIT_KW, POLICIES, citylearn_battery, fixed_peak_valley,
    measure, read_tariff, solve, write_json,
)

RESERVES = (0.5, 0.7)


def compare_day(target, *, database, executable, run):
    target_day = target.isoformat()
    forecast_day = (target - timedelta(days=1)).isoformat()
    history = read_day(database, forecast_day)
    load = [row["load_kwh"] for row in history]
    pv = [row["pv_kwh"] for row in history]
    prices = read_tariff(database, target_day)
    day_dir = run / target_day
    day_dir.mkdir()
    fixed, optimized = {}, {}
    for reserve in RESERVES:
        battery = citylearn_battery(reserve)
        fixed[reserve] = fixed_peak_valley(load, pv, prices, battery, GRID_LIMIT_KW)
        scenario = f"soc-{reserve * 100:.0f}"
        optimized[reserve] = solve(
            executable, day_dir / scenario, load, pv, prices, battery,
            grid_limit_kw=GRID_LIMIT_KW, solver_threads=1,
        )

    # Target observations are available only after both sets of schedules are fixed.
    actual = read_day(database, target_day)
    actual_load = [row["load_kwh"] for row in actual]
    actual_pv = [row["pv_kwh"] for row in actual]
    write_json(day_dir / "replay-inputs.json", {
        "target_day": target_day, "actual_load_kwh": actual_load, "actual_pv_kwh": actual_pv,
        "fixed_plans": {
            f"{reserve:.0%}": {"battery_kw": power, "soc": soc}
            for reserve, (power, soc) in fixed.items()
        },
    })
    rows = []
    for reserve in RESERVES:
        fixed_power, fixed_soc = fixed[reserve]
        optimizer_power, optimizer_soc = optimized[reserve]
        plans = dict(zip(POLICIES, ([0.0] * 24, fixed_power, optimizer_power), strict=True))
        row = {
            "target_day": target_day, "forecast_day": forecast_day, "reserve_soc": reserve,
            "fixed_min_soc": min(fixed_soc + [citylearn_battery(reserve).initial_soc]),
            "fixed_final_soc": fixed_soc[-1], "emhass_min_soc": min(optimizer_soc),
            "emhass_final_soc": optimizer_soc[-1],
        }
        for source, demand, solar in (("forecast", load, pv), ("replay", actual_load, actual_pv)):
            for policy, power in plans.items():
                for metric, value in measure(demand, solar, prices, power).items():
                    row[f"{source}_{policy}_{metric}"] = value
            row[f"{source}_extra_savings"] = (
                row[f"{source}_fixed_peak_valley_cost"] - row[f"{source}_emhass_cost"]
            )
            row[f"{source}_emhass_minus_fixed_peak_kw"] = (
                row[f"{source}_emhass_peak_kw"] - row[f"{source}_fixed_peak_valley_peak_kw"]
            )
        if row["forecast_extra_savings"] < -1e-5:
            raise ValueError(f"{target_day} reserve {reserve}: fixed plan is cheaper on solver inputs")
        rows.append(row)
    return rows


def summarize(rows):
    summary = {}
    for reserve in RESERVES:
        subset = [row for row in rows if row["reserve_soc"] == reserve]
        reserve_summary = {}
        for mode in ("forecast", "replay"):
            totals = {
                policy: {
                    "cost": math.fsum(row[f"{mode}_{policy}_cost"] for row in subset),
                    "import_kwh": math.fsum(row[f"{mode}_{policy}_import_kwh"] for row in subset),
                    "mean_daily_peak_kw": math.fsum(
                        row[f"{mode}_{policy}_peak_kw"] for row in subset
                    ) / len(subset),
                    "max_daily_peak_kw": max(row[f"{mode}_{policy}_peak_kw"] for row in subset),
                }
                for policy in POLICIES
            }
            cost_key = f"{mode}_extra_savings"
            peak_key = f"{mode}_emhass_minus_fixed_peak_kw"
            savings = math.fsum(row[cost_key] for row in subset)
            cheaper = sum(row[cost_key] > COMPARISON_TOLERANCE for row in subset)
            dearer = sum(row[cost_key] < -COMPARISON_TOLERANCE for row in subset)
            peak_lower = sum(row[peak_key] < -COMPARISON_TOLERANCE for row in subset)
            peak_higher = sum(row[peak_key] > COMPARISON_TOLERANCE for row in subset)
            reserve_summary[mode] = {
                "totals": totals,
                "extra_savings": savings,
                "extra_savings_pct": 100 * savings / totals["fixed_peak_valley"]["cost"],
                "days_cheaper": cheaper, "days_dearer": dearer,
                "days_equal": len(subset) - cheaper - dearer,
                "days_peak_lower": peak_lower, "days_peak_higher": peak_higher,
                "days_peak_equal": len(subset) - peak_lower - peak_higher,
                "days_dearer_details": [
                    {"date": row["target_day"], "extra_cost": -row[cost_key]}
                    for row in sorted(subset, key=lambda row: row[cost_key])
                    if row[cost_key] < -COMPARISON_TOLERANCE
                ],
            }
        summary[f"{reserve:.0%}"] = reserve_summary
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    first_target = FIRST_FULL_DAY + timedelta(days=1)
    parser.add_argument("--start", type=date.fromisoformat, default=first_target)
    parser.add_argument("--end", type=date.fromisoformat, default=LAST_FULL_DAY)
    parser.add_argument("--emhass", type=Path, default=Path("data/emhass/runtime/venv/bin/emhass"))
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--jobs", type=int, default=1)
    args = parser.parse_args()
    if not first_target <= args.start <= args.end <= LAST_FULL_DAY or args.jobs < 1:
        parser.error(f"Use dates within {first_target}–{LAST_FULL_DAY} and at least one job")
    executable = args.emhass.resolve()
    if not executable.is_file() or not args.db.is_file():
        parser.error("Missing EMHASS CLI or CityLearn SQLite database")
    root = Path("data/emhass/runs")
    root.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="backtest-", dir=root))
    print(f"Run directory: {run}", flush=True)
    dates = [args.start + timedelta(days=i) for i in range((args.end - args.start).days + 1)]
    evaluate = partial(compare_day, database=args.db, executable=executable, run=run)
    source_files = [Path(__file__), Path("energy_dispatch/emhass.py"), Path("energy_dispatch/data.py")]
    manifest = {
        "site": BUILDING, "dataset_revision": REVISION, "database": str(args.db),
        "database_sha256": hashlib.sha256(args.db.read_bytes()).hexdigest(),
        "start": str(args.start), "end": str(args.end), "days": len(dates),
        "command": [sys.executable, "-m", "experiments.emhass_backtest", *sys.argv[1:]],
        "source_sha256": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in source_files},
        "emhass_cli": str(executable), "jobs": args.jobs, "solver_threads": 1,
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "grid_limit_kw": GRID_LIMIT_KW, "battery": [asdict(citylearn_battery(r)) for r in RESERVES],
        "forecast": "previous_day_same_hour", "price": "target_day_tariff_known",
        "pricing": "grid_import_only; zero export revenue and no demand or degradation charges",
        "replay": "fixed hourly schedules; SOC reset daily",
        "fixed_policy": "fill before peak, discharge to cover forecast net load during peak, restore terminal SOC afterward",
    }
    write_json(run / "manifest.json", manifest)
    results = []
    try:
        with (run / "daily.csv").open("w", newline="", encoding="utf-8") as stream, ThreadPoolExecutor(
            max_workers=args.jobs
        ) as pool:
            writer = None
            # Bound outstanding work so failures leave diagnostic artifacts without running the full year.
            for first in range(0, len(dates), args.jobs * 2):
                batch = dates[first:first + args.jobs * 2]
                for daily_rows in pool.map(evaluate, batch):
                    if writer is None:
                        writer = csv.DictWriter(stream, fieldnames=list(daily_rows[0]))
                        writer.writeheader()
                    writer.writerows(daily_rows)
                    results.extend(daily_rows)
                stream.flush()
                done = len(results) // len(RESERVES)
                if done % 24 == 0 or done == len(dates):
                    print(f"Completed {done}/{len(dates)} days", flush=True)
        write_json(run / "summary.json", {"days": len(dates), "by_reserve": summarize(results)})
    except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
        manifest.update(status="failed", error=str(exc))
        parser.exit(1, f"Backtest failed. See {run}. {exc}\n")
    else:
        manifest["status"] = "complete"
    finally:
        manifest["completed_days"] = len(results) // len(RESERVES)
        manifest["finished_utc"] = datetime.now(timezone.utc).isoformat()
        write_json(run / "manifest.json", manifest)
    print(f"Summary: {run / 'summary.json'}", flush=True)


if __name__ == "__main__":
    main()
