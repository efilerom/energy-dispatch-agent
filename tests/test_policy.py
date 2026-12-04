import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from energy_dispatch.auto_dispatch import apply_changes, read_event
from energy_dispatch.auto_events import process_event
from energy_dispatch.dispatch import DEFAULT_EMHASS, DEFAULT_RUNS
from energy_dispatch.policy_agent import resolve_policy
from energy_dispatch.policy_store import PolicyStore, build_policy_db
from experiments.policy_replay import CASES, MODES, mock_policy_model, run_case, summarize

BATCH = os.getenv("ENERGY_TEST_REPLAY", "replay-qi6l1725")


class PolicyTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        path = self.root / "policy.sqlite3"
        self.assertEqual(build_policy_db(target=path)["clauses"], 5)
        self.store = PolicyStore(path)

    def test_scope_filters_old_future_and_other_building(self):
        def matches(day, hour):
            return [row["id"] for row in self.store.available("Building_1", day, hour, "备用 SOC")]

        self.assertEqual(matches("2022-08-02", 18), ["B1-EVENT-RESERVE-v1-2"])
        self.assertEqual(matches("2022-08-03", 11), [])
        self.assertEqual(matches("2022-08-03", 12), ["B1-EVENT-RESERVE-v2-2"])
        self.assertEqual(matches("2022-08-06", 9), ["B1-EVENT-RESERVE-v3-2"])
        self.assertEqual({row["site"] for row in self.store.available("Building_2", "2022-08-03", 18)},
                         {"Building_2"})

    def test_activities_and_evidence_must_match(self):
        context = {"site": "Building_1", "date": "2022-08-03", "hour": 19,
                   "activities": [{"start_hour": 18, "end_hour": 21, "attendees": 10}]}
        result, _ = resolve_policy(self.store, context, mock_policy_model)
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["changes"], [{"type": "policy_reserve", "start_hour": 19, "end_hour": 21,
                                              "minimum_soc_pct": 70}])
        after, _ = resolve_policy(self.store, {**context, "hour": 21}, mock_policy_model)
        self.assertEqual(after["changes"], [])

        def invented(_messages, *, tools):
            return {"tool_calls": [{"id": "fake", "function": {
                "name": "confirm_policy", "arguments": '{"clause_ids":["unknown"]}'}}]}

        rejected, _ = resolve_policy(self.store, context, invented)
        self.assertEqual(rejected["status"], "needs_review")
        self.assertEqual(rejected["changes"], [])
        self.assertIn("已检索", rejected["trace"][0]["result"]["error"])

    def test_database_rebuild_does_not_replace_energy_database(self):
        energy = self.root / "energy.sqlite3"
        with closing(sqlite3.connect(energy)) as db, db:
            db.execute("CREATE TABLE hourly (key INTEGER)")
        with self.assertRaisesRegex(ValueError, "不是规程数据库"):
            build_policy_db(target=energy)
        with closing(sqlite3.connect(energy)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchone()[0], "hourly")
        raw = self.store.path.read_bytes()
        malformed = self.root / "invalid.json"
        malformed.write_text('[{"id":"malformed"}]', encoding="utf-8")
        with self.assertRaises(ValueError):
            build_policy_db(source=malformed, target=self.store.path)
        self.assertEqual(self.store.path.read_bytes(), raw)

    def test_external_event_and_temporary_override_cannot_replace_policy_floor(self):
        policy = {"type": "policy_reserve", "start_hour": 18, "end_hour": 21, "minimum_soc_pct": 70}
        event = {"id": "invalid", "target_date": "2022-08-03", "type": "change", "hour": 18,
                 "replay_id": BATCH, "changes": [policy]}
        with self.assertRaises(ValueError):
            read_event(event)
        temporary = {**policy, "type": "set_reserve", "minimum_soc_pct": 60, "end_hour": 22}
        record = {"scenario": {"ev": {}, "battery": {"minimum_soc": 0.5}},
                  "forecast": {"price_per_kwh": [1] * 24}}
        self.assertEqual(apply_changes(record, [policy, temporary])[1][17:23], [0.5, 0.7, 0.7, 0.7, 0.6, 0.5])


@unittest.skipUnless((DEFAULT_RUNS / BATCH / "manifest.json").is_file()
                     and DEFAULT_EMHASS.with_name("python").is_file(), "需要 CityLearn 日前回放及优化器")
class PolicyReplayTest(unittest.TestCase):
    def test_three_routes_share_cases_and_confirm_correctly(self):
        cases = json.loads(CASES.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy_db = root / "policy.sqlite3"
            build_policy_db(target=policy_db)
            store = PolicyStore(policy_db)
            rows = []
            for mode in MODES:
                for case in cases:
                    with self.subTest(mode=mode, case=case["id"]):
                        row, (event, closed) = run_case(case, BATCH, mode, root / mode, store, mock_policy_model)
                        rows.append(row)
                        if mode == "baseline":
                            continue
                        self.assertTrue(row["evidence_correct"])
                        self.assertTrue(row["constraints_correct"])
                        self.assertTrue(row["decision_correct"])
                        ledger = root / mode / f'{case["id"]}.sqlite3'
                        self.assertEqual(process_event(event["event"], ledger=ledger), event)
                        if case["review"]:
                            self.assertFalse(closed["settlement"]["comparable"])
                            self.assertIsNone(closed["settlement"]["savings_usd"])
                            self.assertTrue(all(slot["savings_usd"] is None for slot in closed["settlement"]["hourly"]))
                        if case["id"] == "current":
                            self.assertEqual(len(event["policy"]["trace"]), 2)
                            self.assertEqual(event["policy"]["agent"], "policy" if mode == "dual_rag" else "dispatch")
                            self.assertEqual(row["reserve_breach_hours"], 0)
            summary = summarize(rows)
            self.assertGreater(summary["baseline"]["wrong_adoption"], 0)
            self.assertEqual(summary["single_rag"]["wrong_adoption"], 0)
            self.assertEqual(summary["dual_rag"]["wrong_adoption"], 0)

    def test_hold_is_replayed_without_model_and_excluded_at_settlement(self):
        def forbidden(*args, **kwargs):
            self.fail("证据缺失时不得进入调度求解")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = root / "events.sqlite3"
            store = PolicyStore(root / "missing.sqlite3")
            base = {"replay_id": BATCH, "target_date": "2022-08-03"}
            event = {**base, "id": "calendar", "type": "change", "hour": 18,
                     "changes": [{"type": "calendar_load", "start_hour": 18, "end_hour": 21, "extra_kw": 1.2}]}
            first = process_event(event, ledger=ledger, policy_store=store, model=forbidden)
            self.assertTrue(first["policy_unresolved"])
            later = {**base, "id": "departure", "type": "change", "hour": 19,
                     "changes": [{"type": "early_departure", "departure_hour": 21}]}
            self.assertEqual(process_event(later, ledger=ledger, model=forbidden)["status"], "needs_review")
            bill = process_event({**base, "id": "end", "type": "close_day"}, ledger=ledger)["settlement"]
            self.assertTrue(bill["policy_unresolved"])
            self.assertFalse(bill["comparable"])
