import json
import os
import tempfile
import unittest
from pathlib import Path

from energy_dispatch.auto_dispatch import apply_changes
from energy_dispatch.auto_events import process_event, watch_events
from energy_dispatch.dispatch import DEFAULT_EMHASS, DEFAULT_RUNS
from energy_dispatch.emhass import write_json
from energy_dispatch.rolling import read_replay_batch
from energy_dispatch.site_sources import JsonReplaySources, read_site_snapshot
from experiments.site_sources_replay import FIXTURE, demo_events, simulated_model

BATCH = os.getenv("ENERGY_TEST_REPLAY", "replay-qi6l1725")


class SourceSnapshotTest(unittest.TestCase):
    def test_weather_only_arrives_at_its_publication_hour(self):
        provider = JsonReplaySources(FIXTURE)
        self.assertEqual(read_site_snapshot(provider, "2022-08-04", 9).changes, [])
        first = read_site_snapshot(provider, "2022-08-04", 10)
        second = read_site_snapshot(provider, "2022-08-04", 12)
        self.assertEqual([row["fraction"] for row in first.changes + second.changes], [0.4, 1.0])
        self.assertEqual(first.weather[0]["shortwave_radiation_w_m2"], 200)


@unittest.skipUnless((DEFAULT_RUNS / BATCH / "manifest.json").is_file()
                     and DEFAULT_EMHASS.with_name("python").is_file(), "需要 README 的回放批次和求解环境")
class SiteReplayTest(unittest.TestCase):
    def test_watcher_reads_sources_replans_and_settles_with_revisions(self):
        events = demo_events(BATCH)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = root / "site.sqlite3"
            inbox = root / "inbox"
            inbox.mkdir()
            idle = {**events[0], "id": "idle", "hour": 16}
            result = process_event(idle, ledger=ledger, sources=FIXTURE,
                                   model=lambda *_args, **_kwargs: self.fail("空通知不能触发求解"))
            self.assertEqual(result["status"], "no_change")
            write_json(inbox / "ticks.json", events)
            watch_events(inbox, ledger, once=True, sources=FIXTURE, model=simulated_model)
            folder = root / "site-reports"
            log = [json.loads(row) for row in (folder / "event_log.jsonl").read_text().splitlines()]
            by_id = {x["event"]["id"]: x for x in log}
            vehicle = by_id["tick-2022-08-02-17"]
            self.assertEqual(vehicle["trace"][2]["tool"], "get_device_state")
            self.assertEqual(vehicle["trace"][2]["result"]["vehicle_departure_hour"], 20)
            self.assertEqual(by_id["close-2022-08-02"]["settlement"]["adjusted"]["ev_shortfall_kwh"], 0)
            calendar = by_id["tick-2022-08-03-18"]
            self.assertEqual(calendar["trace"][0]["result"]["load_changes"][0]["extra_kw"], 1.2)
            self.assertEqual([s["result"]["eligible"] for s in calendar["trace"] if s["tool"] == "try_dispatch"],
                             [False, True])
            self.assertEqual(calendar["simulation_setpoints"]["hour"], 18)
            first, second = (by_id[f"tick-2022-08-04-{hour}"] for hour in (10, 12))
            self.assertEqual([first["trace"][1]["tool"], second["trace"][1]["tool"]], ["get_weather_forecast"] * 2)
            self.assertEqual(first["plan"]["battery_kw"][:12], second["plan"]["battery_kw"][:12])
            record = read_replay_batch(DEFAULT_RUNS, BATCH, "2022-08-04")[1][0]
            hours = by_id["close-2022-08-04"]["settlement"]["hourly"]
            self.assertAlmostEqual(hours[10]["pv_kwh"], record["replay"]["pv_kwh"][10] * 0.4)
            self.assertAlmostEqual(hours[12]["pv_kwh"], record["replay"]["pv_kwh"][12])
            resolved = first["resolved_changes"] + second["resolved_changes"]
            _, _, _, pv_factors, _ = apply_changes(record, resolved)
            self.assertEqual(pv_factors[9:13], [1.0, 0.4, 0.4, 1.0])
            self.assertEqual(process_event(events[0], ledger=ledger)["status"], vehicle["status"])
