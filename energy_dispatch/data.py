"""Import the pinned CityLearn series and query complete replay dates."""

import csv
import hashlib
import json
import math
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.request import urlopen

REVISION = "6f653334bd3a4826f01eca3ff0eabd767d95a05d"
SOURCE_URL = (
    f"https://raw.githubusercontent.com/citylearn-project/CityLearn/{REVISION}/"
    "data/datasets/citylearn_challenge_2022_phase_1"
)
SOURCE_BLOBS = {
    "Building_1.csv": "f3acdef42cbcd55307e1da7d813a018533091980",
    "pricing.csv": "3a67b069baa61120fd061281ee9c67dc21e7ace9",
    "weather.csv": "ecd0ccb2c701bccf7e4564eb74aeeb45a00cc5f6",
    "schema.json": "f3ab22f13a8c37122def5203a70ecb0aeb4a35c5",
}
BUILDING = "Building_1"
STEP_COUNT = 8760
REPLAY_START = datetime(2022, 7, 31, 23)
FIRST_FULL_DAY = date(2022, 8, 1)
LAST_FULL_DAY = date(2023, 7, 30)
DEFAULT_DB = Path("data/energy.sqlite3")


def verify_blob(name: str, content: bytes) -> None:
    header = f"blob {len(content)}\0".encode("ascii")
    if hashlib.sha1(header + content).hexdigest() != SOURCE_BLOBS[name]:
        raise ValueError(f"{name} 与固定提交 {REVISION} 的内容不一致")


