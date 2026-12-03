"""Single-zone cooling and the common office simulation assumptions."""

import csv
from dataclasses import dataclass, replace
from math import exp
from pathlib import Path

from .data import verify_blob

DEFAULT_WEATHER = Path("data/citylearn/weather.csv")
CONFIG = {
    "initial_temperature_c": 25,
    "occupied_start": 9,
    "occupied_end": 18,
    "comfort_min_c": 23,
    "comfort_max_c": 26,
    "thermal_resistance_c_per_kw": 1.2,
    "thermal_capacity_kwh_per_c": 3,
    "occupied_heat_gain_kw": 2.0,
    "unoccupied_heat_gain_kw": 0.35,
    "cooling_cop": 3,
    "maximum_cooling_input_kw": 4,
}


def outdoor_by_step(path=DEFAULT_WEATHER):
    content = path.read_bytes()
    verify_blob("weather.csv", content)
    rows = csv.DictReader(content.decode("utf-8-sig").splitlines())
    return [float(row["outdoor_dry_bulb_temperature"]) for row in rows]


@dataclass(frozen=True)
class CoolingWindow:
    initial_c: float
    retention: float
    effect: float
    forcing: tuple[float, ...]
    occupied: tuple[bool, ...]
    minimum_c: float
    maximum_c: float
    maximum_kw: float
    terminal_c: float | None = None

    def after(self, current_c, power_kw, hour):
        return self.retention * current_c + self.forcing[hour] - self.effect * power_kw

    def remaining(self, hour, current_c):
        return replace(self, initial_c=current_c, forcing=self.forcing[hour:], occupied=self.occupied[hour:])

    def temperatures(self, powers):
        result = []
        temp = self.initial_c
        for hour, power in enumerate(powers):
            temp = self.after(temp, power, hour)
            result.append(temp)
        return result

    def thermostat(self):
        powers = []
        temp = self.initial_c
        for hour, active in enumerate(self.occupied):
            without_cooling = self.after(temp, 0, hour)
            required = max(0, (without_cooling - self.maximum_c) / self.effect) if active else 0
            power = min(self.maximum_kw, required)
            powers.append(power)
            temp = self.after(temp, power, hour)
        return powers

    def violations(self, temperatures):
        return [max(0, self.minimum_c - temp, temp - self.maximum_c) if active else 0
                for temp, active in zip(temperatures, self.occupied, strict=True)]


def office_cooling(outdoor):
    params = CONFIG
    occupied = tuple(params["occupied_start"] <= h < params["occupied_end"] for h in range(24))
    resistance = params["thermal_resistance_c_per_kw"]
    retention = exp(-1 / (resistance * params["thermal_capacity_kwh_per_c"]))
    forcing = tuple(
        (1 - retention) * (temp + resistance * params["occupied_heat_gain_kw" if active
                                                     else "unoccupied_heat_gain_kw"])
        for temp, active in zip(outdoor, occupied, strict=True)
    )
    return CoolingWindow(params["initial_temperature_c"], retention,
                         (1 - retention) * resistance * params["cooling_cop"], forcing, occupied,
                         params["comfort_min_c"], params["comfort_max_c"], params["maximum_cooling_input_kw"])


def price_only_cooling(model, prices):
    import numpy as np
    from scipy.optimize import linprog

    count = len(model.forcing)
    cooling = np.zeros((count, count))
    for hour in range(count):
        cooling[hour, :hour + 1] = [model.effect * model.retention**(hour - i) for i in range(hour + 1)]
    ambient = np.array(model.temperatures([0] * count))
    active = np.array(model.occupied)
    solution = linprog(
        prices, A_ub=np.vstack((-cooling[active], cooling[active])),
        b_ub=np.concatenate((model.maximum_c - ambient[active], ambient[active] - model.minimum_c)),
        A_eq=[cooling[-1]], b_eq=[ambient[-1] - model.terminal_c],
        bounds=[(0, model.maximum_kw)] * count, method="highs",
    )
    if not solution.success:
        raise ValueError(f"空调预冷方案求解失败（{solution.message}）")
    return solution.x.tolist()
