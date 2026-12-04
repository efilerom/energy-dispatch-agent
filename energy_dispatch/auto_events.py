"""Run the event-triggered Agent and retain its decisions and settlement ledger."""

import csv
import json
import sqlite3
import tempfile
import time
from contextlib import closing
from datetime import datetime, timezone
from math import fsum
from pathlib import Path

from .agent import complete
from .auto_dispatch import EventPlanning, STRESS_HOURS, STRESS_KW, TOLERANCE, apply_changes, original_plan, read_event, service_met, settle
from .dispatch import DEFAULT_RUNS
from .policy_agent import resolve_policy
from .policy_store import PolicyStore
from .rolling import read_replay_batch
from .savings import report_html
from .site_sources import JsonReplaySources, read_site_snapshot, simulated_device_state

DEFAULT_LEDGER = Path("data/auto_dispatch.sqlite3")
MAX_MODEL_TURNS = 10
TOOLS = [
    {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": fields, "required": list(fields), "additionalProperties": False,
    }}}
    for name, description, fields in (
        ("inspect_plan", "读取原方案剩余时段的预测、车辆、人工备用及扰动检验。", {}),
        ("try_dispatch", "在保持业务约束和已执行时段下试算新候选，返回结果和候选编号。", {
            "margin_kw": {"type": "number", "description": "短时购电预留，0–2 kW，须低于站点上限。"},
        }),
        ("select_dispatch", "采用经程序复核的候选，CURRENT 表示保留既有方案。", {
            "candidate_id": {"type": "string", "description": "try_dispatch 返回的编号，或 CURRENT。"},
            "reason": {"type": "string", "description": "结合实际工具结果，用中文简述为何采用这一方案。"},
        }),
        ("request_review", "目标无法兼顾或信息不足时，将事件交给能管人员并保留当前调度。", {
            "reason": {"type": "string", "description": "用中文解释具体冲突或缺失信息，并指出受影响的指标。"},
        }),
    )
]
SITE_TOOL_DESCRIPTIONS = {
    "get_calendar_events": "读取本次已发布的企业日历活动以及用于排程的额外用电负荷。",
    "get_weather_forecast": "读取本次已发布的短波辐照预报以及用于排程的光伏出力系数。",
    "get_device_state": "读取已完成时段后的模拟电池 SOC、车辆连接状态、剩余充电电量和离场通知。",
}
SITE_TOOLS = [{"type": "function", "function": {"name": name, "description": description, "parameters": {
    "type": "object", "properties": {}, "required": [], "additionalProperties": False,
}}} for name, description in SITE_TOOL_DESCRIPTIONS.items()]
SYSTEM = """你负责处理本地模拟站点的自动调度事件。每次只调用一个工具，读到结果后再决定。
先 inspect_plan 了解原计划与新约束。业务约束优先，保持已执行时段和车辆、人工备用要求。
若有需要，按原计划的预测与缺口试算。可先用 0.35 kW 通用预留，也可以根据已知风险选别的值。
若试算车辆和备用达标、预测购电达标，但扰动仍超限，读其数值，再尝试适当增加购电预留。
每个工具展示的是仿真预测。实际下一小时及之后的数据在日终才可用。不要声称试算是现场执行。
选择候选前核对车辆缺电、备用违约、预测购电和扰动超限都为零，再考虑费用。
若原计划合格且试算不更省，可保留 CURRENT。确实无法达标时调用 request_review。
同一预留试算一次。不要虚构通过结果。最后必须调用 select_dispatch 或 request_review。
"""


def accepted_metrics(score):
    return service_met(score) and max(score["grid_excess_kwh"], score["stress_grid_excess_kwh"]) <= TOLERANCE


