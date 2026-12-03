"""Replay station dispatch with fixed or jointly scheduled office cooling."""

import csv
import json
import subprocess
import sys
import tempfile
from dataclasses import replace
from math import fsum
from pathlib import Path

from .data import REVISION, read_day
from .dispatch import DEFAULT_EMHASS, DEFAULT_RUNS
from .emhass import EVSession, write_json
from .rolling import EXCESS_TOLERANCE, evaluate_day, read_replay_batch
from .thermal import CONFIG, office_cooling, price_only_cooling

STRATEGIES = {"thermostat": "恒温", "independent": "独立预冷", "joint": "联合排程"}
OUTDOOR_OFFSET_C = 6.0


def compare_hvac_dispatch(database, arguments, *, runs=DEFAULT_RUNS, python=None):
    supported = {"replay_id", "target_date", "margin_kw", "ev_departure_hour"}
    if not isinstance(arguments, dict) or arguments.keys() - supported:
        raise ValueError("空调联合回放需指定批次，可选日期、购电预留和车辆离场时刻")
    source = arguments.get("replay_id")
    margin = arguments.get("margin_kw", 0.35)
    departure = arguments.get("ev_departure_hour")
    if type(margin) not in (int, float) or not 0 <= margin <= 2:
        raise ValueError("仿真购电预留须为 0–2 kW")
    if departure is not None and (type(departure) is not int or not 1 <= departure <= 24):
        raise ValueError("车辆离场须为 1–24 的整点，24 表示当日结束")
    selected, records = read_replay_batch(runs, source, arguments.get("target_date"))
    for record in records:
        scenario = record["scenario"]
        if scenario["citylearn_revision"] != REVISION:
            raise ValueError("回放与办公室天气的数据版本不一致")
        if margin >= scenario["import_limit_kw"]:
            raise ValueError("购电预留须小于场景的购电上限")
        if departure is not None:
            scenario["ev"]["departure_hour"] = departure
        EVSession(**scenario["ev"])
        day = read_day(database, scenario["target_date"], include_temperature=True)
        record["outdoor_c"] = [row["temperature_c"] + OUTDOOR_OFFSET_C for row in day]

    runtime = (Path(python) if python else DEFAULT_EMHASS.with_name("python")).absolute()
    if not runtime.is_file():
        raise ValueError("找不到项目的求解环境，请按 README 配置 EMHASS 虚拟环境")
    root = Path(tempfile.mkdtemp(prefix="hvac-joint-", dir=runs.resolve()))
    write_json(root / "input.json", {"records": records, "margin_kw": margin})
    try:
        process = subprocess.run([str(runtime), "-m", "energy_dispatch.hvac_dispatch", str(root)],
                                 capture_output=True, text=True, timeout=max(120, 4 * len(records)))
    except subprocess.TimeoutExpired as exc:
        log = (exc.stdout or b"") + (exc.stderr or b"")
        (root / "solver.log").write_bytes(log)
        raise ValueError(f"空调联合回放超时，详见 {root / 'solver.log'}") from None
    (root / "solver.log").write_text(process.stdout + process.stderr)
    if process.returncode:
        reason = process.stdout.strip() or "求解器运行失败"
        raise ValueError(f"空调联合回放未完成（{reason}），详见 {root / 'solver.log'}")
    days = json.loads((root / "details.json").read_text())
    write_csv(root / "daily.csv", [
        {"date": day["date"], "strategy": name, **day["strategies"][name]["metrics"]}
        for day in days for name in STRATEGIES
    ])
    write_csv(root / "hourly.csv", [
        {"date": day["date"], "strategy": name, **step}
        for day in days for name in STRATEGIES for step in day["strategies"][name]["steps"]
    ])
    summary = {
        "hvac_run_id": root.name, "source_replay_id": source, "requested_days": len(selected),
        "scope": "synthetic_single_zone_rolling_with_known_outdoor_temperature",
        "citylearn_revision": REVISION, "outdoor_offset_c": OUTDOOR_OFFSET_C, "thermal_parameters": CONFIG,
        "margin_kw": margin, "import_limits_kw": sorted({r["scenario"]["import_limit_kw"] for r in records}),
        "ev_departure_hour_override": departure, **summarize(days),
        "daily_csv_path": str(root / "daily.csv"), "hourly_csv_path": str(root / "hourly.csv"),
    }
    pending = root / "summary.json.tmp"
    write_json(pending, summary)
    pending.replace(root / "summary.json")
    return summary


