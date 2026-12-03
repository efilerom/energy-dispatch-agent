import csv
import io
import json
import os
import tempfile
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

from energy_dispatch.agent import Agent, DISPATCH_TOOL_NAME, SAVINGS_TOOL_NAME
from energy_dispatch.data import DEFAULT_DB
from energy_dispatch.dispatch import DEFAULT_EMHASS, compare_dispatch_plans
from energy_dispatch.emhass import InfeasiblePlan, write_json
from energy_dispatch.savings import report_savings


@unittest.skipUnless(DEFAULT_DB.is_file() and DEFAULT_EMHASS.is_file(), "按 README 导入数据库并部署 EMHASS")
class DispatchTest(unittest.TestCase):
    def test_agent_updates_only_requested_reserve_with_real_solver(self):
        def response(call_id, arguments):
            return io.BytesIO(json.dumps({"choices": [{"message": {"tool_calls": [{
                "id": call_id, "type": "function",
                "function": {"name": DISPATCH_TOOL_NAME, "arguments": json.dumps(arguments)},
            }]}}]}).encode())

        responses = [
            response("first", {"target_date": "2022-08-02", "minimum_soc_pct": 50}),
            response("invalid", {"minimum_soc_pct": 85}),
            response("second", {"minimum_soc_pct": 70}),
        ]
        agent = Agent(DEFAULT_DB)
        with tempfile.TemporaryDirectory() as directory, patch(
            "energy_dispatch.agent.compare_dispatch_plans",
            side_effect=partial(compare_dispatch_plans, runs=Path(directory)),
        ), patch.dict(os.environ, {
            "ENERGY_MODEL": "test-model",
            "ENERGY_MODEL_API_KEY": "test-key",
            "ENERGY_MODEL_BASE_URL": "https://model.example/v1",
        }), patch("energy_dispatch.agent.urlopen", side_effect=responses) as transport:
            first = agent.ask("以 2022-08-01 为回放日期，给我明天最低 SOC 50% 的储能计划")
            rejected = agent.ask("应急电量提高到 85%")
            second = agent.ask("应急电量提高到 70%，其他条件照旧")

            tools = json.loads(transport.call_args.args[0].data)["tools"]
            self.assertIn(DISPATCH_TOOL_NAME, [tool["function"]["name"] for tool in tools])
            self.assertIn("起始和期末 SOC 80%", rejected["answer"])
            self.assertEqual(second["tool_calls"][0]["arguments"], {"minimum_soc_pct": 70})
            before, after = [result["tool_calls"][0]["output"] for result in (first, second)]
            self.assertEqual(before["forecast"], after["forecast"])
            self.assertEqual(before["replay"], after["replay"])
            expected = dict(before["scenario"], minimum_soc_pct=70)
            expected["battery"] = dict(expected["battery"], minimum_soc=0.7)
            self.assertEqual(after["scenario"], expected)
            self.assertEqual(after["change_from_previous"]["minimum_soc_pct"], 50)
            self.assertNotEqual(before["run_directory"], after["run_directory"])
            self.assertEqual(len(list(Path(directory).glob("dispatch-*"))), 2)

            for run, minimum, expected_costs in (
                (before, 0.50, (11.3249519, 10.4244045, 10.0655254)),
                (after, 0.70, (11.3249519, 10.7846235, 10.5678204)),
            ):
                self.assertEqual(run["status"], "Optimal")
                policies = run["policies"]
                for name, cost in zip(("no_battery", "fixed_peak_valley", "emhass"), expected_costs, strict=True):
                    self.assertAlmostEqual(policies[name]["replay"]["cost"], cost, places=6)
                    self.assertEqual(len(policies[name]["battery_kw"]), 24)
                    hours = policies[name]["grid_import_kwh_by_hour"]["replay"]
                    self.assertEqual(len(hours), 24)
                    self.assertAlmostEqual(sum(hours), policies[name]["replay"]["import_kwh"])
                for name in ("fixed_peak_valley", "emhass"):
                    policy = policies[name]
                    self.assertAlmostEqual(policy["minimum_soc"], minimum)
                    self.assertAlmostEqual(policy["terminal_soc"], 0.8)
                    self.assertEqual(len(policy["soc_end_of_hour"]), 24)
                self.assertTrue((Path(run["run_directory"]) / "emhass" / "opt_res_latest.csv").is_file())
            self.assertIn("回放费用变化 +0.5023", second["answer"])
            # Equal-cost dispatches can place charging in different low-price hours.
            before_peak, after_peak = (
                max(run["policies"]["emhass"]["grid_import_kwh_by_hour"]["replay"])
                for run in (before, after)
            )
            peak_change = after_peak - before_peak
            self.assertAlmostEqual(after["change_from_previous"]["policies"]["emhass"]["replay"]["peak_kw"],
                                   peak_change)
            self.assertIn(f"回放购电峰值变化 {peak_change:+.3f} kW", second["answer"])

    def test_joint_plan_import_limit_and_report_tool(self):
        arguments = {
            "target_date": "2022-08-02", "minimum_soc_pct": 50, "import_limit_kw": 12,
            "ev": {"arrival_hour": 16, "departure_hour": 23, "energy_kwh": 6, "power_kw": 3},
        }
        report_arguments = {"start_date": "2022-08-02", "end_date": "2022-08-03"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = compare_dispatch_plans(DEFAULT_DB, arguments, runs=root)
            limited = compare_dispatch_plans(DEFAULT_DB, {"import_limit_kw": 6}, first, runs=root)
            self.assertEqual(first["forecast"], limited["forecast"])
            self.assertEqual(limited["scenario"]["ev"], arguments["ev"])
            joint = limited["policies"]["joint"]
            self.assertAlmostEqual(joint["forecast"]["cost"], 7.7008, places=4)
            self.assertAlmostEqual(joint["forecast"]["peak_kw"], 6)
            self.assertAlmostEqual(sum(joint["ev_kw"]), 6)
            self.assertFalse(any(joint["ev_kw"][:16] + joint["ev_kw"][23:]))
            expected_exceeded = [
                hour for hour, amount in enumerate(joint["grid_import_kwh_by_hour"]["replay"])
                if amount > 6 + 1e-5
            ]
            self.assertEqual(joint["import_limit_exceeded_hours"]["replay"], expected_exceeded)
            with self.assertRaises(InfeasiblePlan):
                compare_dispatch_plans(DEFAULT_DB, {"import_limit_kw": 0.01}, limited, runs=root)

            reply = {"tool_calls": [{"id": "report", "type": "function", "function": {
                "name": SAVINGS_TOOL_NAME, "arguments": json.dumps(report_arguments),
            }}]}
            with patch("energy_dispatch.agent.complete", return_value=reply), patch(
                "energy_dispatch.agent.report_savings", side_effect=partial(report_savings, runs=root),
            ):
                result = Agent(DEFAULT_DB).ask("汇总 2022-08-02 到 2022-08-03 的节费并画图")
            report = result["tool_calls"][0]["output"]
            self.assertEqual(report["compared_days"], 1)
            self.assertEqual(report["joint_replay_over_limit_days"], int(bool(expected_exceeded)))
            self.assertAlmostEqual(report["net_savings"],
                                   limited["policies"]["battery_only"]["replay"]["cost"] - joint["replay"]["cost"])
            self.assertIn("历史回放估算", result["answer"])
            with Path(report["csv_path"]).open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(rows[0]["run_id"], Path(limited["run_directory"]).name)
            self.assertEqual(rows[1]["status"], "无已保存方案")


class SavingsTest(unittest.TestCase):
    def test_signed_savings_and_unavailable_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for day, original, optimized in ((2, 9.0, 7.0), (3, 7.0, 8.0), (4, None, 6.0)):
                plan = root / f"joint-{day}"
                plan.mkdir()
                write_json(plan / "result.json", {
                    "finished_at": f"2022-08-0{day}T15:00:00+00:00",
                    "scenario": {"target_date": f"2022-08-0{day}", "import_limit_kw": 6},
                    "policies": {
                        name: {"status": "Infeasible" if cost is None else "Feasible",
                               "replay": {"cost": cost, "peak_kw": 5.5},
                               "import_limit_exceeded_hours": {"replay": []}}
                        for name, cost in (("battery_only", original), ("joint", optimized))
                    },
                })
            summary = report_savings({"start_date": "2022-08-02", "end_date": "2022-08-04"}, runs=root)
            self.assertEqual(summary["net_savings"], 1.0)
            self.assertEqual(summary["dearer_days"], 1)
            self.assertEqual(summary["excluded_days"], [{"date": "2022-08-04", "reason": "基线无可行方案"}])
            html = Path(summary["html_path"]).read_text()
            self.assertIn('["2022-08-03", -1.0, 1.0]', html)
