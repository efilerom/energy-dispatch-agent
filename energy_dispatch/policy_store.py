"""Search approved demo rules available at a given replay time."""

import json
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

DEFAULT_POLICY_DB = Path("data/policy.sqlite3")
DEFAULT_CORPUS = Path(__file__).resolve().parents[1] / "knowledge" / "policies.json"
POLICY_APPLICATION_ID = 1162104912

TEXT_FIELDS = ("id", "document", "section", "version", "site", "event_type", "published_at",
               "valid_from", "valid_until", "text")
NUMBER_FIELDS = ("min_attendees", "start_hour", "end_hour", "minimum_soc_pct")
FIELDS = TEXT_FIELDS + NUMBER_FIELDS
SCHEMA = """
CREATE TABLE clauses (
    id TEXT PRIMARY KEY, document TEXT NOT NULL, section TEXT NOT NULL, version TEXT NOT NULL,
    site TEXT NOT NULL, event_type TEXT NOT NULL, published_at TEXT NOT NULL,
    valid_from TEXT NOT NULL, valid_until TEXT NOT NULL, text TEXT NOT NULL,
    min_attendees INTEGER NOT NULL, start_hour INTEGER NOT NULL,
    end_hour INTEGER NOT NULL, minimum_soc_pct INTEGER NOT NULL
);
CREATE INDEX clauses_scope ON clauses(site, event_type, valid_from, valid_until, published_at);
CREATE VIRTUAL TABLE clause_terms USING fts5(terms);
"""


def terms(text):
    tokens = []
    for value in re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", text.lower()):
        if value.isascii():
            tokens.append(value)
        else:
            tokens.extend(value)
            tokens.extend(value[i:i + 2] for i in range(len(value) - 1))
    return tokens


def validate_clause(row):
    if (not isinstance(row, dict) or set(row) != set(FIELDS)
            or any(not isinstance(row[key], str) or not row[key].strip() for key in TEXT_FIELDS)
            or any(type(row[key]) is not int for key in NUMBER_FIELDS)):
        raise ValueError("规程条款缺少必要字段或字段类型不正确")
    start = date.fromisoformat(row["valid_from"])
    end = date.fromisoformat(row["valid_until"])
    published = datetime.fromisoformat(row["published_at"])
    if (any(row[key] != value.isoformat() for key, value in (("valid_from", start), ("valid_until", end)))
            or published.tzinfo is not None or published.minute or published.second or published.microsecond
            or published.isoformat(timespec="minutes") != row["published_at"] or not start < end
            or published.date() >= end or row["event_type"] != "calendar_load"
            or not 1 <= row["min_attendees"] <= 10000
            or not 0 <= row["start_hour"] < row["end_hour"] <= 24
            or not 0 <= row["minimum_soc_pct"] <= 100):
        raise ValueError(f"规程条款 {row['id']} 的时间、范围或数值不合法")


def build_policy_db(source=DEFAULT_CORPUS, target=DEFAULT_POLICY_DB):
    source_bytes = source.read_bytes()
    rows = json.loads(source_bytes)
    if not isinstance(rows, list) or not rows:
        raise ValueError("规程语料须包含至少一个条款")
    for row in rows:
        validate_clause(row)
    target = target.resolve()
    if target == source.resolve():
        raise ValueError("规程语料与数据库须使用不同路径")
    if target.exists():
        # Avoid overwriting an energy or event database passed by mistake.
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA application_id").fetchone()[0] != POLICY_APPLICATION_ID:
                raise ValueError("目标文件不是规程数据库")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as tmp:
        pending = Path(tmp) / "policy.sqlite3"
        with closing(sqlite3.connect(pending)) as db, db:
            db.executescript(SCHEMA)
            db.execute(f"PRAGMA application_id = {POLICY_APPLICATION_ID}")
            db.execute("PRAGMA user_version = 1")
            for row in rows:
                placeholders = ", ".join("?" for _ in FIELDS)
                result = db.execute(f"INSERT INTO clauses ({', '.join(FIELDS)}) VALUES ({placeholders})",
                                    tuple(row[key] for key in FIELDS))
                content = " ".join(row[key] for key in ("document", "section", "text"))
                db.execute("INSERT INTO clause_terms (rowid, terms) VALUES (?, ?)",
                           (result.lastrowid, " ".join(terms(content))))
        pending.replace(target)
    return {"database": str(target), "clauses": len(rows), "sites": sorted({row["site"] for row in rows}),
            "source_sha256": sha256(source_bytes).hexdigest(),
            "source": str(source), "index": "sqlite_fts5"}


class PolicyStore:
    def __init__(self, path):
        self.path = Path(path).resolve()

    def available(self, site, day, hour, query=None, limit=8):
        if (not isinstance(site, str) or not site.strip() or date.fromisoformat(day).isoformat() != day
                or type(hour) is not int or not 0 <= hour < 24):
            raise ValueError("检索需要站点、YYYY-MM-DD 回放日期和 0–23 时刻")
        options = {"site": site, "day": day, "time": f"{day}T{hour:02d}:00", "limit": limit}
        where = ("c.site = :site AND c.event_type = 'calendar_load' AND c.valid_from <= :day "
                 "AND :day < c.valid_until AND c.published_at <= :time")
        if query is None:
            statement = f"SELECT c.* FROM clauses c WHERE {where} ORDER BY c.id"
        else:
            if not isinstance(query, str) or not 1 <= len(query.strip()) <= 160:
                raise ValueError("查询文本须为 1–160 字")
            tokens = dict.fromkeys(terms(query))
            if not tokens:
                return []
            options["match"] = " OR ".join(f'"{token}"' for token in tokens)
            statement = ("SELECT c.* FROM clause_terms JOIN clauses c ON c.rowid = clause_terms.rowid "
                         f"WHERE clause_terms MATCH :match AND {where} "
                         "ORDER BY bm25(clause_terms), c.id LIMIT :limit")
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            if (db.execute("PRAGMA application_id").fetchone()[0] != POLICY_APPLICATION_ID
                    or db.execute("PRAGMA user_version").fetchone()[0] != 1):
                raise ValueError("请用 policy-db 构建规程数据库")
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(statement, options)]


def clause_windows(clause, activities, hour):
    windows = set()
    for event in activities:
        start = max(hour, event["start_hour"], clause["start_hour"])
        end = min(event["end_hour"], clause["end_hour"])
        if event["attendees"] >= clause["min_attendees"] and start < end:
            windows.add((start, end))
    return [list(window) for window in sorted(windows)]
