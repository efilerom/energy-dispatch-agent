import csv
import json
import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from energy_dispatch.auto_dispatch import EventPlanning, apply_changes, original_plan, read_event
from energy_dispatch.auto_events import export_report, process_event
from energy_dispatch.dispatch import DEFAULT_EMHASS, DEFAULT_RUNS
from energy_dispatch.rolling import read_replay_batch

BATCH = os.getenv("ENERGY_TEST_REPLAY", "replay-qi6l1725")


def change(date, hour, updates):
    return {"id": date + "-event", "type": "change", "replay_id": BATCH, "target_date": date,
            "hour": hour, "changes": updates}


def close_day(event):
    return {"id": event["target_date"] + "-close", "type": "close_day", "replay_id": BATCH,
            "target_date": event["target_date"]}


class InputTest(unittest.TestCase):
    def test_events_cannot_modify_elapsed_hours(self):
        event = change("2022-08-03", 18, [{"type": "calendar_load", "start_hour": 17, "end_hour": 21, "extra_kw": 1}])
        with self.assertRaisesRegex(ValueError, "通知整点"):
            read_event(event)

    def test_review_adjusts_only_future_reserve_and_keeps_equipment_floor(self):
        original = {"type": "soc_reserve", "start_hour": 16, "end_hour": 21, "minimum_soc_pct": 80}
        update = {"type": "set_reserve", "start_hour": 18, "end_hour": 20, "minimum_soc_pct": 65}
        event = {**change("2022-08-03", 18, [update]), "type": "review", "review_of": "pending"}
        read_event(event)
        record = {"scenario": {"ev": {}, "battery": {"minimum_soc": 0.5}}, "forecast": {"price_per_kwh": [1]*24}}
        floors = apply_changes(record, [original, update])[1]
        self.assertEqual(floors[15:22], [0.5, 0.8, 0.8, 0.65, 0.65, 0.8, 0.5])
        with self.assertRaises(ValueError):
            read_event({**event, "changes": [{**update, "start_hour": 17}]})


@unittest.skipUnless((DEFAULT_RUNS / BATCH / "manifest.json").is_file()
                     and DEFAULT_EMHASS.with_name("python").is_file(), "需要 README 的回放批次和求解环境")
