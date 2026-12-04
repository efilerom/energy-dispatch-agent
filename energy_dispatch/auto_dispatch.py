"""Event-time site replanning and separate end-of-day settlement."""

import json
import subprocess
import sys
from math import fsum, isfinite
from pathlib import Path

from .dispatch import DEFAULT_EMHASS, dispatch_date
from .emhass import close, grid_imports
from .rolling import EXCESS_TOLERANCE as TOLERANCE, energy_after, revised_forecast, validated_events

CHANGE_FIELDS = {
    "early_departure": {"departure_hour"},
    "soc_reserve": {"start_hour", "end_hour", "minimum_soc_pct"},
    "pv_drop": {"start_hour", "end_hour", "fraction"},
    "pv_factor": {"start_hour", "end_hour", "fraction"},
    "calendar_load": {"start_hour", "end_hour", "extra_kw"},
    "tariff_change": {"start_hour", "end_hour", "price_per_kwh"},
}
STRESS_KW = 0.75
STRESS_HOURS = 2


def read_event(event):
    required = {"id", "type", "replay_id", "target_date"}
    if not isinstance(event, dict) or not required <= event.keys():
        raise ValueError("事件须提供 id、type、replay_id、target_date")
    if not isinstance(event["id"], str) or not 0 < len(event["id"].strip()) <= 128:
        raise ValueError("事件编号须为 1–128 个字符")
    dispatch_date(event["target_date"])
    if event["type"] == "close_day" and event.keys() == required:
        return event
    if event["type"] == "review":
        fields = required | {"hour", "review_of", "changes"}
        if event.keys() != fields or not isinstance(event["review_of"], str) or not event["review_of"]:
            raise ValueError("复核需要原事件编号、整点和修订项")
        changes = event["changes"]
        if not isinstance(changes, list) or not changes:
            raise ValueError("复核至少需要一个修订项")
        for change in changes:
            if not isinstance(change, dict) or change.get("type") not in ("set_departure", "set_reserve"):
                raise ValueError("人工复核仅支持离场时间和临时备用下限")
            hour = event["hour"]
            if type(hour) is not int or not 0 <= hour < 24:
                raise ValueError("复核整点须为 0–23")
            if change["type"] == "set_departure":
                departure = change.get("departure_hour")
                if (change.keys() != {"type", "departure_hour"} or type(departure) is not int
                        or not hour <= departure <= 24):
                    raise ValueError("新离场时间须为复核整点至 24:00")
            else:
                reserve = {**change, "type": "soc_reserve"}
                read_event({**{key: event[key] for key in required}, "type": "change",
                            "hour": hour, "changes": [reserve]})
        return event
    if event["type"] == "site_tick" and event.keys() == required | {"hour"}:
        if type(event["hour"]) is not int or not 0 <= event["hour"] < 24:
            raise ValueError("站点观测时间须为 0–23 的整点")
        return event
    if event["type"] != "change" or event.keys() != required | {"hour", "changes"}:
        raise ValueError("事件类型或字段须符合 change、site_tick 或 close_day")
    hour, changes = event["hour"], event["changes"]
    if type(hour) is not int or not 0 <= hour < 24 or not isinstance(changes, list) or not changes:
        raise ValueError("调整事件需要 0–23 的通知整点及非空变化列表")
    for change in changes:
        kind = change.get("type") if isinstance(change, dict) else None
        if not isinstance(kind, str) or kind not in CHANGE_FIELDS or change.keys() != CHANGE_FIELDS[kind] | {"type"}:
            raise ValueError("变化类型或对应字段无效")
        if kind in {"early_departure", "soc_reserve", "pv_drop"}:
            original = {**change, "announced_hour": hour} if kind != "pv_drop" else change
            validated_events([original])
        if kind != "early_departure":
            start, end = change["start_hour"], change["end_hour"]
            if type(start) is not int or type(end) is not int or not hour <= start < end <= 24:
                raise ValueError("变化须在通知整点或之后开始，结束不晚于 24:00")
        if kind in {"calendar_load", "tariff_change"}:
            key = "extra_kw" if kind == "calendar_load" else "price_per_kwh"
            value = change[key]
            if type(value) not in (int, float) or not isfinite(value) or value < 0:
                raise ValueError(f"{key} 须为非负有限数")
        if kind == "pv_factor" and (type(change["fraction"]) not in (int, float)
                                     or not 0 <= change["fraction"] <= 1.5):
            raise ValueError("光伏预报系数须为 0–1.5")
    return event


