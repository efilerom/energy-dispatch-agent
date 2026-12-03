"""EMHASS execution and the shared CityLearn dispatch policies."""

import csv
import json
import math
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass

from .data import BUILDING, REVISION

GRID_LIMIT_KW = 12.0
COMPARISON_TOLERANCE = 1e-6
POLICIES = ("no_battery", "fixed_peak_valley", "emhass")


class InfeasiblePlan(ValueError):
    """The solver found no feasible schedule for the supplied constraints."""


@dataclass(frozen=True)
class EVSession:
    arrival_hour: int
    departure_hour: int
    energy_kwh: float
    power_kw: float

    def __post_init__(self):
        if (type(self.arrival_hour) is not int or type(self.departure_hour) is not int
                or not 0 <= self.arrival_hour < self.departure_hour <= 24):
            raise ValueError("车辆到站、离场须为同一回放日内有序的整点，24 表示当日结束")
        if (type(self.energy_kwh) not in (int, float) or type(self.power_kw) not in (int, float)
                or not 0 < self.power_kw <= GRID_LIMIT_KW or not 0 < self.energy_kwh <= 24 * GRID_LIMIT_KW):
            raise ValueError("请提供正数的充电需求与充电功率，充电功率上限为 12 kW")
        hours = self.energy_kwh / self.power_kw
        if hours > 24 + COMPARISON_TOLERANCE or not math.isclose(
            hours, self.steps, rel_tol=0, abs_tol=COMPARISON_TOLERANCE,
        ) or self.steps < 1:
            raise ValueError("当前固定功率模型要求充电电量等于充电功率乘以整数小时")
        if self.steps > self.departure_hour - self.arrival_hour:
            raise ValueError("车辆接入窗口不足以充到所需电量")

    @property
    def steps(self):
        return round(self.energy_kwh / self.power_kw)

    def immediate_power(self):
        return [self.power_kw if self.arrival_hour <= hour < self.arrival_hour + self.steps else 0.0
                for hour in range(24)]


@dataclass(frozen=True)
class Battery:
    capacity_kwh: float
    power_kw: float
    efficiency: float
    initial_soc: float
    final_soc: float
    minimum_soc: float


def citylearn_battery(reserve):
    return Battery(6.4, 3, 0.95, 0.8, 0.8, reserve)


