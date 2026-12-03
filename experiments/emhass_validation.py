"""Run the standalone EMHASS CLI against the hand case and one CityLearn day."""

import argparse
import json
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from energy_dispatch.data import DEFAULT_DB, REVISION, read_day
from energy_dispatch.emhass import Battery, bill, citylearn_battery, close, read_tariff, solve, write_json


def evaluate(executable, database, run):
    hand_load = [1, 1, 3, 1]
    hand_price = [0.2, 0.2, 1.0, 0.2]
    hand_pv = [0] * 4
    hand_baseline = bill(hand_load, hand_pv, hand_price, [0] * 4)
    close(hand_baseline["cost"], 3.60, "hand case without storage")
    hand_battery = Battery(2, 2, 1, 0, 0, 0)
    # The CLI requires at least five MPC steps. A fifth idle step preserves the hand case.
    power, _ = solve(
        executable, run / "hand", [*hand_load, 0], [*hand_pv, 0], [*hand_price, 0.2], hand_battery,
    )
    close(power[-1], 0, "padding step battery power")
    power = power[:4]
    hand_plan = bill(hand_load, hand_pv, hand_price, power)
    close(hand_plan["cost"], 2.00, "hand case with storage")
    write_json(run / "hand-result.json", {"baseline": hand_baseline, "plan": hand_plan, "battery_kw": power})

    prior_day, target_day = "2022-08-01", "2022-08-02"
    history = read_day(database, prior_day)
    load = [row["load_kwh"] for row in history]
    pv = [row["pv_kwh"] for row in history]
    prices = read_tariff(database, target_day)
    plans = {}
    for reserve in (0.50, 0.70):
        scenario = f"soc-{reserve * 100:.0f}"
        battery = citylearn_battery(reserve)
        plans[scenario] = solve(executable, run / scenario, load, pv, prices, battery)

    actual = read_day(database, target_day)
    actual_load = [row["load_kwh"] for row in actual]
    actual_pv = [row["pv_kwh"] for row in actual]
    result = {"citylearn_revision": REVISION, "forecast_source_day": prior_day, "target_day": target_day}
    for label, demand, solar in (("forecast", load, pv), ("replay", actual_load, actual_pv)):
        baseline = bill(demand, solar, prices, [0] * 24)
        result[label] = {"baseline": baseline}
        for name, (power, socs) in plans.items():
            outcome = bill(demand, solar, prices, power)
            result[label][name] = {
                **outcome, "savings": baseline["cost"] - outcome["cost"],
                "minimum_soc": min(socs), "terminal_soc": socs[-1],
            }
    write_json(run / "citylearn-result.json", result)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--emhass", type=Path, required=True)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    args = parser.parse_args()
    executable = args.emhass.resolve()
    if not executable.is_file():
        parser.exit(1, f"EMHASS CLI not installed at {executable}\n")
    root = Path("data/emhass/runs")
    root.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="validation-", dir=root))
    print(f"Run directory: {run}", flush=True)
    try:
        evaluate(executable, args.db, run)
    except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Validation failed. See {run}. {exc}\n")


if __name__ == "__main__":
    main()