def apply_changes(record, changes):
    scenario = record["scenario"]
    ev = scenario["ev"].copy()
    floors = [scenario["battery"]["minimum_soc"]] * 24
    policy_floors = [0.0] * 24
    rate = record["forecast"]["price_per_kwh"].copy()
    solar = [1.0] * 24
    extra = [0.0] * 24
    for change in changes:
        kind = change["type"]
        if kind == "set_departure":
            ev["departure_hour"] = change["departure_hour"]
            continue
        if kind == "early_departure":
            ev["departure_hour"] = min(ev["departure_hour"], change["departure_hour"])
            continue
        for hour in range(change["start_hour"], change["end_hour"]):
            if kind == "policy_reserve":
                policy_floors[hour] = max(policy_floors[hour], change["minimum_soc_pct"] / 100)
            elif kind == "set_reserve":
                floors[hour] = max(scenario["battery"]["minimum_soc"], change["minimum_soc_pct"] / 100)
            elif kind == "soc_reserve":
                floors[hour] = max(floors[hour], change["minimum_soc_pct"] / 100)
            elif kind in {"pv_drop", "pv_factor"}:
                solar[hour] = change["fraction"]
            elif kind == "calendar_load":
                extra[hour] += change["extra_kw"]
            elif kind == "tariff_change":
                rate[hour] = change["price_per_kwh"]
    return ev, [max(a, b) for a, b in zip(floors, policy_floors, strict=True)], rate, solar, extra


def original_plan(record):
    plan = record["policies"]["joint"]
    return {key: plan[key] for key in ("battery_kw", "ev_kw")}


def score_plan(plan, battery, ev, floors, cap, start, load, pv, prices):
    power, vehicle = plan["battery_kw"], plan["ev_kw"]
    energy = battery["initial_soc"] * battery["capacity_kwh"]
    soc = []
    for kw in power:
        energy = energy_after(energy, kw, battery)
        soc.append(energy / battery["capacity_kwh"])
    delivered = fsum(vehicle[:ev["departure_hour"]])
    demand = [d + v for d, v in zip(load, vehicle[start:], strict=True)]
    imported = grid_imports(demand, pv, power[start:])
    return {
        "cost": fsum(amount * rate for amount, rate in zip(imported, prices, strict=True)),
        "import_kwh": fsum(imported), "peak_kw": max(imported),
        "grid_excess_kwh": fsum(max(0, p - cap) for p in imported),
        "over_limit_hours": sum(p > cap + TOLERANCE for p in imported),
        "ev_served_kwh": delivered, "ev_shortfall_kwh": max(0, ev["energy_kwh"] - delivered),
        "reserve_breach_hours": sum(value < floor - TOLERANCE for value, floor in zip(soc, floors, strict=True)),
        "minimum_soc": min(soc), "maximum_soc": max(soc), "terminal_soc": soc[-1],
    }


def service_met(metrics):
    return metrics["ev_shortfall_kwh"] <= TOLERANCE and metrics["reserve_breach_hours"] == 0


def physical_ev(plan, ev, frozen=0):
    # Commands already executed before the new notice stay frozen.
    return {**plan, "ev_kw": [kw if hour < frozen or ev["arrival_hour"] <= hour < ev["departure_hour"] else 0.0
                              for hour, kw in enumerate(plan["ev_kw"])]}


