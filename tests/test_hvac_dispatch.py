import csv
import json
import os
import tempfile
import unittest
from pathlib import Path

from energy_dispatch.data import DEFAULT_DB
from energy_dispatch.dispatch import DEFAULT_EMHASS, DEFAULT_RUNS
from energy_dispatch.emhass import write_json
from energy_dispatch.hvac_dispatch import compare_hvac_dispatch


SOURCE = DEFAULT_RUNS / os.getenv("ENERGY_TEST_REPLAY", "replay-qi6l1725")


@unittest.skipUnless((SOURCE / "manifest.json").is_file() and DEFAULT_EMHASS.with_name("python").is_file(),
                     "需要 README 的 CityLearn 回放示例和求解环境")
class OfficeDispatchTest(unittest.TestCase):
    def test_joint_cooling_shares_site_power_balance_and_preserves_service(self):
        manifest = json.loads((SOURCE / "manifest.json").read_text())
        entry = manifest["days"][0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / SOURCE.name
            run = source / entry["run_id"]
            run.mkdir(parents=True)
            (run / "result.json").write_bytes((SOURCE / entry["run_id"] / "result.json").read_bytes())
            write_json(source / "manifest.json", {**manifest, "days": [entry]})
            args = {"replay_id": source.name, "target_date": entry["target_date"], "margin_kw": 1.5}
            with self.assertRaisesRegex(ValueError, "窗口不足"):
                compare_hvac_dispatch(DEFAULT_DB, {**args, "ev_departure_hour": 17}, runs=root)

            result = compare_hvac_dispatch(DEFAULT_DB, {**args, "ev_departure_hour": 18}, runs=root)
            self.assertEqual(result["days"], 1)
            self.assertEqual(result["matched_service_cost"]["independent"]["days"], 1)
            with Path(result["hourly_csv_path"]).open(encoding="utf-8-sig") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 3 * 24)
            by_strategy = {name: [r for r in rows if r["strategy"] == name] for name in result["strategies"]}
            terminal = float(by_strategy["thermostat"][-1]["indoor_c_at_end"])
            for name, steps in by_strategy.items():
                self.assertAlmostEqual(float(steps[-1]["indoor_c_at_end"]), terminal, places=5)
                self.assertAlmostEqual(float(steps[-1]["soc_at_end"]), 0.8, places=5)
                self.assertEqual([float(s["ev_kw"]) for s in steps[16:18]], [3, 3])
                self.assertAlmostEqual(sum(float(s["ev_kw"]) for s in steps), 6, places=5)
                for s in steps:
                    power = (float(s["observed_load_kwh"]) - float(s["observed_pv_kwh"]) + float(s["ev_kw"])
                             - float(s["battery_kw"]) + float(s["hvac_kw"]))
                    self.assertAlmostEqual(max(0, power), float(s["import_kw"]))
                    if s["occupied"] == "True":
                        self.assertTrue(23 - 1e-5 <= float(s["indoor_c_at_end"]) <= 26 + 1e-5)
                self.assertAlmostEqual(result["strategies"][name]["cost"],
                                       sum(float(s["import_kw"]) * float(s["price_usd_kwh"]) for s in steps))
            self.assertNotEqual([s["hvac_kw"] for s in by_strategy["independent"]],
                                [s["hvac_kw"] for s in by_strategy["joint"]])