def write_json(path, content):
    path.write_text(json.dumps(content, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def grid_imports(load, pv, battery_kw):
    return [
        max(0.0, demand - solar - discharge)
        for demand, solar, discharge in zip(load, pv, battery_kw, strict=True)
    ]


def bill(load, pv, prices, battery_kw):
    imports = grid_imports(load, pv, battery_kw)
    return {
        "cost": math.fsum(energy * price for energy, price in zip(imports, prices, strict=True)),
        "import_kwh": math.fsum(imports),
        "peak_kw": max(imports),
    }


def close(actual, expected, label, tolerance=1e-5):
    if not math.isclose(actual, expected, abs_tol=tolerance, rel_tol=0):
        raise ValueError(f"{label}: got {actual}, expected {expected}")


def check_plan(rows, load, pv, prices, battery, ev_power=None):
    if not battery.minimum_soc <= battery.initial_soc <= 1:
        raise ValueError("Initial SOC is outside the allowed range")
    if len(rows) != len(load):
        raise ValueError(f"Expected {len(load)} dispatch rows, got {len(rows)}")
    energy = battery.capacity_kwh * battery.initial_soc
    battery_power = []
    socs = [battery.initial_soc]
    for hour, (row, demand, solar, price) in enumerate(zip(rows, load, pv, prices, strict=True)):
        if row["optim_status"] == "Infeasible":
            raise InfeasiblePlan("在本次购电上限、SOC 和用电要求下没有可行方案")
        if row["optim_status"] != "Optimal":
            raise ValueError(f"EMHASS status at hour {hour}: {row['optim_status']}")
        power = float(row["P_batt"]) / 1000
        soc = float(row["SOC_opt"])
        close(float(row["P_Load"]) / 1000, demand, f"load at hour {hour}")
        close(float(row["P_PV"]) / 1000, solar, f"PV at hour {hour}")
        close(float(row["unit_load_cost"]), price, f"tariff at hour {hour}")
        if not math.isfinite(power) or abs(power) > battery.power_kw + 1e-5:
            raise ValueError(f"Battery power exceeds limits at hour {hour}: {power} kW")
        energy += max(-power, 0) * battery.efficiency - max(power, 0) / battery.efficiency
        close(soc, energy / battery.capacity_kwh, f"SOC balance at hour {hour}")
        if not battery.minimum_soc - 1e-5 <= soc <= 1 + 1e-5:
            raise ValueError(f"SOC outside limits at hour {hour}: {soc}")
        grid = demand - solar - power
        if ev_power is not None:
            grid += ev_power[hour]
        close(float(row["P_grid"]) / 1000, grid, f"grid balance at hour {hour}")
        close(float(row["P_grid_pos"]) / 1000, max(0, grid), f"import at hour {hour}")
        battery_power.append(power)
        socs.append(soc)
    close(socs[-1], battery.final_soc, "terminal SOC")
    return battery_power, socs


def _run_solver(executable, directory, load, pv, prices, battery, *,
                grid_limit_kw, solver_threads, import_limit_kw=None, ev=None):
    directory.mkdir()
    steps = len(load)
    action = "dayahead-optim" if steps == 24 and ev is None else "naive-mpc-optim"
    config = {
        "costfun": "cost",
        "optimization_time_step": 60,
        "method_ts_round": "first",
        "number_of_deferrable_loads": 0,
        "maximum_power_from_grid": 1000 * (grid_limit_kw if import_limit_kw is None else import_limit_kw),
        "maximum_power_to_grid": 1000 * grid_limit_kw,
        "set_use_pv": any(pv),
        "set_use_battery": True,
        "set_nocharge_from_grid": False,
        "set_nodischarge_to_grid": False,
        "battery_nominal_energy_capacity": 1000 * battery.capacity_kwh,
        "battery_charge_efficiency": battery.efficiency,
        "battery_discharge_efficiency": battery.efficiency,
        # EMHASS v0.18.11 applies these limits before conversion to AC power.
        "battery_charge_power_max": 1000 * battery.power_kw * battery.efficiency,
        "battery_discharge_power_max": 1000 * battery.power_kw / battery.efficiency,
        "battery_minimum_state_of_charge": battery.minimum_soc,
        "battery_maximum_state_of_charge": 1.0,
        "battery_target_state_of_charge": battery.final_soc,
        "lp_solver_mip_rel_gap": 0.0,
        "num_threads": solver_threads,
    }
    runtime = {
        "prediction_horizon": steps,
        "soc_init": battery.initial_soc,
        "soc_final": battery.final_soc,
        # EMHASS validates the whole one-day input before slicing the MPC window.
        "load_power_forecast": [1000 * value for value in load] + [0] * (24 - steps),
        "pv_power_forecast": [1000 * value for value in pv] + [0] * (24 - steps),
        "load_cost_forecast": prices + [0] * (24 - steps),
        "prod_price_forecast": [0] * 24,
    }
    if ev is not None:
        config.update(number_of_deferrable_loads=1, nominal_power_of_deferrable_loads=[1000 * ev.power_kw],
                      treat_deferrable_load_as_semi_cont=[True])
        runtime.update(operating_timesteps_of_each_deferrable_load=[ev.steps],
                       start_timesteps_of_each_deferrable_load=[ev.arrival_hour],
                       end_timesteps_of_each_deferrable_load=[ev.departure_hour])
    write_json(directory / "config.json", config)
    write_json(directory / "request.json", runtime)
    (directory / "secrets_emhass.yaml").write_text(
        'time_zone: UTC\nhass_url: "http://127.0.0.1:8123/"\nlong_lived_token: ""\n',
        encoding="utf-8",
    )
    command = [
        str(executable), "--action", action, "--costfun", "cost",
        "--config", "config.json", "--data", ".", "--runtimeparams", json.dumps(runtime),
    ]
    write_json(directory / "command.json", command)
    with (directory / "emhass.log").open("w", encoding="utf-8") as log:
        subprocess.run(command, cwd=directory, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=120)
    with (directory / "opt_res_latest.csv").open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def solve(executable, directory, load, pv, prices, battery, *,
          grid_limit_kw=9, solver_threads=0, import_limit_kw=None):
    rows = _run_solver(executable, directory, load, pv, prices, battery, grid_limit_kw=grid_limit_kw,
                       solver_threads=solver_threads, import_limit_kw=import_limit_kw)
    return check_plan(rows, load, pv, prices, battery)


def solve_joint(executable, directory, load, pv, prices, battery, ev, import_limit_kw):
    rows = _run_solver(executable, directory, load, pv, prices, battery, ev=ev,
                       grid_limit_kw=GRID_LIMIT_KW, solver_threads=1, import_limit_kw=import_limit_kw)
    if len(rows) != 24:
        raise ValueError(f"联合排程须返回 24 个时段，实际为 {len(rows)}")
    if any(row["optim_status"] == "Infeasible" for row in rows):
        raise InfeasiblePlan("在本次购电上限、SOC 和用电要求下没有可行方案")
    ev_power = [float(row["P_deferrable0"]) / 1000 for row in rows]
    for hour, power in enumerate(ev_power):
        active = ev.arrival_hour <= hour < ev.departure_hour
        if not any(math.isclose(power, expected, abs_tol=1e-5, rel_tol=0)
                   for expected in ((0, ev.power_kw) if active else (0,))):
            raise ValueError(f"车辆计划在 {hour:02d}:00 超出时间窗或固定功率约束")
    close(math.fsum(ev_power), ev.energy_kwh, "EV energy")
    power, soc = check_plan(rows, load, pv, prices, battery, ev_power)
    grid = [float(row["P_grid"]) / 1000 for row in rows]
    if max(grid) > import_limit_kw + 1e-5 or min(grid) < -GRID_LIMIT_KW - 1e-5:
        raise ValueError("联合排程超过电网进出功率约束")
    return power, soc, ev_power


def read_tariff(database, target_day):
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        source = connection.execute("SELECT revision FROM import_source WHERE building_id = ?", (BUILDING,)).fetchone()
        tariff = connection.execute(
            "SELECT replay_hour, price_per_kwh FROM hourly WHERE building_id = ? AND replay_date = ? ORDER BY replay_hour",
            (BUILDING, target_day),
        ).fetchall()
    if source != (REVISION,) or [hour for hour, _ in tariff] != list(range(24)):
        raise ValueError("CityLearn revision or target tariff coverage does not match")
    return [price for _, price in tariff]


def fixed_peak_valley(load, pv, prices, battery, grid_limit_kw):
    """Plan grid charging before the peak and restore terminal SOC afterward."""
    highest_price = max(prices)
    peak_end = max(hour for hour, price in enumerate(prices) if price == highest_price)
    capacity = battery.capacity_kwh
    minimum = capacity * battery.minimum_soc
    energy = capacity * battery.initial_soc
    terminal = capacity * battery.final_soc
    efficiency = battery.efficiency
    if not minimum <= energy <= capacity or not minimum <= terminal <= capacity:
        raise ValueError("Initial or terminal SOC is outside the allowed range")
    if highest_price == min(prices):
        close(energy, terminal, "terminal energy with flat tariff")
        return [0.0] * len(prices), [battery.initial_soc] * len(prices)

    powers, socs = [], []
    for hour, (demand, solar, price) in enumerate(zip(load, pv, prices, strict=True)):
        net = demand - solar
        charge_limit = max(0.0, min(battery.power_kw, grid_limit_kw - net))
        discharge_limit = min(battery.power_kw, max(0.0, net))
        if hour > peak_end:
            # The end-of-day target takes precedence over filling again.
            charge = min(charge_limit, max(0.0, terminal - energy) / efficiency)
            discharge = min(discharge_limit, max(0.0, energy - terminal) * efficiency)
        elif price == highest_price:
            charge = min(charge_limit, max(0.0, -net), max(0.0, capacity - energy) / efficiency)
            discharge = min(discharge_limit, max(0.0, energy - minimum) * efficiency)
        else:
            charge = min(charge_limit, max(0.0, capacity - energy) / efficiency)
            discharge = 0.0
        energy += charge * efficiency - discharge / efficiency
        if not minimum - COMPARISON_TOLERANCE <= energy <= capacity + COMPARISON_TOLERANCE:
            raise ValueError(f"Fixed strategy SOC outside bounds at hour {hour}")
        powers.append(discharge - charge)
        socs.append(energy / capacity)
    close(energy, terminal, "fixed strategy terminal energy")
    return powers, socs


def measure(load, pv, prices, power):
    for hour, (demand, solar, battery_kw) in enumerate(zip(load, pv, power, strict=True)):
        if abs(demand - solar - battery_kw) > GRID_LIMIT_KW + COMPARISON_TOLERANCE:
            raise ValueError(f"Grid limit exceeded at hour {hour}")
    return bill(load, pv, prices, power)
