"""Evaluate site dispatch with the official BOPTEST five-zone office FMU."""

import argparse
import csv
import hashlib
import json
import tempfile
from concurrent.futures import ProcessPoolExecutor
from math import fsum
from pathlib import Path
from zipfile import ZipFile

import numpy as np

from energy_dispatch.dispatch import DEFAULT_RUNS
from energy_dispatch.emhass import write_json
from energy_dispatch.rolling_solver import plan_window

ZONES = ("cor", "eas", "nor", "sou", "wes")
POWER = ("chi_reaPChi_y", "chi_reaPPumDis_y", "heaPum_reaPHeaPum_y", "heaPum_reaPPumDis_y",
         "hvac_reaAhu_PFanSup_y", "hvac_reaAhu_PPumCoo_y", "hvac_reaAhu_PPumHea_y")
SOLAR = "weaSta_reaWeaHGloHor_y"
OUTDOOR = "weaSta_reaWeaTDryBul_y"
DAY, HOUR, STEP = 86400, 3600, 300
WARMUP_DAYS = 7
FMU_SHA256 = "27da2cf751bdfa5d3f55ffc29151bebeba04a2f3c151b3ac8a91f084e966afe0"
PROFILES = ("default", "peak_relaxation", "priority_zone", "precool_priority", "early_priority")


def temperature_signal(zone):
    return f"hvac_reaZon{zone.title()}_TZon_y"


def office_inputs(start, profile, priority):
    if profile == "default":
        return None
    names = [f"hvac_oveZonSup{zone.title()}_TZonCooSet" for zone in ZONES]
    fields = [("time", "f8")]
    for name in names:
        fields.extend([(name + "_activate", "?"), (name + "_u", "f8")])

    def setpoints(hour):
        result = []
        for zone in ZONES:
            value = None
            if 14 <= hour < 18:
                value = 25.5
                if priority and zone == "wes" and (profile == "early_priority" or
                                                     (profile != "peak_relaxation" and hour >= 15)):
                    value = 23.5
            if profile == "precool_priority" and 9 <= hour < 13:
                value = 23.0
            result.extend((value is not None, (value if value is not None else 24) + 273.15))
        return tuple(result)

    # Duplicate transition timestamps to make the real setpoints piecewise constant.
    rows = [(start - WARMUP_DAYS * DAY, *setpoints(0))]
    for hour in (9, 13, 14, 15, 18, 24):
        rows.extend([(start + hour * HOUR, *setpoints(hour - 1)), (start + hour * HOUR, *setpoints(hour))])
    return np.array(rows, dtype=fields)


def simulate_case(job):
    from fmpy import simulate_fmu

    fmu, start, profile, priority = job
    variables = (*POWER, SOLAR, OUTDOOR, *(temperature_signal(zone) for zone in ZONES))
    # The pinned JModelica FMU declares some local constants rejected by FMPy's FMI checker.
    result = simulate_fmu(
        fmu, validate=False, start_time=start - WARMUP_DAYS * DAY, stop_time=start + DAY,
        output_interval=STEP, step_size=STEP, relative_tolerance=1e-6, record_events=False,
        input=office_inputs(start, profile, priority), output=variables,
    )
    result = result[result["time"] >= start - 0.01]
    offsets = np.arange(0, DAY + STEP, STEP)
    if result.size != len(offsets) or not np.allclose(result["time"] - start, offsets, rtol=0, atol=0.1):
        raise ValueError(f"{profile} 缺少完整的五分钟仿真记录")
    if not all(np.all(np.isfinite(result[name])) for name in variables):
        raise ValueError(f"{profile} 含无效仿真读数")
    return {
        "hvac_kw": sum(result[name] for name in POWER) / 1000,
        "irradiance_w_m2": result[SOLAR], "outdoor_c": result[OUTDOOR] - 273.15,
        "zone_c": {zone: result[temperature_signal(zone)] - 273.15 for zone in ZONES},
    }


