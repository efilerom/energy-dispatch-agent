"""Generate and replay a single CityLearn storage dispatch scenario."""

import sqlite3
import subprocess
import tempfile
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .data import BUILDING, FIRST_FULL_DAY, LAST_FULL_DAY, REVISION, read_day
from .emhass import (
    EVSession, GRID_LIMIT_KW, InfeasiblePlan, bill, citylearn_battery, fixed_peak_valley,
    grid_imports, measure, read_tariff, solve, solve_joint, write_json,
)

FIRST_TARGET_DAY = FIRST_FULL_DAY + timedelta(days=1)
DEFAULT_EMHASS = Path("data/emhass/runtime/venv/bin/emhass")
DEFAULT_RUNS = Path("data/emhass/runs")
POLICY_LABELS = {
    "no_battery": "停用电池", "fixed_peak_valley": "固定峰谷", "emhass": "EMHASS",
    "immediate_charge": "到站即充，停用电池", "battery_only": "到站即充，仅优化电池",
    "joint": "光储充联合排程",
}


def dispatch_date(value):
    try:
        target = date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError("目标回放日期须为 YYYY-MM-DD") from None
    if value != target.isoformat():
        raise ValueError("目标回放日期须为 YYYY-MM-DD")
    if not FIRST_TARGET_DAY <= target <= LAST_FULL_DAY:
        raise ValueError(f"可排程目标日期为 {FIRST_TARGET_DAY} 至 {LAST_FULL_DAY}")
    return target


def joint_plans(executable, run, load, pv, prices, battery, ev, import_limit):
    immediate = ev.immediate_power()
    immediate_load = [demand + ev_kw for demand, ev_kw in zip(load, immediate, strict=True)]
    optimized = solve_joint(executable, run / "emhass", load, pv, prices, battery, ev, import_limit)
    plans = {"immediate_charge": ([0.0] * 24, None, immediate)}
    try:
        power, soc = solve(executable, run / "battery-only", immediate_load, pv, prices, battery,
                           grid_limit_kw=GRID_LIMIT_KW, import_limit_kw=import_limit, solver_threads=1)
        plans["battery_only"] = (power, soc, immediate)
    except InfeasiblePlan:
        plans["battery_only"] = None
    plans["joint"] = optimized
    return plans