class AutomaticDispatchTest(unittest.TestCase):
    def test_agent_observes_rejection_resolves_and_settles_once(self):
        event = change("2022-08-03", 18, [{"type": "calendar_load", "start_hour": 18, "end_hour": 21, "extra_kw": 1.2}])
        count = 0

        def mock_model(messages, *, tools):
            nonlocal count
            count += 1
            if count == 1:
                name, args = "inspect_plan", {}
            elif count == 2:
                self.assertEqual(json.loads(messages[-1]["content"])["known_through_hour"], 17)
                name, args = "try_dispatch", {"margin_kw": 0.35}
            elif count == 3:
                failed = json.loads(messages[-1]["content"])
                self.assertFalse(failed["eligible"])
                self.assertGreater(failed["forecast"]["stress_grid_excess_kwh"], 0)
                name, args = "select_dispatch", {"candidate_id": failed["candidate_id"], "reason": "测试不合格候选"}
            elif count == 4:
                self.assertIn("无法采用", json.loads(messages[-1]["content"])["error"])
                name, args = "try_dispatch", {"margin_kw": 1.5}
            else:
                passed = json.loads(messages[-1]["content"])
                self.assertTrue(passed["eligible"])
                name, args = "select_dispatch", {"candidate_id": passed["candidate_id"], "reason": "提高预留后通过检验"}
            return {"tool_calls": [{"id": str(count), "function": {"name": name, "arguments": json.dumps(args)}}]}

        with tempfile.TemporaryDirectory() as temporary:
            ledger = Path(temporary) / "events.sqlite3"
            result = process_event(event, ledger=ledger, model=mock_model)
            self.assertEqual(result["status"], "adopted")
            self.assertEqual(process_event(event, ledger=ledger, model=mock_model), result)
            self.assertEqual(count, 5)
            record = read_replay_batch(DEFAULT_RUNS, BATCH, event["target_date"])[1][0]
            original = original_plan(record)
            self.assertEqual(result["plan"]["battery_kw"][:18], original["battery_kw"][:18])
            self.assertEqual(result["plan"]["ev_kw"][:18], original["ev_kw"][:18])
            changed_future = deepcopy(record)
            changed_future["replay"]["load_kwh"][18:] = [1000] * 6
            a = EventPlanning(record, original, event["changes"], 18)
            b = EventPlanning(changed_future, original, event["changes"], 18)
            self.assertEqual(a.load, b.load)
            self.assertEqual(a.candidate(1.5), b.candidate(1.5))

            close = close_day(event)
            settlement = process_event(close, ledger=ledger)["settlement"]
            self.assertTrue(settlement["comparable"])
            self.assertEqual(process_event(close, ledger=ledger)["settlement"], settlement)
            with self.assertRaisesRegex(ValueError, "已结算"):
                process_event({**event, "id": "new"}, ledger=ledger, model=mock_model)
            report = export_report(ledger)
            self.assertEqual(report["settled_days"], 1)
            with (Path(report["output_directory"]) / "hourly.csv").open(encoding="utf-8-sig") as stream:
                hours = list(csv.DictReader(stream))
            self.assertEqual(len(hours), 24)
            self.assertAlmostEqual(sum(float(row["savings_usd"]) for row in hours), report["net_savings_usd"])

    def test_unachievable_ev_task_is_recorded_without_claiming_savings(self):
        event = change("2022-08-05", 16, [{"type": "early_departure", "departure_hour": 16}])

        def review(messages, *, tools):
            return {"tool_calls": [{"id": "r", "function": {"name": "request_review",
                     "arguments": '{"reason":"车辆到站即离场，充电窗口不足"}'}}]}

        with tempfile.TemporaryDirectory() as temporary:
            ledger = Path(temporary) / "events.sqlite3"
            result = process_event(event, ledger=ledger, model=review)
            self.assertEqual(result["status"], "needs_review")
            day = process_event(close_day(event), ledger=ledger)["settlement"]
            self.assertEqual(day["adjusted"]["ev_shortfall_kwh"], 6)
            self.assertIsNone(day["savings_usd"])
            report = export_report(ledger)
            self.assertEqual(report["not_comparable_days"], 1)
            self.assertIsNone(report["net_savings_usd"])

    def test_operator_can_resume_pending_decision_and_settle(self):
        event = change("2022-08-03", 16, [{"type": "early_departure", "departure_hour": 16}])
        edit = {**event, "id": "operator-1", "type": "review", "review_of": event["id"],
                "changes": [{"type": "set_departure", "departure_hour": 23}]}

        def model(messages, *, tools):
            name, arguments = "request_review", {"reason": "车辆窗口不足"}
            if json.loads(messages[1]["content"])["event"]["type"] == "review":
                if messages[-1]["role"] == "user":
                    name, arguments = "try_dispatch", {"margin_kw": 1.5}
                else:
                    candidate = json.loads(messages[-1]["content"])
                    self.assertTrue(candidate["eligible"])
                    name, arguments = "select_dispatch", {"candidate_id": candidate["candidate_id"], "reason": "复核后达标"}
            return {"tool_calls": [{"id": name, "function": {"name": name, "arguments": json.dumps(arguments)}}]}

        with tempfile.TemporaryDirectory() as temporary:
            ledger = Path(temporary) / "events.sqlite3"
            prior = process_event(event, ledger=ledger, model=model)
            self.assertEqual(prior["status"], "needs_review")
            with self.assertRaisesRegex(ValueError, "最近一次"):
                process_event({**edit, "review_of": "stale"}, ledger=ledger, model=model)
            revised = process_event(edit, ledger=ledger, model=model)
            self.assertEqual(revised["status"], "adopted")
            self.assertEqual(revised["plan"]["battery_kw"][:16], prior["plan"]["battery_kw"][:16])
            self.assertEqual(process_event(edit, ledger=ledger, model=model), revised)
            self.assertEqual(process_event(close_day(event), ledger=ledger)["settlement"]["adjusted"]["ev_shortfall_kwh"], 0)
