"""Compare single and cooperating agents against the same policy cases and solver."""

import argparse
import json
import tempfile
from collections import Counter
from pathlib import Path
from time import perf_counter

from energy_dispatch.agent import complete
from energy_dispatch.auto_dispatch import original_plan, service_met, settle
from energy_dispatch.auto_events import export_report, process_event, write_csv
from energy_dispatch.data import DEFAULT_DB
from energy_dispatch.dispatch import DEFAULT_RUNS
from energy_dispatch.emhass import write_json
from energy_dispatch.policy_store import DEFAULT_CORPUS, PolicyStore, build_policy_db
from energy_dispatch.rolling import read_replay_batch
from energy_dispatch.savings import replay_period
from energy_dispatch.site_sources import JsonReplaySources
from experiments.replay_page import render_page
from experiments.site_sources_replay import simulated_model

CASES = Path(__file__).with_name("policy_cases.json")
MODES = ("baseline", "single_rag", "dual_rag")
DEMO_CASES = ("current", "conflict")


def mock_policy_model(messages, *, tools):
    if tools[0]["function"]["name"] != "search_policy":
        # When one agent does both phases, dispatch receives its whole policy transcript.
        event_index = max(i for i, msg in enumerate(messages) if msg["role"] == "user")
        return simulated_model(messages[event_index:], tools=tools)
    results = [json.loads(row["content"]) for row in messages if row["role"] == "tool"]
    if results:
        name = "confirm_policy"
        args = {"clause_ids": [row["id"] for row in results[-1]["clauses"] if row["windows"]]}
    else:
        name, args = "search_policy", {"query": "晚间办公活动 备用电量 SOC"}
    return {"tool_calls": [{"id": f"policy-local-{len(results)}", "function": {
        "name": name, "arguments": json.dumps(args, ensure_ascii=False),
    }}]}


def run_case(case, replay_id, mode, run, store, model, *, runs=DEFAULT_RUNS):
    run.mkdir(parents=True, exist_ok=True)
    date, hour = case["date"], case["hour"]
    site = {"calendar": [{"date": date, "published_hour": hour, **{
        key: case[key] for key in ("start_hour", "end_hour", "attendees")}}],
        "weather": [], "devices": []}
    source_json = run / f'{case["id"]}-site.json'
    write_json(source_json, site)
    event = {"id": case["id"], "replay_id": replay_id, "type": "site_tick", "target_date": date, "hour": hour}
    ledger = run / f'{case["id"]}.sqlite3'
    calls = Counter()

    def dispatch_model(messages, *, tools):
        calls["dispatch_agent"] += 1
        return model(messages, tools=tools)

    def policy_model(messages, *, tools):
        calls["policy_agent"] += 1
        return model(messages, tools=tools)

    started = perf_counter()
    result = process_event(
        event, ledger=ledger, runs=runs, sources=JsonReplaySources(source_json),
        policy_store=None if mode == "baseline" else store,
        model=dispatch_model, policy_model=policy_model, shared_agent=mode == "single_rag",
    )
    elapsed = perf_counter() - started
    closed = process_event({"id": f'{case["id"]}-close', "replay_id": replay_id, "target_date": date,
                            "type": "close_day"}, ledger=ledger, runs=runs)
    export_report(ledger)

    _, records = read_replay_batch(runs, replay_id, date)
    record = records[0]
    prior = original_plan(record)
    if any(result["plan"][key][:hour] != prior[key][:hour] for key in prior):
        raise ValueError(f"案例 {case['id']} 改动了已执行时段")
    policy = result.get("policy", {})
    evidence = sorted(item["id"] for item in policy.get("evidence", []))
    expected = []
    if case["minimum_soc_pct"] is not None:
        expected = [{"type": "policy_reserve", "start_hour": max(hour, case["start_hour"], 18),
                     "end_hour": min(case["end_hour"], 21), "minimum_soc_pct": case["minimum_soc_pct"]}]
    observed = [row for row in result["resolved_changes"] if row["type"] != "policy_reserve"]
    ground_truth_bill = settle(record, result["plan"], observed + expected, policy_unresolved=case["review"])
    adopt = result["status"] in {"adopted", "retained"}
    decision_ok = (result["status"] == "needs_review" if case["review"] else
                   adopt and service_met(ground_truth_bill["adjusted"]))
    row = {"mode": mode, "case": case["id"], "label": case["label"], "status": result["status"],
           "policy_status": policy.get("status", "not_checked"),
           "evidence_correct": (policy.get("status") == ("needs_review" if case["review"] else "confirmed")
                                and evidence == sorted(case["expected_clauses"])),
           "constraints_correct": policy.get("changes", []) == expected,
           "decision_correct": decision_ok,
           "wrong_adoption": adopt and (case["review"] or not service_met(ground_truth_bill["adjusted"])),
           "reserve_breach_hours": None if case["review"] else ground_truth_bill["adjusted"]["reserve_breach_hours"],
           "ev_shortfall_kwh": ground_truth_bill["adjusted"]["ev_shortfall_kwh"],
           "peak_kw": ground_truth_bill["adjusted"]["peak_kw"],
           "cost_usd": ground_truth_bill["adjusted"]["cost"],
           "comparable_savings_usd": ground_truth_bill["savings_usd"],
           "ledger_comparable": closed["settlement"]["comparable"],
           "dispatch_agent_calls": calls["dispatch_agent"], "policy_agent_calls": calls["policy_agent"],
           "elapsed_seconds": round(elapsed, 3)}
    return row, (result, closed)


