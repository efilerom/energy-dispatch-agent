"""Replay a fixed dispatch and hourly replanning against identical observations."""

import csv
import json
import re
import subprocess
import sys
import tempfile
from math import fsum
from pathlib import Path

from .dispatch import DEFAULT_EMHASS, DEFAULT_RUNS, dispatch_date
from .emhass import bill, close, write_json

EXCESS_TOLERANCE = 1e-5
EVENT_FIELDS = {
    "early_departure": {"type", "announced_hour", "departure_hour"},
    "pv_drop": {"type", "start_hour", "end_hour", "fraction"},
    "soc_reserve": {"type", "announced_hour", "start_hour", "end_hour", "minimum_soc_pct"},
}


def validated_events(events):
    if not isinstance(events, list):
        raise ValueError("events 须为场景列表")
    for event in events:
        if (not isinstance(event, dict) or not isinstance(event.get("type"), str)
                or EVENT_FIELDS.get(event["type"]) != event.keys()):
            raise ValueError("事件须为车辆提前离场、光伏降幅或临时 SOC 下限，并提供对应字段")
        for key, value in event.items():
            if key.endswith("_hour") and (type(value) is not int or not 0 <= value <= 24):
                raise ValueError("事件时间须为 0 至 24 的整点")
        kind = event["type"]
        if kind == "early_departure":
            if not event["announced_hour"] <= event["departure_hour"] < 24:
                raise ValueError("提前离场的通知须不迟于新离场时间")
            continue
        if not event["start_hour"] < event["end_hour"]:
            raise ValueError("事件结束须晚于开始")
        if kind == "pv_drop":
            if type(event["fraction"]) not in (int, float) or not 0 <= event["fraction"] < 1:
                raise ValueError("光伏出力系数须为 0 至小于 1")
        elif (event["announced_hour"] > event["start_hour"]
              or type(event["minimum_soc_pct"]) not in (int, float)
              or not 0 <= event["minimum_soc_pct"] <= 100):
            raise ValueError("SOC 约束须在生效前发布，目标为 0–100%")
    return events


def revised_forecast(forecast, load_seen, pv_seen, hour):
    """Correct near-term forecasts using only completed intervals."""
    load, pv = forecast["load_kwh"], forecast["pv_kwh"]
    recent = range(max(0, hour - 3), hour)
    residuals = [load_seen[i] - load[i] for i in recent]
    load_bias = fsum(residuals) / len(residuals) if residuals else 0
    sun_indices = [i for i in recent if pv[i] > 0.1]
    pv_scale = (fsum(pv_seen[i] for i in sun_indices) / fsum(pv[i] for i in sun_indices)
                if sun_indices else 1)
    pv_scale = min(1.8, pv_scale)
    demand, solar = [], []
    for future in range(hour, 24):
        weight = max(0, 1 - (future - hour) / 4)
        demand.append(max(0, load[future] + weight * load_bias))
        solar.append(min(4.0, pv[future] * (1 + weight * (pv_scale - 1))))
    return demand, solar


def energy_after(energy, battery_kw, battery):
    efficiency = battery["efficiency"]
    return energy + max(0, -battery_kw) * efficiency - max(0, battery_kw) / efficiency