def download_source(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name in SOURCE_BLOBS:
        target = directory / name
        if target.is_file():
            verify_blob(name, target.read_bytes())
            continue
        with urlopen(f"{SOURCE_URL}/{name}", timeout=30) as response:
            content = response.read()
        verify_blob(name, content)
        target.write_bytes(content)


def read_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    if len(rows) != STEP_COUNT:
        raise ValueError(f"{path.name} 应有 {STEP_COUNT} 行，实际有 {len(rows)} 行")
    return rows


def number(row: dict, field: str, step: int) -> float:
    try:
        value = float(row[field])
    except (KeyError, ValueError, TypeError):
        raise ValueError(f"step_index={step} 的 {field} 缺失或格式错误") from None
    if not math.isfinite(value):
        raise ValueError(f"step_index={step} 的 {field} 必须是有限数值")
    return value


def import_data(directory: Path, database: Path) -> dict:
    for name in SOURCE_BLOBS:
        verify_blob(name, (directory / name).read_bytes())

    schema = json.loads((directory / "schema.json").read_text(encoding="utf-8"))
    building = schema["buildings"][BUILDING]
    duration = schema["seconds_per_time_step"]
    if (schema["simulation_start_time_step"], schema["simulation_end_time_step"], duration) != (
        0, STEP_COUNT - 1, 3600
    ):
        raise ValueError("仅支持固定版本的 8,760 个连续一小时时段")
    pv_kw = building["pv"]["attributes"]["nominal_power"]
    energy = read_csv(directory / building["energy_simulation"])
    pricing = read_csv(directory / building["pricing"])
    weather = read_csv(directory / building["weather"])

    records = []
    for step, (meter, tariff, climate) in enumerate(zip(energy, pricing, weather)):
        time = REPLAY_START + timedelta(hours=step)
        if (int(meter["month"]), int(meter["hour"])) != (time.month, time.hour + 1):
            raise ValueError(f"step_index={step} 的源月份或小时与回放日历不一致")
        records.append((
            BUILDING, step, time.date().isoformat(), time.hour,
            number(meter, "non_shiftable_load", step),
            number(meter, "solar_generation", step) * pv_kw / 1000,
            number(tariff, "electricity_pricing", step),
            number(climate, "outdoor_dry_bulb_temperature", step),
            number(climate, "outdoor_relative_humidity", step),
            number(climate, "diffuse_solar_irradiance", step),
            number(climate, "direct_solar_irradiance", step),
        ))

    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS hourly (
                building_id TEXT NOT NULL,
                step_index INTEGER NOT NULL CHECK (step_index >= 0),
                replay_date TEXT NOT NULL,
                replay_hour INTEGER NOT NULL CHECK (replay_hour BETWEEN 0 AND 23),
                load_kwh REAL NOT NULL,
                pv_kwh REAL NOT NULL,
                price_per_kwh REAL NOT NULL,
                temperature_c REAL NOT NULL,
                relative_humidity_pct REAL NOT NULL,
                diffuse_irradiance_w_m2 REAL NOT NULL,
                direct_irradiance_w_m2 REAL NOT NULL,
                PRIMARY KEY (building_id, step_index),
                UNIQUE (building_id, replay_date, replay_hour)
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS import_source (
                building_id TEXT PRIMARY KEY, revision TEXT NOT NULL, pv_kw REAL NOT NULL
            )
        """)
        connection.execute("DELETE FROM hourly WHERE building_id = ?", (BUILDING,))
        connection.executemany("INSERT INTO hourly VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", records)
        connection.execute("""
            INSERT INTO import_source VALUES (?, ?, ?)
            ON CONFLICT(building_id) DO UPDATE SET
                revision = excluded.revision, pv_kw = excluded.pv_kw
        """, (BUILDING, REVISION, pv_kw))
        count = connection.execute(
            "SELECT COUNT(*) FROM hourly WHERE building_id = ?", (BUILDING,)
        ).fetchone()[0]
        if count != STEP_COUNT:
            raise ValueError(f"导入后记录数为 {count}，预期为 {STEP_COUNT}")
    return {"building_id": BUILDING, "rows": count, "revision": REVISION, "pv_kw": pv_kw}


def read_day(database: Path, replay_date: str, *, include_temperature: bool = False) -> list[dict]:
    try:
        day = date.fromisoformat(replay_date)
    except (ValueError, TypeError):
        raise ValueError("请使用 YYYY-MM-DD 格式的回放日期") from None
    if not FIRST_FULL_DAY <= day <= LAST_FULL_DAY:
        raise ValueError(f"完整回放日期范围为 {FIRST_FULL_DAY} 至 {LAST_FULL_DAY}")
    if not database.is_file():
        raise ValueError("SQLite 数据库尚未创建，请先执行 import")
    uri = database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        temperature = ", temperature_c" if include_temperature else ""
        rows = connection.execute(f"""
            SELECT step_index, replay_hour, load_kwh, pv_kwh, price_per_kwh{temperature}
            FROM hourly
            WHERE building_id = ? AND replay_date = ?
            ORDER BY replay_hour
        """, (BUILDING, day.isoformat())).fetchall()
    if [row["replay_hour"] for row in rows] != list(range(24)):
        raise ValueError(f"回放日 {day} 缺少完整的 24 小时")
    return [dict(row) for row in rows]


def summarize_day(database: Path, replay_date: str) -> dict:
    rows = read_day(database, replay_date)
    grid = [max(row["load_kwh"] - row["pv_kwh"], 0.0) for row in rows]
    highest = max(row["load_kwh"] for row in rows)
    return {
        "building_id": BUILDING,
        "replay_date": replay_date,
        "step_index_range": [rows[0]["step_index"], rows[-1]["step_index"]],
        "load_kwh": round(math.fsum(row["load_kwh"] for row in rows), 4),
        "pv_kwh": round(math.fsum(row["pv_kwh"] for row in rows), 4),
        "load_peak_kw": round(highest, 4),
        "load_peak_hours": [row["replay_hour"] for row in rows if row["load_kwh"] == highest],
        "grid_import_kwh": round(math.fsum(grid), 4),
        "grid_import_peak_kw": round(max(grid), 4),
        "grid_cost": round(math.fsum(
            bought * row["price_per_kwh"] for bought, row in zip(grid, rows)
        ), 6),
    }
