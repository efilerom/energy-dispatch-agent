"""Read-only site source contracts and a deterministic replay provider."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


class SiteSources(Protocol):
    def get_calendar_events(self, date: str, hour: int) -> list[dict]: ...
    def get_weather_forecast(self, date: str, hour: int) -> list[dict]: ...
    def get_device_notices(self, date: str, hour: int) -> list[dict]: ...


SOURCE_FIELDS = {
    "calendar": {"start_hour", "end_hour", "attendees"},
    "weather": {"start_hour", "end_hour", "reference_shortwave_w_m2", "shortwave_radiation_w_m2"},
    "devices": {"departure_hour"},
}
CALENDAR_KW_PER_PERSON = 0.12


class JsonReplaySources:
    """Return only updates published at the simulated clock tick."""

    def __init__(self, path: Path):
        self.data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(self.data, dict) or not all(isinstance(self.data.get(key), list) for key in SOURCE_FIELDS):
            raise ValueError("站点源文件须提供 calendar、weather 和 devices 列表")

    def read(self, source, date, hour):
        rows = self.data[source]
        if any(not isinstance(row, dict) or row.keys() != SOURCE_FIELDS[source] | {"date", "published_hour"}
               or not isinstance(row["date"], str) or type(row["published_hour"]) is not int
               or not 0 <= row["published_hour"] < 24 for row in rows):
            raise ValueError(f"{source} 的来源记录字段或发布时间无效")
        return [{key: row[key] for key in sorted(SOURCE_FIELDS[source])} for row in rows
                if row["date"] == date and row["published_hour"] == hour]

    def get_calendar_events(self, date, hour):
        return self.read("calendar", date, hour)

    def get_weather_forecast(self, date, hour):
        return self.read("weather", date, hour)

    def get_device_notices(self, date, hour):
        return self.read("devices", date, hour)


@dataclass(frozen=True)
class SiteSnapshot:
    calendar: list[dict]
    weather: list[dict]
    devices: list[dict]
    changes: list[dict]


def read_site_snapshot(sources: SiteSources, date: str, hour: int) -> SiteSnapshot:
    calendar = sources.get_calendar_events(date, hour)
    weather = sources.get_weather_forecast(date, hour)
    devices = sources.get_device_notices(date, hour)
    changes = []
    for event in calendar:
        count = event["attendees"]
        if type(count) is not int or not 0 <= count <= 10000:
            raise ValueError("活动人数须为 0–10000 的整数")
        if count:
            changes.append({"type": "calendar_load", "start_hour": event["start_hour"],
                            "end_hour": event["end_hour"], "extra_kw": round(count * CALENDAR_KW_PER_PERSON, 6)})
    for forecast in weather:
        reference = forecast["reference_shortwave_w_m2"]
        radiation = forecast["shortwave_radiation_w_m2"]
        if (type(reference) not in (int, float) or not 0 < reference <= 1500
                or type(radiation) not in (int, float) or not 0 <= radiation <= 1500):
            raise ValueError("短波辐照输入须在 0–1500 W/m²，且基准大于零")
        changes.append({"type": "pv_factor", "start_hour": forecast["start_hour"],
                        "end_hour": forecast["end_hour"], "fraction": min(1.5, radiation / reference)})
    changes.extend({"type": "early_departure", "departure_hour": row["departure_hour"]} for row in devices)
    return SiteSnapshot(calendar, weather, devices, changes)


def simulated_device_state(planning, snapshot):
    hour = planning.hour
    ev = planning.ev
    delivered = sum(planning.previous["ev_kw"][:hour])
    return {"mode": "simulation", "observed_through_hour": hour - 1,
            "battery_soc_pct": 100 * planning.energy / planning.battery["capacity_kwh"],
            "vehicle_connected": ev["arrival_hour"] <= hour < ev["departure_hour"],
            "vehicle_departure_hour": ev["departure_hour"],
            "vehicle_remaining_kwh": max(0, ev["energy_kwh"] - delivered), "notices": snapshot.devices}
