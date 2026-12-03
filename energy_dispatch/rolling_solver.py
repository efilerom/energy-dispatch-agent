"""Hourly rolling dispatch model, evaluated inside the project's solver runtime."""

from math import inf

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp


def plan_window(load, pv, prices, battery, energy, ev_kw, available, remaining_steps,
                import_limit, standby_margin, reserve_floor, *, cooling=None):
    """Plan one hour ahead while accounting for every remaining hour of the day."""
    count = len(load)
    width = (11 if cooling is not None else 9) * count
    slots = np.arange(width).reshape(-1, count)
    charge, discharge, mode, on, stored, bought, exported, over, short_reserve = slots[:9]
    if cooling is not None:
        cooling_kw, temperature = slots[9:]
    maximum = battery["power_kw"]
    capacity = battery["capacity_kwh"]
    efficiency = battery["efficiency"]
    rows, lower, upper = [], [], []

    def constrain(terms, lo=-inf, hi=inf):
        row = np.zeros(width)
        for index, coefficient in terms.items():
            row[index] = coefficient
        rows.append(row)
        lower.append(lo)
        upper.append(hi)

    for i, demand in enumerate(load):
        balance = {stored[i]: 1, charge[i]: -efficiency, discharge[i]: 1 / efficiency}
        if i:
            balance[stored[i - 1]] = -1
        previous = 0 if i else energy
        constrain(balance, previous, previous)
        constrain({charge[i]: 1, mode[i]: -maximum}, hi=0)
        constrain({discharge[i]: 1, mode[i]: maximum}, hi=maximum)
        grid = {bought[i]: 1, exported[i]: -1, charge[i]: -1, discharge[i]: 1, on[i]: -ev_kw}
        if cooling is not None:
            grid[cooling_kw[i]] = -1
            thermal = {temperature[i]: 1, cooling_kw[i]: cooling.effect}
            forcing = cooling.forcing[i]
            if i:
                thermal[temperature[i - 1]] = -cooling.retention
            else:
                forcing += cooling.retention * cooling.initial_c
            constrain(thermal, forcing, forcing)
        constrain(grid, demand - pv[i], demand - pv[i])
        constrain({bought[i]: 1, over[i]: -1}, hi=import_limit - standby_margin[i])
        constrain({stored[i]: 1, short_reserve[i]: 1}, lo=reserve_floor[i] * capacity)
    final_energy = battery["final_soc"] * capacity
    constrain({stored[-1]: 1}, final_energy, final_energy)
    constrain({slot: 1 for slot in on}, hi=remaining_steps)

    lo = np.zeros(width)
    lo[stored] = battery["minimum_soc"] * capacity
    hi = np.full(width, inf)
    hi[charge] = hi[discharge] = maximum
    hi[mode] = 1
    hi[on] = available
    hi[stored] = capacity
    if cooling is not None:
        active = temperature[np.array(cooling.occupied)]
        lo[temperature] = -inf
        lo[active], hi[active] = cooling.minimum_c, cooling.maximum_c
        hi[cooling_kw] = cooling.maximum_kw
        constrain({temperature[-1]: 1}, cooling.terminal_c, cooling.terminal_c)
    integrality = np.zeros(width, dtype=int)
    integrality[mode] = integrality[on] = 1
    tariff = np.zeros(width)
    tariff[bought] = prices
    # Keep an unambiguous preference for no circulation at equal energy cost.
    tariff[exported] = 1e-7
    tariff[charge] = tariff[discharge] = 1e-7

    def solve(objective):
        result = milp(objective, integrality=integrality, bounds=Bounds(lo, hi),
                      constraints=LinearConstraint(rows, lower, upper),
                      options={"mip_rel_gap": 0.0, "time_limit": 15})
        if result.success:
            return result.x
        if result.status != 2:
            raise ValueError(f"滚动求解未完成：{result.message}")
        return None

    # Prefer a feasible service plan that stays within the planning threshold.
    hi[short_reserve] = hi[over] = 0
    if remaining_steps:
        constrain({slot: 1 for slot in on}, lo=remaining_steps)
    solution = solve(tariff)
    if solution is None:
        if remaining_steps:
            rows.pop()
            lower.pop()
            upper.pop()
        hi[short_reserve] = hi[over] = inf
        # Reserve commitments rank first, then EV service, then grid threshold, then cost.
        priorities = [(short_reserve, 1)] if any(f > battery["minimum_soc"] for f in reserve_floor) else []
        if remaining_steps:
            priorities.append((on, -1))
        priorities.append((over, 1))
        for indices, weight in priorities:
            objective = np.zeros(width)
            objective[indices] = weight
            optimum = solve(objective)
            if optimum is None:
                message = "滚动求解找不到满足电池物理边界和期末 SOC 的方案"
                if cooling is not None:
                    message = "滚动求解找不到同时满足室温和电池硬约束的方案"
                raise ValueError(message)
            constrain({i: weight for i in indices}, hi=float(objective @ optimum) + 1e-7)
        solution = solve(tariff)
        if solution is None:
            raise ValueError("滚动排程的分级优化结果不可行")

    plan = {
        "battery_kw": [float(p) for p in solution[discharge] - solution[charge]],
        "ev_kw": [int(round(v)) * ev_kw for v in solution[on]],
    }
    if cooling is not None:
        plan["hvac_kw"] = solution[cooling_kw].tolist()
    return plan