def compare_dispatch_plans(
    database: Path,
    arguments: dict,
    previous: dict | None = None,
    *,
    executable: Path = DEFAULT_EMHASS,
    runs: Path = DEFAULT_RUNS,
) -> dict:
    fields = {"target_date", "minimum_soc_pct", "ev", "import_limit_kw"}
    if not isinstance(arguments, dict) or not arguments or arguments.keys() - fields:
        raise ValueError("请给出日期、最低 SOC、充电任务或购电上限")
    prior = previous["scenario"] if previous else {}
    target_date = arguments.get("target_date", prior.get("target_date"))
    minimum_soc_pct = arguments.get("minimum_soc_pct", prior.get("minimum_soc_pct"))
    if target_date is None or minimum_soc_pct is None:
        raise ValueError("首次排程需要目标回放日期和最低 SOC 百分比")
    target = dispatch_date(target_date)
    if type(minimum_soc_pct) not in (int, float) or not 0 <= minimum_soc_pct <= 100:
        raise ValueError("最低 SOC 须为 0 至 100 的百分数，例如 50")
    battery = citylearn_battery(minimum_soc_pct / 100)
    if battery.minimum_soc > min(battery.initial_soc, battery.final_soc):
        raise ValueError("无法排程，最低 SOC 高于该场景设定的起始和期末 SOC 80%")
    ev_spec = arguments.get("ev", prior.get("ev"))
    ev = None
    if ev_spec is not None:
        if not isinstance(ev_spec, dict) or ev_spec.keys() != {
            "arrival_hour", "departure_hour", "energy_kwh", "power_kw",
        }:
            raise ValueError("车辆任务须同时给出整点到站、离场时间、充电需求和固定功率")
        ev = EVSession(**ev_spec)
    import_limit = arguments.get("import_limit_kw", prior.get("import_limit_kw", GRID_LIMIT_KW))
    if type(import_limit) not in (int, float) or not 0 < import_limit <= GRID_LIMIT_KW:
        raise ValueError("购电上限须大于 0 且不超过场景的 12 kW 接入上限")
    if ev is None and "import_limit_kw" in arguments and import_limit != GRID_LIMIT_KW:
        raise ValueError("自定义购电上限用于带车辆充电任务的联合排程")
    executable = executable.resolve()
    if not executable.is_file():
        raise ValueError(f"EMHASS CLI 尚未安装，请按 README 部署。预期路径 {executable}")

    scenario = {
        "building": BUILDING,
        "citylearn_revision": REVISION,
        "target_date": target_date,
        "forecast_source_date": (target - timedelta(days=1)).isoformat(),
        "forecast_method": "previous_day_same_hour",
        "objective": "minimize_grid_purchase_cost",
        "minimum_soc_pct": minimum_soc_pct,
        "battery": asdict(battery),
        "maximum_soc_pct": 100,
        "grid_limit_kw": GRID_LIMIT_KW,
        "export_price_per_kwh": 0,
    }
    if ev is not None:
        scenario.update(ev=asdict(ev), import_limit_kw=import_limit)
    same_day = target_date == prior.get("target_date")
    runs.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="joint-" if ev else "dispatch-", dir=runs.resolve()))
    try:
        if same_day:
            forecast = previous["forecast"]
        else:
            history = read_day(database, scenario["forecast_source_date"])
            forecast = {
                "load_kwh": [row["load_kwh"] for row in history],
                "pv_kwh": [row["pv_kwh"] for row in history],
                "price_per_kwh": read_tariff(database, target_date),
            }
        load, pv, prices = forecast["load_kwh"], forecast["pv_kwh"], forecast["price_per_kwh"]
        if ev is not None:
            plans = joint_plans(executable, run, load, pv, prices, battery, ev, import_limit)
        else:
            fixed_power, fixed_soc = fixed_peak_valley(load, pv, prices, battery, GRID_LIMIT_KW)
            emhass_power, emhass_soc = solve(
                executable, run / "emhass", load, pv, prices, battery,
                grid_limit_kw=GRID_LIMIT_KW, solver_threads=1,
            )
            no_ev = [0.0] * 24
            plans = {
                "no_battery": ([0.0] * 24, None, no_ev),
                "fixed_peak_valley": (fixed_power, [battery.initial_soc, *fixed_soc], no_ev),
                "emhass": (emhass_power, emhass_soc, no_ev),
            }

        # The target day's observed load and PV are used only to evaluate finished plans.
        if same_day:
            replay = previous["replay"]
        else:
            actual = read_day(database, target_date)
            replay = {
                "load_kwh": [row["load_kwh"] for row in actual],
                "pv_kwh": [row["pv_kwh"] for row in actual],
            }
        actual_load, actual_pv = replay["load_kwh"], replay["pv_kwh"]
        policies = {}
        for name, plan in plans.items():
            if plan is None:
                policies[name] = {"status": "Infeasible", "forecast": None, "replay": None,
                                  "minimum_soc": None, "terminal_soc": None}
                continue
            power, soc, vehicle = plan
            demand = [a + b for a, b in zip(load, vehicle, strict=True)]
            observed = [a + b for a, b in zip(actual_load, vehicle, strict=True)]
            policies[name] = {
                "battery_kw": power,
                "soc_end_of_hour": soc[1:] if soc is not None else None,
                "minimum_soc": min(soc) if soc is not None else None,
                "terminal_soc": soc[-1] if soc is not None else None,
                "forecast": bill(demand, pv, prices, power) if ev else measure(load, pv, prices, power),
                "replay": bill(observed, actual_pv, prices, power) if ev else measure(actual_load, actual_pv, prices, power),
                "grid_import_kwh_by_hour": {
                    "forecast": grid_imports(demand, pv, power),
                    "replay": grid_imports(observed, actual_pv, power),
                },
            }
            if ev is not None:
                policies[name]["ev_kw"] = vehicle
                policies[name]["import_limit_exceeded_hours"] = {
                    mode: [hour for hour, value in enumerate(values) if value > import_limit + 1e-5]
                    for mode, values in policies[name]["grid_import_kwh_by_hour"].items()
                }
                policies[name]["status"] = (
                    "AboveImportLimit" if policies[name]["import_limit_exceeded_hours"]["forecast"] else "Feasible"
                )
        if ev is None and policies["emhass"]["forecast"]["cost"] > policies["fixed_peak_valley"]["forecast"]["cost"] + 1e-5:
            raise ValueError("EMHASS 方案在预测输入下的费用高于可行的固定峰谷方案")
        result = {
            "status": "Optimal",
            "run_directory": str(run),
            "scenario": scenario,
            "forecast": forecast,
            "replay": replay,
            "policies": policies,
        }
        if ev is not None:
            result["finished_at"] = datetime.now(timezone.utc).isoformat()
        if same_day and scenario.get("ev") == prior.get("ev"):
            result["change_from_previous"] = {
                "run_directory": previous["run_directory"],
                "minimum_soc_pct": prior["minimum_soc_pct"],
                "policies": {
                    name: {
                        mode: {
                            metric: value - previous["policies"][name][mode][metric]
                            for metric, value in policy[mode].items()
                        }
                        for mode in ("forecast", "replay")
                    }
                    for name, policy in policies.items()
                    if policy["forecast"] is not None and previous["policies"][name]["forecast"] is not None
                },
            }
        pending_result = run / "result.json.tmp"
        write_json(pending_result, result)
        pending_result.replace(run / "result.json")
    except subprocess.TimeoutExpired:
        raise ValueError(f"EMHASS 求解超时。详见 {run}") from None
    except InfeasiblePlan as exc:
        raise InfeasiblePlan(f"{exc}。详见 {run}") from None
    except (OSError, sqlite3.Error, KeyError, ValueError, subprocess.CalledProcessError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        raise ValueError(f"排程失败（{detail}）。详见 {run}") from None
    return result


def render_dispatch(result: dict) -> str:
    scenario = result["scenario"]
    forecast = result["forecast"]
    lines = [
        f"目标回放日 {scenario['target_date']}，用 {scenario['forecast_source_date']} 的同小时负荷和光伏作预测。"
        f"最低 SOC {scenario['minimum_soc_pct']:g}%，期末目标 SOC 80%。",
        f"预计全天负荷 {sum(forecast['load_kwh']):.2f} kWh，光伏发电 {sum(forecast['pv_kwh']):.2f} kWh。",
        "",
        "| 方案 | 预计费用 | 回放费用 | 预计购电峰值（kW） | 回放购电峰值（kW） |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for name, policy in result["policies"].items():
        forecast, replay = policy["forecast"], policy["replay"]
        if forecast is None:
            lines.append(f"| {POLICY_LABELS[name]} | 不可行 | — | — | — |")
            continue
        lines.append(
            f"| {POLICY_LABELS[name]} | {forecast['cost']:.4f} | {replay['cost']:.4f} | "
            f"{forecast['peak_kw']:.3f} | {replay['peak_kw']:.3f} |"
        )
    optimized = result["policies"]["joint" if "ev" in scenario else "emhass"]
    if "ev" in scenario:
        ev = scenario["ev"]
        hours = "、".join(f"{hour:02d}:00" for hour, power in enumerate(optimized["ev_kw"]) if power > 1e-5)
        exceeded = optimized["import_limit_exceeded_hours"]["replay"]
        lines.extend([
            "",
            f"车辆于 {hours} 开始相应小时的充电，离场前计划充入 {ev['energy_kwh']:g} kWh。"
            f"购电上限 {scenario['import_limit_kw']:g} kW，回放超限 {len(exceeded)} 个小时。",
        ])
    charge_hours = "、".join(
        f"{hour:02d}:00" for hour, power in enumerate(optimized["battery_kw"]) if power < -1e-5
    )
    discharge_hours = "、".join(
        f"{hour:02d}:00" for hour, power in enumerate(optimized["battery_kw"]) if power > 1e-5
    )
    lines.extend([
        "",
        f"EMHASS 充电时段为 {charge_hours or '无'}，放电时段为 {discharge_hours or '无'}，"
        "时间表示一小时时段的起点。",
        f"EMHASS 方案最低 SOC {optimized['minimum_soc']:.1%}，期末 SOC {optimized['terminal_soc']:.1%}。"
        "费用以数据集货币单位计。回放按原计划和目标日实测负荷、光伏重算。",
    ])
    if change := result.get("change_from_previous"):
        changes = change["policies"]["joint" if "ev" in scenario else "emhass"]
        lines.append(
            f"沿用同一日期和预测。相对上一轮最低 SOC {change['minimum_soc_pct']:g}% 的 EMHASS 方案，"
            f"预计费用变化 {changes['forecast']['cost']:+.4f}，"
            f"回放费用变化 {changes['replay']['cost']:+.4f}，"
            f"预计购电峰值变化 {changes['forecast']['peak_kw']:+.3f} kW，"
            f"回放购电峰值变化 {changes['replay']['peak_kw']:+.3f} kW。"
        )
    return "\n".join(lines)