def hourly(series):
    return series[:-1].reshape(24, HOUR // STEP).mean(axis=1)


def station_setup(default, priority):
    peak = float(max(hourly(default["hvac_kw"])))
    if peak <= 0:
        raise ValueError("基线制冷功率无效")
    return {
        "load_kw": [peak * (0.45 if 6 <= h < 19 else 0.2) for h in range(24)],
        "pv_kw": (hourly(default["irradiance_w_m2"]).clip(min=0) * peak / 1000).tolist(),
        "prices": [0.54 if 14 <= h < 19 else 0.22 for h in range(24)],
        "import_limit_kw": 1.45 * peak,
        "battery": {"capacity_kwh": 2 * peak, "power_kw": 0.4 * peak, "efficiency": 0.95,
                    "initial_soc": 0.8, "final_soc": 0.8, "minimum_soc": 0.5},
        "ev": {"arrival_hour": 16, "departure_hour": 18 if priority else 23,
               "power_kw": 0.3 * peak, "hours": 2},
    }


def score(profile, trace, settings, priority):
    hvac = hourly(trace["hvac_kw"])
    cap, ev, battery = (settings[key] for key in ("import_limit_kw", "ev", "battery"))
    loads = hvac + settings["load_kw"]
    plan = plan_window(loads, settings["pv_kw"], settings["prices"], battery,
                       battery["capacity_kwh"] * battery["initial_soc"], ev["power_kw"],
                       [int(ev["arrival_hour"] <= h < ev["departure_hour"]) for h in range(24)],
                       ev["hours"], cap, [0] * 24, [battery["minimum_soc"]] * 24)
    net = np.maximum(0, loads - settings["pv_kw"] - plan["battery_kw"] + plan["ev_kw"])
    zones = {}
    for name in ZONES:
        # Use temperatures at the end of each five-minute occupied interval.
        times = np.arange(1, DAY // STEP + 1) * STEP / HOUR
        values = trace["zone_c"][name][1:]
        occupied = (times > 6) & (times <= 19)
        limit = np.where(priority & (name == "wes") & (times > 15) & (times <= 18), 24.5, 26.0)
        hot = np.maximum(0, values - limit)[occupied]
        cold = np.maximum(0, 21.0 - values)[occupied]
        zones[name] = {"hot_minutes": STEP / 60 * int(sum(hot > 0.05)),
                       "cold_minutes": STEP / 60 * int(sum(cold > 0.05)),
                       "degree_hours": float(sum(hot + cold) * STEP / HOUR),
                       "maximum_occupied_c": float(max(values[occupied])),
                       "minimum_occupied_c": float(min(values[occupied])),
                       "end_c": float(values[-1])}
    return {
        "profile": profile, "cost_usd": float(net @ settings["prices"]),
        "over_limit_hours": int(sum(net > cap + 1e-5)), "grid_excess_kwh": float(sum(np.maximum(0, net - cap))),
        "grid_peak_kw": float(max(net)), "hvac_kwh": float(sum(hvac)),
        "ev_kwh": fsum(plan["ev_kw"]), "required_ev_kwh": ev["hours"] * ev["power_kw"], "zones": zones,
        "hourly": [{"hour": h, "hvac_kw": float(hvac[h]), "import_kw": float(net[h]),
                    "base_kw": settings["load_kw"][h], "pv_kw": settings["pv_kw"][h],
                    "price_usd_kwh": settings["prices"][h],
                    "battery_kw": plan["battery_kw"][h], "ev_kw": plan["ev_kw"][h]} for h in range(24)],
    }


def select_schedule(scored):
    baseline = scored[0]
    eligible = [row for row in scored if row["ev_kwh"] >= row["required_ev_kwh"] - 1e-5 and all(
        zone["hot_minutes"] <= baseline["zones"][name]["hot_minutes"]
        and zone["cold_minutes"] <= baseline["zones"][name]["cold_minutes"]
        and zone["degree_hours"] <= baseline["zones"][name]["degree_hours"] + 0.01
        for name, zone in row["zones"].items()
    )]
    key = lambda row: (round(row["grid_excess_kwh"], 5), row["cost_usd"], row["grid_peak_kw"])
    return min(eligible, key=key) if eligible else None


def save_traces(root, case, scored, traces):
    def write(name, rows):
        with (root / f"{case}-{name}.csv").open("w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)

    write("hourly", [{"profile": row["profile"], **hour} for row in scored for hour in row["hourly"]])
    write("temperature", [
        {"profile": row["profile"], "minute": i * STEP // 60, "outdoor_c": float(trace["outdoor_c"][i]),
         **{name + "_c": float(trace["zone_c"][name][i]) for name in ZONES}}
        for row, trace in zip(scored, traces, strict=True) for i in range(DAY // STEP + 1)
    ])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fmu", type=Path)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--case", choices=("typical_cool_day", "peak_cool_day"), action="append")
    args = parser.parse_args()
    with args.fmu.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != FMU_SHA256:
        parser.error("FMU 须为 README 所列 BOPTEST v0.9.0 五区模型")
    with ZipFile(args.fmu) as fmu:
        calendar = json.loads(fmu.read("resources/days.json"))
    cases = args.case or ["typical_cool_day", "peak_cool_day"]
    DEFAULT_RUNS.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="boptest-office-", dir=DEFAULT_RUNS.resolve()))
    print(f"输出目录 {root}", flush=True)
    results = {"fmu_sha256": digest,
               "warmup_days": WARMUP_DAYS, "sample_seconds": STEP, "cases": {}}
    with ProcessPoolExecutor(max_workers=args.jobs, max_tasks_per_child=1) as pool:
        for case in dict.fromkeys(cases):
            priority = case == "peak_cool_day"
            profiles = PROFILES if priority else ("default", "peak_relaxation", "precool_priority")
            start = int(calendar[case] * DAY)
            traces = list(pool.map(simulate_case, [(args.fmu, start, p, priority) for p in profiles]))
            settings = station_setup(traces[0], priority)
            scored = [score(p, trace, settings, priority) for p, trace in zip(profiles, traces, strict=True)]
            selected = select_schedule(scored)
            save_traces(root, case, scored, traces)
            results["cases"][case] = {
                "day_of_year_offset": calendar[case], "priority_event": priority, "station": settings,
                "selected_profile": selected["profile"] if selected else None,
                "candidates": [{k: v for k, v in row.items() if k != "hourly"} for row in scored],
            }
            print(case, "选中", results["cases"][case]["selected_profile"], flush=True)
    write_json(root / "summary.json", results)


if __name__ == "__main__":
    main()