def evaluate_day(record, events, margin_kw, solver, *, cooling=None, fixed_cooling_kw=None):
    scenario = record["scenario"]
    battery, ev = scenario["battery"], scenario["ev"]
    cap, capacity = scenario["import_limit_kw"], battery["capacity_kwh"]
    forecast = record["forecast"]
    prices = forecast["price_per_kwh"]
    actual = record["replay"]
    load, pv = actual["load_kwh"], list(actual["pv_kwh"])
    early = [event for event in events if event["type"] == "early_departure"]
    reserves = [event for event in events if event["type"] == "soc_reserve"]
    for event in events:
        if event["type"] == "pv_drop":
            for hour in range(event["start_hour"], event["end_hour"]):
                pv[hour] *= event["fraction"]

    def departure_at(hour):
        return min([ev["departure_hour"]] +
                   [event["departure_hour"] for event in early if event["announced_hour"] <= hour])

    def floor_at(hour, known_at):
        return max([battery["minimum_soc"]] + [
            event["minimum_soc_pct"] / 100 for event in reserves
            if event["announced_hour"] <= known_at and event["start_hour"] <= hour < event["end_hour"]
        ])

    if cooling is None:
        baseline = record["policies"]["joint"]
        fixed_ev = [kw if hour < departure_at(hour) else 0 for hour, kw in enumerate(baseline["ev_kw"])]
        base_power = baseline["battery_kw"]
    else:
        indoor = cooling.initial_c
    size = ev["power_kw"]
    remaining = round(ev["energy_kwh"] / size)
    energy = battery["initial_soc"] * capacity
    trace = []
    for hour in range(24):
        predicted_load, predicted_pv = revised_forecast(forecast, load[:hour], pv[:hour], hour)
        cutoff = departure_at(hour)
        floors = [floor_at(i, hour) for i in range(hour, 24)]
        available = [int(ev["arrival_hour"] <= i < cutoff) for i in range(hour, 24)]
        margin = [margin_kw * max(0, 1 - offset / 4) for offset in range(24 - hour)]
        station_demand = predicted_load
        solver_options = {}
        if fixed_cooling_kw is not None:
            station_demand = [d + c for d, c in zip(predicted_load, fixed_cooling_kw[hour:], strict=True)]
        elif cooling is not None:
            solver_options["cooling"] = cooling.remaining(hour, indoor)
        plan = solver(station_demand, predicted_pv, prices[hour:], battery, energy, size, available,
                      remaining, cap, margin, floors, **solver_options)
        battery_kw, ev_kw = plan["battery_kw"][0], plan["ev_kw"][0]
        hvac_kw = fixed_cooling_kw[hour] if fixed_cooling_kw is not None else plan.get("hvac_kw", [0])[0]
        if abs(battery_kw) > battery["power_kw"] + EXCESS_TOLERANCE:
            raise ValueError("滚动方案超出电池功率边界")
        if ev_kw and (not available[0] or remaining <= 0):
            raise ValueError("滚动方案超出车辆时间窗或剩余充电量")
        initial = energy / capacity
        energy = energy_after(energy, battery_kw, battery)
        soc = energy / capacity
        if not battery["minimum_soc"] - EXCESS_TOLERANCE <= soc <= 1 + EXCESS_TOLERANCE:
            raise ValueError("滚动方案超出电池物理 SOC 边界")
        remaining -= round(ev_kw / size)
        step = {
            "hour": hour, "observed_through_hour": hour - 1,
            "soc_at_start": initial, "soc_at_end": soc, "minimum_soc_at_end": floors[0],
            "ev_departure_hour": cutoff, "ev_remaining_kwh": remaining * size,
            "battery_kw": battery_kw, "ev_kw": ev_kw,
            "known_events": [
                event for event in (*early, *reserves)
                if event["announced_hour"] <= hour < event.get("end_hour", event.get("departure_hour", 24))
            ],
            "forecast_load_kwh": predicted_load[0], "forecast_pv_kwh": predicted_pv[0],
            "observed_load_kwh": load[hour], "observed_pv_kwh": pv[hour],
            "import_kw": max(0, load[hour] - pv[hour] - battery_kw + ev_kw + hvac_kw),
        }
        if cooling is None:
            step.update(fixed_battery_kw=base_power[hour], fixed_ev_kw=fixed_ev[hour])
        else:
            if not -EXCESS_TOLERANCE <= hvac_kw <= cooling.maximum_kw + EXCESS_TOLERANCE:
                raise ValueError("滚动方案超出空调功率边界")
            indoor = cooling.after(indoor, hvac_kw, hour)
            step.update(hvac_kw=hvac_kw, indoor_c_at_end=indoor)
        trace.append(step)
    close(energy / capacity, battery["final_soc"], "rolling terminal SOC")
    if cooling is not None:
        close(indoor, cooling.terminal_c, "rolling terminal room temperature")

    def metrics(battery_kw, ev_kw, soc, hvac_kw):
        combined = [d + e + c for d, e, c in zip(load, ev_kw, hvac_kw, strict=True)]
        result = bill(combined, pv, prices, battery_kw)
        result["over_limit_hours"] = sum(
            d - s - b > cap + EXCESS_TOLERANCE for d, s, b in zip(combined, pv, battery_kw, strict=True)
        )
        result["ev_shortfall_kwh"] = max(0, ev["energy_kwh"] - fsum(ev_kw))
        result["reserve_breach_hours"] = sum(
            value < floor_at(hour, hour) - EXCESS_TOLERANCE for hour, value in enumerate(soc)
        )
        return result

    result = {
        "date": scenario["target_date"],
        "rolling": metrics([s["battery_kw"] for s in trace], [s["ev_kw"] for s in trace],
                           [s["soc_at_end"] for s in trace], [s.get("hvac_kw", 0) for s in trace]),
        "steps": trace,
    }
    if cooling is None:
        result["fixed"] = metrics(base_power, fixed_ev, baseline["soc_end_of_hour"], [0] * len(load))
    return result