def summarize(rows):
    return {mode: {
        key: sum(row[key] for row in rows if row["mode"] == mode)
        for key in ("evidence_correct", "constraints_correct", "decision_correct", "wrong_adoption",
                    "dispatch_agent_calls", "policy_agent_calls", "elapsed_seconds")
    } for mode in MODES if any(row["mode"] == mode for row in rows)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay-id", help="复用覆盖 2022-08-02 至 2022-08-04 的批次")
    parser.add_argument("--live-model", action="store_true", help="通过已配置的模型 API 运行")
    parser.add_argument("--case", choices=[row["id"] for row in json.loads(CASES.read_text(encoding="utf-8"))])
    parser.add_argument("--mode", choices=MODES)
    args = parser.parse_args()
    replay_id = args.replay_id
    if replay_id is None:
        replay_id = replay_period(DEFAULT_DB, "2022-08-02", "2022-08-04", {
            "minimum_soc_pct": 50, "import_limit_kw": 6,
            "ev": {"arrival_hour": 16, "departure_hour": 23, "energy_kwh": 6, "power_kw": 3},
        })["replay_id"]
    DEFAULT_RUNS.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="policy-replay-", dir=DEFAULT_RUNS.resolve()))
    db = run / "policy.sqlite3"
    corpus = build_policy_db(DEFAULT_CORPUS, db)
    store = PolicyStore(db)
    model = complete if args.live_model else mock_policy_model
    cases = [row for row in json.loads(CASES.read_text(encoding="utf-8")) if args.case in (None, row["id"])]
    modes = (args.mode,) if args.mode else MODES
    rows, demo = [], []
    for mode in modes:
        for case in cases:
            row, events = run_case(case, replay_id, mode, run / mode, store, model)
            rows.append(row)
            if mode == "dual_rag" and case["id"] in DEMO_CASES:
                demo.extend(events)
    write_csv(run / "evaluation.csv", list(rows[0]), rows)
    summary = {"replay_id": replay_id, "model": "configured_api" if args.live_model else "deterministic_mock",
               "case_count": len(cases), "clauses": corpus["clauses"], "source_sha256": corpus["source_sha256"],
               "results": summarize(rows)}
    write_json(run / "summary.json", summary)
    if demo:
        log = run / "demo-events.jsonl"
        log.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in demo), encoding="utf-8")
        _, records = read_replay_batch(DEFAULT_RUNS, replay_id, demo[0]["event"]["target_date"])
        context = "模拟规程 · 实际模型 API · 真实优化求解" if args.live_model else "模拟规程 · 模拟模型响应 · 真实优化求解"
        (run / "policy.html").write_text(render_page(log, records[0]["scenario"]["import_limit_kw"],
                                                    intro=context), encoding="utf-8")
    print(json.dumps({"run": str(run), **summary}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