def write_csv(path, rows):
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def evaluate_office(record, margin, solver):
    outdoor = record["outdoor_c"]
    prices = record["forecast"]["price_per_kwh"]
    cap = record["scenario"]["import_limit_kw"]
    model = office_cooling(outdoor)
    thermostat = model.thermostat()
    model = replace(model, terminal_c=model.temperatures(thermostat)[-1])
    fixed = {"thermostat": thermostat, "independent": price_only_cooling(model, prices)}
    strategies = {}
    for name in STRATEGIES:
        replay = evaluate_day(record, [], margin, solver, cooling=model, fixed_cooling_kw=fixed.get(name))
        steps = replay["steps"]
        temperatures = [step["indoor_c_at_end"] for step in steps]
        violations = model.violations(temperatures)
        for hour, step in enumerate(steps):
            step.update(outdoor_c=outdoor[hour], price_usd_kwh=prices[hour], occupied=model.occupied[hour],
                        temperature_violation_c=violations[hour], import_limit_kw=cap,
                        grid_excess_kw=max(0, step["import_kw"] - cap))
        metrics = replay["rolling"]
        metrics.update(
            hvac_kwh=fsum(step["hvac_kw"] for step in steps),
            hvac_peak_kw=max(step["hvac_kw"] for step in steps),
            comfort_breach_hours=sum(v > EXCESS_TOLERANCE for v in violations),
            comfort_breach_degree_hours=fsum(violations),
            end_temperature_c=temperatures[-1],
            grid_excess_kwh=fsum(step["grid_excess_kw"] for step in steps),
            ev_hvac_overlap_hours=sum(step["ev_kw"] > 0 and step["hvac_kw"] > EXCESS_TOLERANCE for step in steps),
            ev_hvac_over_limit_hours=sum(step["ev_kw"] > 0 and step["hvac_kw"] > EXCESS_TOLERANCE
                                         and step["grid_excess_kw"] > EXCESS_TOLERANCE for step in steps),
        )
        strategies[name] = {"metrics": metrics, "steps": steps}
    return {"date": record["scenario"]["target_date"], "strategies": strategies}


def summarize(days):
    def service_ok(metrics):
        return metrics["comfort_breach_hours"] == 0 and metrics["ev_shortfall_kwh"] <= EXCESS_TOLERANCE

    totals = {}
    matched_cost = {}
    for name in STRATEGIES:
        metrics = [day["strategies"][name]["metrics"] for day in days]
        at_limit = [metric for metric in metrics if metric["over_limit_hours"] == 0]
        totals[name] = {
            **{key: fsum(item[key] for item in metrics) for key in
               ("cost", "hvac_kwh", "grid_excess_kwh", "ev_shortfall_kwh", "comfort_breach_degree_hours")},
            **{key: sum(item[key] for item in metrics) for key in
               ("over_limit_hours", "comfort_breach_hours", "ev_hvac_overlap_hours", "ev_hvac_over_limit_hours")},
            **{key: max(item[key] for item in metrics) for key in ("peak_kw", "hvac_peak_kw")},
            "over_limit_days": len(days) - len(at_limit),
            "ev_completed_days": sum(m["ev_shortfall_kwh"] <= EXCESS_TOLERANCE for m in metrics),
            "all_targets_met_days": sum(service_ok(m) for m in at_limit),
        }
        if name != "joint":
            joint = [day["strategies"]["joint"]["metrics"] for day in days]
            differences = [j["cost"] - base["cost"] for base, j in zip(metrics, joint, strict=True)
                           if service_ok(base) and service_ok(j)]
            matched_cost[name] = {"days": len(differences), "joint_minus_baseline_usd":
                                  fsum(differences) if differences else None}
    return {"days": len(days), "strategies": totals, "matched_service_cost": matched_cost}


def render_hvac_dispatch(summary):
    lines = [f"办公室空调与光储充仿真 {summary['hvac_run_id']}，{summary['days']}/{summary['requested_days']} 天。",
             "回放为合成单区办公室，室外温度曲线提前已知。",
             "", "| 策略 | 购电电量费（美元） | 购电峰值（kW） | 超限小时 | 车辆达标天数 | 温度违约小时 | 全部目标达标天数 |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for name, label in STRATEGIES.items():
        m = summary["strategies"][name]
        lines.append(f"| {label} | {m['cost']:.2f} | {m['peak_kw']:.2f} | {m['over_limit_hours']} | "
                     f"{m['ev_completed_days']} | {m['comfort_breach_hours']} | {m['all_targets_met_days']} |")
    for name, match in summary["matched_service_cost"].items():
        if match["days"]:
            lines.append(f"\n均满足室温和车辆任务的 {match['days']} 天，联合排程较{STRATEGIES[name]}"
                         f"的购电电量费变化 {match['joint_minus_baseline_usd']:+.2f} 美元。")
    lines.append(f"\n逐小时记录 {summary['hourly_csv_path']}")
    return "\n".join(lines)


def worker(root):
    from .rolling_solver import plan_window

    request = json.loads((root / "input.json").read_text())
    days = []
    for record in request["records"]:
        try:
            days.append(evaluate_office(record, request["margin_kw"], plan_window))
        except ValueError as exc:
            raise ValueError(f"{record['scenario']['target_date']} {exc}") from exc
    write_json(root / "details.json", days)


if __name__ == "__main__":
    try:
        worker(Path(sys.argv[1]))
    except ValueError as exc:
        print(exc)
        raise SystemExit(1) from None
