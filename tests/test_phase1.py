import io
import json
import os
import sqlite3
import stat
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from energy_dispatch.agent import Agent, TOOL_NAME, complete
from energy_dispatch.data import import_data, read_day, summarize_day
from energy_dispatch.model_config import configure_deepseek

SOURCE = Path("data/citylearn")


class ModelRequestTest(unittest.TestCase):
    def test_configured_key_works_without_shell_exports(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "energy_dispatch.model_config.DEEPSEEK_KEY_FILE", Path(directory) / "deepseek-api-key",
        ) as key_file, patch("energy_dispatch.model_config.getpass", return_value="saved-key"):
            configure_deepseek()
            self.assertEqual(stat.S_IMODE(key_file.stat().st_mode), 0o600)
            with patch.dict(os.environ, {}, clear=True), patch(
                "energy_dispatch.agent.urlopen", return_value=io.BytesIO(
                    b'{"choices":[{"message":{"content":"ok"}}]}'
                ),
            ) as transport:
                complete([])
            request = transport.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.deepseek.com/chat/completions")
            self.assertEqual(request.get_header("Authorization"), "Bearer saved-key")
            self.assertEqual(json.loads(request.data)["model"], "deepseek-flash")

            with patch.dict(os.environ, {
                "ENERGY_MODEL": "other-model", "ENERGY_MODEL_BASE_URL": "https://model.example/v1",
            }, clear=True), patch("energy_dispatch.agent.urlopen") as other:
                with self.assertRaisesRegex(ValueError, "API Key"):
                    complete([])
                other.assert_not_called()

    def test_deepseek_disables_thinking_for_tool_calls(self):
        with patch.dict(os.environ, {
            "ENERGY_MODEL": "deepseek-flash",
            "ENERGY_MODEL_API_KEY": "test-key",
            "ENERGY_MODEL_BASE_URL": "https://api.deepseek.com",
        }), patch("energy_dispatch.agent.urlopen", return_value=io.BytesIO(
            b'{"choices":[{"message":{"content":"ok"}}]}'
        )) as transport:
            complete([{"role": "user", "content": "2022-08-01"}])

        request = transport.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.deepseek.com/chat/completions")
        payload = json.loads(request.data)
        self.assertEqual(payload["model"], "deepseek-flash")
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertEqual(payload["tools"][0]["function"]["name"], TOOL_NAME)


@unittest.skipUnless((SOURCE / "schema.json").is_file(), "先取得 README 所列的四个数据文件")
class PhaseOneTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.database = Path(workspace.name) / "energy.sqlite3"
        import_data(SOURCE, self.database)

    def test_reimport_and_first_complete_day(self):
        self.assertEqual(import_data(SOURCE, self.database)["rows"], 8760)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*), COUNT(DISTINCT step_index), MIN(step_index), MAX(step_index) FROM hourly"
            ).fetchone(), (8760, 8760, 0, 8759))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO hourly SELECT * FROM hourly WHERE step_index = 0")
        day = summarize_day(self.database, "2022-08-01")
        self.assertEqual(day["step_index_range"], [1, 24])
        self.assertEqual(
            (day["load_kwh"], day["pv_kwh"], day["load_peak_kw"], day["grid_cost"]),
            (38.5862, 22.8431, 5.0085, 7.779084),
        )
        self.assertEqual(len(read_day(self.database, "2023-07-30")), 24)
        with self.assertRaisesRegex(ValueError, "完整回放日期范围"):
            read_day(self.database, "2023-07-31")

    def test_tool_request_clarification_and_sqlite_result(self):
        def reply(message):
            return io.BytesIO(json.dumps({"choices": [{"message": message}]}).encode())

        def tool_call(dates):
            return reply({"tool_calls": [{
                "id": "call_" + str(len(dates)), "type": "function",
                "function": {"name": TOOL_NAME, "arguments": json.dumps({"replay_dates": dates})},
            }]})

        responses = [
            reply({"content": "你指的是哪个回放日期？"}),
            tool_call(["2022-08-01"]),
            tool_call(["2022-08-01", "2022-08-02"]),
        ]
        agent = Agent(self.database)
        with patch.dict(os.environ, {
            "ENERGY_MODEL": "test-model",
            "ENERGY_MODEL_API_KEY": "test-key",
            "ENERGY_MODEL_BASE_URL": "https://model.example/v1",
        }), patch("energy_dispatch.agent.urlopen", side_effect=responses) as transport:
            ask_date = agent.ask("昨天用了多少电？")
            self.assertEqual(ask_date, {"answer": "你指的是哪个回放日期？", "tool_calls": []})
            first = agent.ask("首个完整回放日，顺便给我固定负荷的峰值")
            self.assertEqual(first["tool_calls"][0]["arguments"], {"replay_dates": ["2022-08-01"]})
            self.assertIn("38.5862 kWh", first["answer"])
            self.assertIn("5.0085 kW", first["answer"])
            self.assertIn("7.779084", first["answer"])
            comparison = agent.ask("和后一天比呢？")
            output = comparison["tool_calls"][0]["output"]
            self.assertEqual([day["replay_date"] for day in output["days"]], ["2022-08-01", "2022-08-02"])
            self.assertIn("second_minus_first", output)

            request = transport.call_args.args[0]
            self.assertEqual(request.full_url, "https://model.example/v1/chat/completions")
            payload = json.loads(request.data)
            self.assertNotIn("thinking", payload)
            self.assertEqual(payload["tools"][0]["function"]["name"], TOOL_NAME)
            prior_tool_result = next(msg for msg in payload["messages"] if msg["role"] == "tool")
            self.assertEqual(json.loads(prior_tool_result["content"])["days"][0]["grid_cost"], 7.779084)


if __name__ == "__main__":
    unittest.main()
