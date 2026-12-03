"""Exercise source tools and real optimization with a local mock model."""

import argparse
import json
import tempfile
from pathlib import Path

from energy_dispatch.auto_events import accepted_metrics, watch_events
from energy_dispatch.data import DEFAULT_DB
from energy_dispatch.rolling import read_replay_batch
from energy_dispatch.savings import replay_period
from experiments.replay_page import render_page
from energy_dispatch.dispatch import DEFAULT_RUNS
from energy_dispatch.emhass import write_json

FIXTURE = Path(__file__).with_name("site_sources_demo.json")
READ_TOOLS = ("get_calendar_events", "get_weather_forecast", "get_device_state", "inspect_plan")


def simulated_model(messages, *, tools):
    history = [json.loads(message["content"]) for message in messages if message["role"] == "tool"]
    available = {tool["function"]["name"] for tool in tools}
    arguments = {}
    if len(history) < len(READ_TOOLS):
        name = READ_TOOLS[len(history)]
    else:
        current = history[3]["current"]
        attempts = history[4:]
        eligible = [(row["forecast"]["cost"], row["candidate_id"]) for row in attempts if row.get("eligible")]
        if accepted_metrics(current):
            eligible.append((current["cost"], "CURRENT"))
        margins = (0.35, 1.5, 2)
        if len(attempts) < len(margins) and (not attempts or not attempts[-1].get("eligible")):
            name, arguments = "try_dispatch", {"margin_kw": margins[len(attempts)]}
        elif eligible:
            _, candidate = min(eligible)
            name, arguments = "select_dispatch", {"candidate_id": candidate,
                "reason": "已核对来源与试算，按车辆、电池和购电要求选用预测费用最低的合格候选。"}
        else:
            name, arguments = "request_review", {"reason": "试算未找到同时满足服务与购电要求的候选。"}
    if name not in available:
        raise ValueError("演示工具未注册")
    return {"tool_calls": [{"id": f"local-{len(history)}", "function": {
        "name": name, "arguments": json.dumps(arguments, ensure_ascii=False),
    }}]}


def demo_events(replay_id):
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    ordered = sorted({(row["date"], row["published_hour"]) for rows in fixture.values() for row in rows})
    events = [{"id": f"tick-{date}-{hour}", "type": "site_tick", "target_date": date,
               "hour": hour, "replay_id": replay_id} for date, hour in ordered]
    events += [{"id": f"close-{date}", "type": "close_day", "target_date": date, "replay_id": replay_id}
               for date in sorted({date for date, _ in ordered})]
    return events


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay-id", help="复用已有批次，省略时从本地数据库生成三天日前计划")
    args = parser.parse_args()
    replay_id = args.replay_id
    if replay_id is None:
        manifest = replay_period(DEFAULT_DB, "2022-08-02", "2022-08-04", {
            "minimum_soc_pct": 50, "import_limit_kw": 6,
            "ev": {"arrival_hour": 16, "departure_hour": 23, "energy_kwh": 6, "power_kw": 3},
        })
        replay_id = manifest["replay_id"]
    _, records = read_replay_batch(DEFAULT_RUNS, replay_id, "2022-08-03")
    limit = records[0]["scenario"]["import_limit_kw"]
    DEFAULT_RUNS.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="auto-site-", dir=DEFAULT_RUNS.resolve()))
    inbox = run / "inbox"
    inbox.mkdir()
    write_json(inbox / "ticks.json", demo_events(replay_id))
    ledger = run / "site.sqlite3"
    watch_events(inbox, ledger, once=True, model=simulated_model, sources=FIXTURE)
    page = run / "site-reports" / "replay.html"
    page.write_text(render_page(page.with_name("event_log.jsonl"), limit), encoding="utf-8")
    print(page)
    print((run / "site-reports" / "summary.json").read_text(encoding="utf-8"), end="")


if __name__ == "__main__":
    main()
