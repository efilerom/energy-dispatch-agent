"""Compare thermostat control and pre-cooling on an illustrative single-zone office."""

import argparse
import csv
import json
import tempfile
from dataclasses import replace
from math import fsum, isfinite
from pathlib import Path

from energy_dispatch.data import DEFAULT_DB, REVISION, read_day
from energy_dispatch.dispatch import DEFAULT_RUNS, dispatch_date
from energy_dispatch.emhass import close, write_json
from energy_dispatch.thermal import CONFIG, DEFAULT_WEATHER, office_cooling, outdoor_by_step, price_only_cooling


def simulate(outdoor, prices):
    model = office_cooling(outdoor)
    base_power = model.thermostat()
    base_temperature = model.temperatures(base_power)
    model = replace(model, terminal_c=base_temperature[-1])
    optimized_power = price_only_cooling(model, prices)
    optimized_temperature = model.temperatures(optimized_power)
    close(optimized_temperature[-1], base_temperature[-1], "terminal room temperature")

    def metrics(power, temps):
        violations = model.violations(temps)
        return {
            "hvac_kwh": fsum(power), "hvac_cost_usd": fsum(p * t for p, t in zip(power, prices, strict=True)),
            "hvac_peak_kw": max(power), "occupied_temperature_violation_degree_hours": fsum(violations),
            "end_temperature_c": temps[-1],
        }

    fixed = metrics(base_power, base_temperature)
    optimized = metrics(optimized_power, optimized_temperature)
    if max(fixed["occupied_temperature_violation_degree_hours"],
           optimized["occupied_temperature_violation_degree_hours"]) > 1e-5:
        raise ValueError("温度舒适区间校验未通过")
    rows = [
        {"hour": i, "outdoor_c": outdoor[i], "price_usd_kwh": prices[i], "occupied": model.occupied[i],
         "thermostat_kw": base_power[i], "thermostat_temperature_c": base_temperature[i],
         "precooling_kw": optimized_power[i], "precooling_temperature_c": optimized_temperature[i]}
        for i in range(24)
    ]
    return fixed, optimized, rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("date")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--weather", type=Path, default=DEFAULT_WEATHER)
    parser.add_argument("--outdoor-offset", type=float, default=0,
                        help="对室外温度施加的模拟偏移（°C），用于压力场景")
    args = parser.parse_args()
    if not isfinite(args.outdoor_offset):
        parser.error("室外温度偏移须为有限数")
    date = dispatch_date(args.date).isoformat()
    rows = read_day(args.db, date)
    weather = outdoor_by_step(args.weather)
    outdoor = [weather[row["step_index"]] + args.outdoor_offset for row in rows]
    fixed, optimized, hourly = simulate(outdoor, [row["price_per_kwh"] for row in rows])
    summary = {"date": date, "scope": "single_zone_synthetic_office_with_known_weather",
               "citylearn_revision": REVISION, "outdoor_offset_c": args.outdoor_offset,
               "parameters": CONFIG, "thermostat": fixed,
               "precooling": optimized, "cost_delta_usd": optimized["hvac_cost_usd"] - fixed["hvac_cost_usd"]}
    DEFAULT_RUNS.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix="hvac-", dir=DEFAULT_RUNS.resolve()))
    write_json(out / "summary.json", summary)
    with (out / "hourly.csv").open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(hourly[0]))
        writer.writeheader()
        writer.writerows(hourly)
    print(json.dumps({**summary, "output_directory": str(out)}, indent=2))


if __name__ == "__main__":
    main()
