import json
import os
import tempfile
import unittest
from pathlib import Path

from energy_dispatch.emhass import write_json
from energy_dispatch.dispatch import DEFAULT_EMHASS, DEFAULT_RUNS
from energy_dispatch.rolling import replay_intraday, replay_state, revised_forecast, validated_events


SOURCE = DEFAULT_RUNS / os.getenv("ENERGY_TEST_REPLAY", "replay-qi6l1725")


class RollingInputsTest(unittest.TestCase):
    def test_forecast_reacts_to_completed_period(self):
        forecast = {"load_kwh": [2] * 24, "pv_kwh": [1] * 24}
        load, pv = revised_forecast(forecast, [3], [0.5], 1)
        self.assertEqual((load[0], pv[0]), (3, 0.5))
        self.assertEqual((load[4], pv[4]), (2, 1))

    def test_invalid_event_cannot_change_elapsed_period(self):
        with self.assertRaisesRegex(ValueError, "生效前"):
            validated_events([{"type": "soc_reserve", "announced_hour": 19, "start_hour": 18,
                               "end_hour": 21, "minimum_soc_pct": 70}])


@unittest.skipUnless(
    (SOURCE / "manifest.json").is_file() and DEFAULT_EMHASS.with_name("python").is_file(),
    "需要 README 的 CityLearn 回放示例和求解环境",
)
class RollingReplayTest(unittest.TestCase):
    def test_events_change_only_future_operations(self):
        source = SOURCE
        manifest = json.loads((source / "manifest.json").read_text())
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            batch = root / source.name
            entry = manifest["days"][0]
            run = batch / entry["run_id"]
            run.mkdir(parents=True)
            (run / "result.json").write_bytes((source / entry["run_id"] / "result.json").read_bytes())
            write_json(batch / "manifest.json", {**manifest, "days": [entry]})
            args = {"replay_id": batch.name, "target_date": "2022-08-02"}
            before = replay_intraday(args, runs=root)
            changed = replay_intraday({**args, "events": [
                {"type": "early_departure", "announced_hour": 17, "departure_hour": 20},
                {"type": "soc_reserve", "announced_hour": 17, "start_hour": 19, "end_hour": 22,
                 "minimum_soc_pct": 70},
            ]}, runs=root)
            initial = json.loads(Path(before["details_path"]).read_text())[0]["steps"]
            steps = json.loads(Path(changed["details_path"]).read_text())[0]["steps"]
            self.assertEqual(initial[:17], steps[:17])
            self.assertEqual([step["observed_through_hour"] for step in steps], list(range(-1, 23)))
            self.assertEqual(changed["fixed"]["ev_shortfall_kwh"], 6)
            self.assertEqual(changed["rolling"]["ev_shortfall_kwh"], 0)
            self.assertEqual(changed["rolling"]["reserve_breach_hours"], 0)
            self.assertAlmostEqual(steps[-1]["soc_at_end"], 0.8)
            result = replay_state({"rolling_id": changed["rolling_id"], "target_date": "2022-08-02",
                                   "hour": 21}, runs=root)
            self.assertEqual(result["minimum_soc_at_end"], 0.7)
            self.assertEqual(steps[22]["minimum_soc_at_end"], 0.5)

            surprise = replay_intraday({**args, "events": [
                {"type": "pv_drop", "start_hour": 10, "end_hour": 16, "fraction": 0.4},
            ]}, runs=root)
            shaded = json.loads(Path(surprise["details_path"]).read_text())[0]["steps"]
            self.assertEqual(initial[:10], shaded[:10])
            self.assertEqual(initial[10]["forecast_pv_kwh"], shaded[10]["forecast_pv_kwh"])
            self.assertAlmostEqual(shaded[10]["observed_pv_kwh"], initial[10]["observed_pv_kwh"] * 0.4)