def summarize_day_results(days):
    def summarize(strategy):
        results = [day[strategy] for day in days]
        return {
            "cost": fsum(item["cost"] for item in results),
            "peak_kw": max(item["peak_kw"] for item in results),
            "over_limit_days": sum(item["over_limit_hours"] > 0 for item in results),
            "over_limit_hours": sum(item["over_limit_hours"] for item in results),
            "ev_completed_days": sum(item["ev_shortfall_kwh"] <= EXCESS_TOLERANCE for item in results),
            "ev_shortfall_kwh": fsum(item["ev_shortfall_kwh"] for item in results),
            "reserve_breach_hours": sum(item["reserve_breach_hours"] for item in results),
        }

    comparable = [
        day for day in days if all(
            day[mode]["ev_shortfall_kwh"] <= EXCESS_TOLERANCE and day[mode]["reserve_breach_hours"] == 0
            for mode in ("fixed", "rolling")
        )
    ]
    return {"days": len(days), "fixed": summarize("fixed"), "rolling": summarize("rolling"),
            "matched_service_days": len(comparable),
            "matched_cost_delta": fsum(day["rolling"]["cost"] - day["fixed"]["cost"] for day in comparable)
            if comparable else None}


def read_replay_batch(runs, replay_id, target):
    if not isinstance(replay_id, str) or not re.fullmatch(r"replay-[a-z0-9_]+", replay_id):
        raise ValueError("请输入已有联合回放批次编号 replay-…")
    source = runs / replay_id
    if not (source / "manifest.json").is_file():
        raise ValueError(f"找不到已完成的联合回放批次 {replay_id}")
    manifest = json.loads((source / "manifest.json").read_text())
    if target is not None:
        target = dispatch_date(target).isoformat()
    selected = [day for day in manifest["days"] if target is None or day["target_date"] == target]
    if not selected:
        raise ValueError("该日期不在回放批次中")
    records = [json.loads((source / day["run_id"] / "result.json").read_text())
               for day in selected if day["status"] == "Optimal"]
    if not records:
        raise ValueError("所选日期均没有可用的日前联合方案")
    return selected, records