def respond_to_event(event, planning, model, snapshot=None, *, policy=None, prefix=None):
    choices = {"CURRENT": {"plan": planning.previous, "forecast": planning.metrics(planning.previous)}}
    attempts = {}
    tools = TOOLS if snapshot is None else TOOLS + SITE_TOOLS
    tool_arguments = {t["function"]["name"]: set(t["function"]["parameters"]["required"]) for t in tools}
    system = SYSTEM
    if snapshot is not None:
        system += "站点通知仅包含时刻。按需调用 get_calendar_events、get_weather_forecast 和 get_device_state 核对来源，源数据已作为约束传入求解器。"
    payload = {
        "event": event, "power_limit_kw": planning.cap, "stress_added_load_kw": STRESS_KW,
        "stress_first_hours": STRESS_HOURS,
    }
    if policy is not None:
        payload["confirmed_policy"] = {"clause_ids": [row["id"] for row in policy["evidence"]],
                                       "changes": policy["changes"]}
    messages = list(prefix) if prefix else [{"role": "system", "content": system}]
    if prefix and snapshot is not None:
        messages[0] = {**messages[0], "content": messages[0]["content"] +
                       "\n规程阶段已结束。调度阶段可按需调用日历、天气和设备状态工具核对来源。"}
    messages.append({"role": "user", "content": json.dumps(payload, ensure_ascii=False)})
    trace = []
    for turn in range(1, MAX_MODEL_TURNS + 1):
        reply = model(messages, tools=tools)
        calls = reply.get("tool_calls") or []
        if not calls:
            trace.append({"turn": turn, "model_message": reply.get("content")})
            break
        messages.append({"role": "assistant", "content": reply.get("content"), "tool_calls": calls})
        for call in calls:
            name = call["function"]["name"]
            arguments = call["function"]["arguments"]
            status = None
            try:
                arguments = json.loads(arguments)
                if len(calls) != 1 or not isinstance(arguments, dict) or tool_arguments.get(name) != arguments.keys():
                    raise ValueError("每轮应提出一个工具调用并填写规定字段")
                if name == "get_calendar_events":
                    result = {"events": snapshot.calendar, "load_changes": [c for c in snapshot.changes
                              if c["type"] == "calendar_load"]}
                elif name == "get_weather_forecast":
                    result = {"forecasts": snapshot.weather, "pv_changes": [c for c in snapshot.changes
                              if c["type"] == "pv_factor"]}
                elif name == "get_device_state":
                    result = simulated_device_state(planning, snapshot)
                elif name == "inspect_plan":
                    stop = min(24, planning.hour + 4)
                    result = {"known_through_hour": planning.hour - 1,
                              "soc_at_notification_pct": 100 * planning.energy / planning.battery["capacity_kwh"],
                              "current": choices["CURRENT"]["forecast"], "ev": planning.ev,
                              "near_term_net_load_kw": [round(d - p, 4) for d, p in zip(planning.load[:4], planning.pv[:4])],
                              "near_term_reserve_pct": [100 * f for f in planning.floors[planning.hour:stop]]}
                elif name == "try_dispatch":
                    margin = arguments["margin_kw"]
                    if type(margin) not in (int, float) or not 0 <= margin <= 2:
                        raise ValueError("预留须为 0–2 kW")
                    if margin in attempts:
                        result = attempts[margin]
                    else:
                        plan = planning.candidate(margin)
                        key = f"C{len(attempts) + 1}"
                        score = planning.metrics(plan)
                        choices[key] = {"plan": plan, "forecast": score, "margin_kw": margin}
                        result = {"candidate_id": key, "margin_kw": margin, "forecast": score,
                                  "eligible": accepted_metrics(score)}
                        attempts[margin] = result
                else:
                    reason = arguments["reason"]
                    if not isinstance(reason, str) or not reason.strip() or len(reason) > 600:
                        raise ValueError("须提供 1–600 字的业务理由")
                    if name == "request_review":
                        result = {"reason": reason, "plan": planning.previous}
                        status = "needs_review"
                    else:
                        key = arguments["candidate_id"]
                        if not isinstance(key, str) or key not in choices:
                            raise ValueError("候选编号不存在")
                        choice = choices[key]
                        if not accepted_metrics(choice["forecast"]):
                            raise ValueError("候选仍有约束或扰动超限，无法采用")
                        least_cost = min(item["forecast"]["cost"] for item in choices.values()
                                         if accepted_metrics(item["forecast"]))
                        if choice["forecast"]["cost"] > least_cost + TOLERANCE:
                            raise ValueError("另一已验证候选更省电费且满足同等约束，请比较后重选")
                        result = {"candidate_id": key, "reason": reason, **choice}
                        status = "retained" if key == "CURRENT" else "adopted"
            except (ValueError, KeyError, TypeError) as exc:
                result = {"error": str(exc)}
            trace.append({"turn": turn, "tool": name, "arguments": arguments,
                          "result": {key: value for key, value in result.items() if key != "plan"}})
            if status is not None:
                return {"status": status, **result, "trace": trace}
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result, ensure_ascii=False)})
    return {"status": "needs_review", "reason": "模型未在工具轮数内提交经复核的候选", "plan": planning.previous, "trace": trace}