class EventPlanning:
    def __init__(self, record, previous, changes, hour, solver=None):
        self.hour = hour
        self.solver = solver or solve_in_runtime
        self.battery = record["scenario"]["battery"]
        self.cap = record["scenario"]["import_limit_kw"]
        self.ev, self.floors, prices, solar, extra = apply_changes(record, changes)
        self.previous = physical_ev(previous, self.ev, frozen=hour)
        data = record["replay"]
        load, pv = revised_forecast(record["forecast"], data["load_kwh"][:hour], data["pv_kwh"][:hour], hour)
        self.load = [d + add for d, add in zip(load, extra[hour:], strict=True)]
        self.pv = [p * scale for p, scale in zip(pv, solar[hour:], strict=True)]
        self.prices = prices[hour:]
        self.energy = self.battery["initial_soc"] * self.battery["capacity_kwh"]
        for kw in previous["battery_kw"][:hour]:
            self.energy = energy_after(self.energy, kw, self.battery)

    def metrics(self, plan):
        score = score_plan(plan, self.battery, self.ev, self.floors, self.cap, self.hour,
                           self.load, self.pv, self.prices)
        stress_load = [d + (STRESS_KW if offset < STRESS_HOURS else 0) for offset, d in enumerate(self.load)]
        stress = score_plan(plan, self.battery, self.ev, self.floors, self.cap, self.hour,
                            stress_load, self.pv, self.prices)
        return {**score, "stress_grid_excess_kwh": stress["grid_excess_kwh"]}

    def candidate(self, margin):
        if type(margin) not in (int, float) or not 0 <= margin <= min(2, self.cap - 0.01):
            raise ValueError("预留应为 0–2 kW 且严格小于购电上限")
        ev, hour = self.ev, self.hour
        remaining = round((ev["energy_kwh"] - fsum(self.previous["ev_kw"][:hour])) / ev["power_kw"])
        availability = [int(ev["arrival_hour"] <= h < ev["departure_hour"]) for h in range(hour, 24)]
        args = [self.load, self.pv, self.prices, self.battery, self.energy, ev["power_kw"], availability,
                max(0, remaining), self.cap, [margin * max(0, 1 - i / 4) for i in range(24 - hour)],
                self.floors[hour:]]
        future = self.solver(args)
        plan = {name: self.previous[name][:hour] + future[name] for name in self.previous}
        if any(len(values) != 24 or not all(isfinite(value) for value in values) for values in plan.values()):
            raise ValueError("求解器未返回完整有效的 24 小时功率")
        if any(abs(value) > self.battery["power_kw"] + TOLERANCE for value in future["battery_kw"]):
            raise ValueError("候选超出电池功率上限")
        for available, power in zip(availability, future["ev_kw"], strict=True):
            if power and (not available or abs(power - ev["power_kw"]) > TOLERANCE):
                raise ValueError("候选超出车辆时间窗或固定功率")
        score = self.metrics(plan)
        if score["minimum_soc"] < self.battery["minimum_soc"] - TOLERANCE or score["maximum_soc"] > 1 + TOLERANCE:
            raise ValueError("候选超出电池 SOC 物理范围")
        close(score["terminal_soc"], self.battery["final_soc"], "期末 SOC")
        return plan


def solve_in_runtime(args):
    runtime = DEFAULT_EMHASS.with_name("python").absolute()
    try:
        result = subprocess.run([str(runtime), "-m", "energy_dispatch.auto_dispatch"],
                                input=json.dumps(args), capture_output=True, text=True, timeout=90)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"自动调度求解环境暂不可用（{type(exc).__name__}）") from exc
    if result.returncode:
        raise ValueError(result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "自动排程求解失败")
    return json.loads(result.stdout)


def settle(record, plan, changes, *, policy_unresolved=False):
    ev, floors, prices, solar, extra = apply_changes(record, changes)
    battery, cap = record["scenario"]["battery"], record["scenario"]["import_limit_kw"]
    actual = record["replay"]
    load = [d + add for d, add in zip(actual["load_kwh"], extra, strict=True)]
    pv = [p * scale for p, scale in zip(actual["pv_kwh"], solar, strict=True)]
    plans = {"baseline": physical_ev(original_plan(record), ev), "adjusted": physical_ev(plan, ev)}
    result = {name: score_plan(value, battery, ev, floors, cap, 0, load, pv, prices)
              for name, value in plans.items()}
    baseline, adjusted = result["baseline"], result["adjusted"]
    comparable = not policy_unresolved and service_met(baseline) and service_met(adjusted)
    hours = []
    for hour, price in enumerate(prices):
        row = {"hour": hour, "load_kwh": load[hour], "pv_kwh": pv[hour], "price_usd_kwh": price}
        for name, value in plans.items():
            kw, ev_kw = value["battery_kw"][hour], value["ev_kw"][hour]
            imported = max(0, load[hour] + ev_kw - pv[hour] - kw)
            row.update({f"{name}_import_kwh": imported, f"{name}_cost_usd": imported * price,
                        f"{name}_battery_kw": kw, f"{name}_ev_kw": ev_kw})
        row["savings_usd"] = row["baseline_cost_usd"] - row["adjusted_cost_usd"] if comparable else None
        row["avoided_import_kwh"] = row["baseline_import_kwh"] - row["adjusted_import_kwh"] if comparable else None
        hours.append(row)
    return {**result, "comparable": comparable, "policy_unresolved": policy_unresolved,
            "savings_usd": baseline["cost"] - adjusted["cost"] if comparable else None,
            "avoided_import_kwh": baseline["import_kwh"] - adjusted["import_kwh"] if comparable else None,
            "hourly": hours}


if __name__ == "__main__":
    from .rolling_solver import plan_window

    json.dump(plan_window(*json.load(sys.stdin)), sys.stdout)