def replay_intraday(arguments, *, runs=DEFAULT_RUNS, python=None):
    if not isinstance(arguments, dict) or arguments.keys() - {"replay_id", "target_date", "events", "margin_kw"}:
        raise ValueError("滚动回放需指定批次，可选日期、事件和购电预留")
    replay_id = arguments.get("replay_id")
    events = validated_events(arguments.get("events", []))
    margin = arguments.get("margin_kw", 0.35)
    if type(margin) not in (int, float) or not 0 <= margin <= 2:
        raise ValueError("仿真购电预留须为 0–2 kW")
    selected, records = read_replay_batch(runs, replay_id, arguments.get("target_date"))
    for record in records:
        if any(event["type"] == "early_departure" and event["departure_hour"] >= record["scenario"]["ev"]["departure_hour"]
               for event in events):
            raise ValueError("新离场时间须早于原离场时间")
        if margin >= record["scenario"]["import_limit_kw"]:
            raise ValueError("购电预留须小于场景的购电上限")

    runtime = Path(python) if python else DEFAULT_EMHASS.with_name("python")
    runtime = runtime.absolute()
    if not runtime.is_file():
        raise ValueError("找不到项目的求解环境，请按 README 配置 EMHASS 虚拟环境")
    output = Path(tempfile.mkdtemp(prefix="rolling-", dir=runs.resolve()))
    write_json(output / "input.json", {"records": records, "events": events, "margin_kw": margin})
    try:
        worker = subprocess.run([str(runtime), "-m", "energy_dispatch.rolling", str(output)],
                                capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        raise ValueError(f"滚动回放超时。详见 {output}") from None
    (output / "solver.log").write_text(worker.stdout + worker.stderr)
    if worker.returncode:
        raise ValueError(f"滚动回放未完成。详见 {output / 'solver.log'}")
    details = json.loads((output / "details.json").read_text())
    summary = {"rolling_id": output.name, "source_replay_id": replay_id,
               "requested_days": len(selected), "events": events, "margin_kw": margin,
               **summarize_day_results(details), "details_path": str(output / "details.json"),
               "csv_path": str(output / "daily.csv")}
    rows = [{"date": day["date"], **{f"{mode}_{key}": value for mode in ("fixed", "rolling")
                                    for key, value in day[mode].items()}} for day in details]
    with (output / "daily.csv").open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    pending = output / "summary.json.tmp"
    write_json(pending, summary)
    pending.replace(output / "summary.json")
    return summary


def replay_state(arguments, *, runs=DEFAULT_RUNS):
    if not isinstance(arguments, dict) or arguments.keys() != {"rolling_id", "target_date", "hour"}:
        raise ValueError("查询状态须给出滚动批次、日期及小时")
    run_id, hour = arguments["rolling_id"], arguments["hour"]
    target = dispatch_date(arguments["target_date"]).isoformat()
    if not isinstance(run_id, str) or not re.fullmatch(r"rolling-[a-z0-9_]+", run_id):
        raise ValueError("编号须来自已完成的滚动回放")
    if type(hour) is not int or not 0 <= hour < 24:
        raise ValueError("查询小时须为 0–23 的整数")
    root = runs / run_id
    if not (root / "summary.json").is_file():
        raise ValueError("找不到该滚动回放批次")
    days = json.loads((root / "details.json").read_text())
    for day in days:
        if day["date"] == target:
            return {"rolling_id": run_id, "target_date": target, **day["steps"][hour]}
    raise ValueError("该滚动回放没有所查日期")


def render_intraday(summary):
    fixed, rolling = summary["fixed"], summary["rolling"]
    lines = [
        f"滚动仿真 {summary['rolling_id']}，{summary['days']}/{summary['requested_days']} 天。",
        "固定日前方案 → 日内滚动方案：",
        f"购电超限 {fixed['over_limit_days']} → {rolling['over_limit_days']} 天，"
        f"{fixed['over_limit_hours']} → {rolling['over_limit_hours']} 小时，"
        f"峰值 {fixed['peak_kw']:.2f} → {rolling['peak_kw']:.2f} kW。",
        f"车辆达标 {fixed['ev_completed_days']} → {rolling['ev_completed_days']} 天，"
        f"缺电 {fixed['ev_shortfall_kwh']:.2f} → {rolling['ev_shortfall_kwh']:.2f} kWh，"
        f"临时备用约束违约 {fixed['reserve_breach_hours']} → {rolling['reserve_breach_hours']} 小时。",
    ]
    if summary["matched_service_days"]:
        lines.append(f"两种方案均满足车辆与备用要求的 {summary['matched_service_days']} 天，"
                     f"滚动方案购电费用变化 {summary['matched_cost_delta']:+.2f} 美元。")
    lines.append(f"逐日结果 {summary['csv_path']}")
    return "\n".join(lines)


def render_replay_state(result):
    text = (
        f"{result['target_date']} {result['hour']:02d}:00 回放。"
        f"电池 SOC {result['soc_at_start']:.1%} → {result['soc_at_end']:.1%}，"
        f"本时段末最低要求 {result['minimum_soc_at_end']:.1%}。"
        f"车辆离场 {result['ev_departure_hour']:02d}:00，本时段末尚需 {result['ev_remaining_kwh']:g} kWh。"
        f"该时段购电 {result['import_kw']:.2f} kW。电池净功率 {result['battery_kw']:+.2f} kW。"
    )
    if "fixed_ev_kw" in result:
        text += (f"与固定方案相比，车辆功率 {result['fixed_ev_kw']:g} → {result['ev_kw']:g} kW，"
                 f"电池净功率 {result['fixed_battery_kw']:+.2f} → {result['battery_kw']:+.2f} kW。")
    labels = {"early_departure": "车辆提前离场", "soc_reserve": "临时 SOC 要求"}
    if result.get("known_events"):
        text += "当时已知事件为" + "、".join(dict.fromkeys(labels[e["type"]] for e in result["known_events"])) + "。"
    return text


def worker(directory):
    from .rolling_solver import plan_window

    request = json.loads((directory / "input.json").read_text())
    result = [evaluate_day(row, request["events"], request["margin_kw"], plan_window)
              for row in request["records"]]
    write_json(directory / "details.json", result)


if __name__ == "__main__":
    worker(Path(sys.argv[1]))