def open_ledger(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS event_log (
        id TEXT PRIMARY KEY, target_date TEXT NOT NULL, hour INTEGER NOT NULL, payload TEXT NOT NULL,
        result TEXT NOT NULL, logged_at TEXT NOT NULL
    )""")
    return db


def process_event(event, *, ledger=DEFAULT_LEDGER, runs=DEFAULT_RUNS, model=complete, sources=None,
                  policy_store=None, policy_model=None, shared_agent=False):
    event = read_event(event)
    payload = json.dumps(event, ensure_ascii=False, sort_keys=True)
    target = event["target_date"]
    hour = event.get("hour", 24)
    with closing(open_ledger(ledger)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("SELECT payload, result FROM event_log WHERE id = ?", (event["id"],)).fetchone()
        if existing:
            if payload != existing["payload"]:
                raise ValueError("同一个事件编号不能用于不同内容")
            return json.loads(existing["result"])
        history = db.execute("SELECT hour, payload, result FROM event_log WHERE target_date = ? ORDER BY rowid",
                             (target,)).fetchall()
        if history and (history[-1]["hour"] == 24 or history[-1]["hour"] > hour):
            raise ValueError("当日已结算或事件时间早于已处理记录")
        prior_events = [json.loads(row["payload"]) for row in history]
        if prior_events and event["replay_id"] != prior_events[0]["replay_id"]:
            raise ValueError("同一日期须沿用已登记的回放批次")
        _, records = read_replay_batch(runs, event["replay_id"], target)
        record = records[0]
        prior_results = [json.loads(row["result"]) for row in history]
        pending_policy = any(item.get("policy_unresolved") for item in prior_results)
        previous = prior_results[-1]["plan"] if history else original_plan(record)
        changes = [change for result, item in zip(prior_results, prior_events, strict=True)
                   for change in result.get("resolved_changes", item.get("changes", []))]
        if event["type"] == "review":
            latest = next((result for result in reversed(prior_results) if result["status"] != "no_change"), None)
            if not latest or latest["status"] != "needs_review" or latest["event"]["id"] != event["review_of"]:
                raise ValueError("仅可继续同日最近一次待人工复核的事件")
            ev = apply_changes(record, changes)[0]
            for edit in event["changes"]:
                if edit["type"] == "set_departure" and (hour > ev["departure_hour"]
                        or edit["departure_hour"] <= ev["arrival_hour"]):
                    raise ValueError("请在车辆离场前修订，并保留有效的充电窗口")
                if edit["type"] == "set_reserve" and edit["minimum_soc_pct"] < 100 * record["scenario"]["battery"]["minimum_soc"]:
                    raise ValueError("临时备用下限不得低于站点电池下限")
        if hour < 24:
            snapshot = None
            resolved = event.get("changes", [])
            if event["type"] == "site_tick":
                if sources is None:
                    raise ValueError("site_tick 需要配置站点数据源")
                provider = JsonReplaySources(sources) if isinstance(sources, Path) else sources
                snapshot = read_site_snapshot(provider, target, hour)
                resolved = snapshot.changes
                if resolved:
                    read_event({**event, "type": "change", "changes": resolved})
            policy, prefix = None, None
            has_calendar_change = any(change["type"] == "calendar_load" for change in resolved)
            if policy_store is not None and has_calendar_change and not pending_policy:
                context = {"site": record["scenario"]["building"], "date": target, "hour": hour,
                           "activities": snapshot.calendar if snapshot else []}
                if snapshot is None:
                    policy = {"status": "needs_review", "reason": "活动变更缺少可核验的日历和人数",
                              "context": context, "evidence": [], "trace": [], "changes": []}
                else:
                    try:
                        policy, policy_messages = resolve_policy(
                            policy_store, context, model if shared_agent else policy_model or model,
                            dispatch_system=SYSTEM if shared_agent else None,
                        )
                    except (sqlite3.Error, ValueError):
                        policy = {"status": "needs_review", "reason": "规程数据库不可读取或数据格式无效",
                                  "context": context, "evidence": [], "trace": [], "changes": []}
                    else:
                        if shared_agent:
                            prefix = policy_messages
                resolved = resolved + policy["changes"]
            planning = EventPlanning(record, previous, changes + resolved, hour)
            if pending_policy or (policy and policy["status"] != "confirmed"):
                reason = policy["reason"] if policy else "本日有尚未确认的规程，后续自动采用暂停"
                result = {"status": "needs_review", "reason": reason, "plan": planning.previous, "trace": [],
                          "policy_unresolved": True}
            elif resolved:
                result = respond_to_event(event, planning, model, snapshot, policy=policy, prefix=prefix)
            else:
                result = {"status": "no_change", "reason": "本站点时刻没有新发布的变化", "plan": previous, "trace": []}
            if policy is not None:
                result["policy"] = {**policy, "agent": "dispatch" if shared_agent else "policy"}
            if snapshot is not None:
                result.update(resolved_changes=resolved, site_before=simulated_device_state(planning, snapshot))
                if result["status"] == "adopted":
                    result["simulation_setpoints"] = {"hour": hour, "battery_kw": result["plan"]["battery_kw"][hour],
                                                       "ev_kw": result["plan"]["ev_kw"][hour]}
            result["previous_event_id"] = prior_events[-1]["id"] if prior_events else None
            result["forecast_before"] = planning.metrics(planning.previous)
            result["changed_hours"] = [
                {"hour": slot, "before": {key: previous[key][slot] for key in previous},
                 "after": {key: result["plan"][key][slot] for key in previous}}
                for slot in range(hour, 24)
                if any(abs(previous[key][slot] - result["plan"][key][slot]) > TOLERANCE for key in previous)
            ]
        else:
            settled = settle(record, previous, changes, policy_unresolved=pending_policy)
            result = {"status": "settled", "settlement": settled, "adjustment_events": [e["id"] for e in prior_events]}
        result.update(event=event, citylearn_revision=record["scenario"]["citylearn_revision"])
        db.execute("INSERT INTO event_log VALUES (?, ?, ?, ?, ?, ?)",
                   (event["id"], target, hour, payload, json.dumps(result, ensure_ascii=False),
                    datetime.now(timezone.utc).isoformat()))
    return result


def watch_events(inbox, ledger, *, once=False, interval=5, model=complete, sources=None, policy_db=None):
    inbox.mkdir(parents=True, exist_ok=True)
    policy_store = PolicyStore(policy_db) if policy_db is not None else None
    processed = {}
    last_error = None
    while True:
        for file in sorted(inbox.glob("*.json")):
            try:
                version = file.stat().st_mtime_ns
                if processed.get(file) == version:
                    continue
                events = json.loads(file.read_text(encoding="utf-8"))
                for event in events if isinstance(events, list) else [events]:
                    result = process_event(event, ledger=ledger, model=model, sources=sources,
                                           policy_store=policy_store)
                    print(f"{result['event']['id']} {result['status']}", flush=True)
                export_report(ledger)
            except (OSError, ValueError, sqlite3.Error) as exc:
                if once:
                    raise
                error = f"{file.name} {exc}"
                if error != last_error:
                    print(error, flush=True)
                last_error = error
                break
            processed[file] = version
            last_error = None
        if once:
            return
        time.sleep(interval)


def write_csv(path, fields, rows):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, newline="", encoding="utf-8-sig", delete=False) as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    Path(stream.name).replace(path)


def export_report(ledger):
    root = ledger.with_name(ledger.stem + "-reports")
    root.mkdir(parents=True, exist_ok=True)
    with closing(open_ledger(ledger)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("SELECT result, logged_at FROM event_log ORDER BY target_date, hour, rowid").fetchall()
        return write_report(root, [{**json.loads(row["result"]), "logged_at": row["logged_at"]} for row in rows])


def write_report(root, results):
    settled = [(r["event"]["target_date"], r["settlement"]) for r in results if r["status"] == "settled"]
    comparable = [value for _, value in settled if value["comparable"]]
    daily_rows = []
    net = 0.0
    for date, value in settled:
        net += value["savings_usd"] or 0
        daily_rows.append({"date": date, "comparable": value["comparable"], "savings_usd": value["savings_usd"],
                           "policy_unresolved": value.get("policy_unresolved", False),
                           "cumulative_savings_usd": net, "avoided_import_kwh": value["avoided_import_kwh"],
                           **{f"{name}_{key}": value[name][key] for name in ("baseline", "adjusted")
                              for key in ("cost", "import_kwh", "peak_kw", "over_limit_hours", "ev_shortfall_kwh",
                                          "reserve_breach_hours")}})
    hourly = [{"date": date, **hour} for date, value in settled for hour in value["hourly"]]
    if daily_rows:
        write_csv(root / "daily.csv", list(daily_rows[0]), daily_rows)
        write_csv(root / "hourly.csv", list(hourly[0]), hourly)
    with tempfile.NamedTemporaryFile(mode="w", dir=root, encoding="utf-8", delete=False) as stream:
        for result in results:
            stream.write(json.dumps(result, ensure_ascii=False) + "\n")
    Path(stream.name).replace(root / "event_log.jsonl")
    baseline_cost = fsum(v["baseline"]["cost"] for v in comparable)
    savings = fsum(v["savings_usd"] for v in comparable)
    summary = {"billing_basis": "citylearn_replay_purchase_energy_only", "baseline": "original_day_ahead_plan",
               "settled_days": len(settled), "comparable_days": len(comparable),
               "not_comparable_days": len(settled) - len(comparable),
               "adopted_events": sum(r["status"] == "adopted" for r in results),
               "retained_events": sum(r["status"] == "retained" for r in results),
               "needs_review_events": sum(r["status"] == "needs_review" for r in results),
               "comparable_baseline_cost_usd": baseline_cost if comparable else None,
               "comparable_adjusted_cost_usd": fsum(v["adjusted"]["cost"] for v in comparable) if comparable else None,
               "net_savings_usd": savings if comparable else None,
               "savings_pct": 100 * savings / baseline_cost if baseline_cost else None,
               "avoided_import_kwh": fsum(v["avoided_import_kwh"] for v in comparable) if comparable else None,
               "output_directory": str(root.absolute())}
    if daily_rows:
        chart = root / "index.html"
        html_summary = {
            "source": "自动调度账本", "start_date": daily_rows[0]["date"], "end_date": daily_rows[-1]["date"],
            "compared_days": len(comparable), "requested_days": len(settled), "baseline_label": "原始日前方案",
            "baseline_cost": baseline_cost, "joint_cost": summary["comparable_adjusted_cost_usd"],
            "savings_pct": summary["savings_pct"], "net_savings": summary["net_savings_usd"],
            "cheaper_days": sum(v["savings_usd"] > TOLERANCE for v in comparable),
            "dearer_days": sum(v["savings_usd"] < -TOLERANCE for v in comparable),
            "joint_replay_over_limit_days": sum(v["adjusted"]["over_limit_hours"] > 0 for v in comparable),
            "excluded_days": [v for _, v in settled if not v["comparable"]],
        }
        chart_rows = [{"date": row["date"], "status": ("规程证据待确认" if row["policy_unresolved"] else
                       "已比较" if row["comparable"] else "车辆或备用服务未达标"),
                       "baseline_cost": row["baseline_cost"], "joint_cost": row["adjusted_cost"],
                       "saved_cost": row["savings_usd"], "cumulative_saved_cost": row["cumulative_savings_usd"],
                       "joint_peak_kw": row["adjusted_peak_kw"], "joint_limit_exceeded_hours": row["adjusted_over_limit_hours"]}
                      for row in daily_rows]
        with tempfile.NamedTemporaryFile(mode="w", dir=root, encoding="utf-8", delete=False) as stream:
            stream.write(report_html(html_summary, chart_rows))
        Path(stream.name).replace(chart)
        summary["chart_path"] = str(chart.absolute())
    with tempfile.NamedTemporaryFile(mode="w", dir=root, encoding="utf-8", delete=False) as stream:
        json.dump(summary, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    Path(stream.name).replace(root / "summary.json")
    return summary
