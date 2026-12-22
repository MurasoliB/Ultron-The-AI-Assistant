"""
Unit tests for ULTRON's autonomous cloud suite (ultron_modules.py & telegram_bot.py).
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ultron_modules import UltronSuite


class UltronModulesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.suite = UltronSuite(db_path=Path(self._tmp.name) / "test_suite.db")

    def tearDown(self):
        self._tmp.cleanup()

    def test_reminders_and_proactive_insights(self):
        item = self.suite.add_reminder("Push final commit", minutes=10)
        self.assertEqual(item["text"], "Push final commit")
        items = self.suite.list_reminders()
        self.assertEqual(len(items), 1)
        insights = self.suite.get_proactive_insights("Active Window: Code.exe")
        self.assertEqual(insights["workflow"], "CODING")
        self.assertEqual(insights["active_reminders"], 1)
        self.assertTrue(self.suite.complete_reminder(item["id"]))
        self.assertEqual(len(self.suite.list_reminders()), 0)

    def test_macros_seeded_and_custom_run(self):
        macros = self.suite.list_macros()
        self.assertTrue(any(m["name"] == "morning_briefing" for m in macros))
        self.suite.save_macro("custom_check", ["list reminders"], "check tasks")
        out = self.suite.handle_command("run macro custom_check")
        self.assertIn("MACRO: custom_check", out)

    def test_plugin_ast_validator(self):
        ok = self.suite.validate_plugin_code("def hello():\n    return 'hi'\n")
        self.assertTrue(ok["valid"])
        self.assertIn("hello", ok["functions"])
        bad = self.suite.validate_plugin_code("def broken(:\n")
        self.assertFalse(bad["valid"])

    def test_weather_parsing_with_mock(self):
        fake_resp = Mock()
        fake_resp.json.return_value = {
            "nearest_area": [{"areaName": [{"value": "Chennai"}]}],
            "current_condition": [{
                "temp_C": "30",
                "FeelsLikeC": "33",
                "humidity": "65",
                "windspeedKmph": "12",
                "weatherDesc": [{"value": "Clear"}],
            }],
        }
        fake_resp.raise_for_status.return_value = None
        with patch("ultron_modules.requests.get", return_value=fake_resp):
            out = self.suite.handle_command("weather in Chennai")
        self.assertIn("Chennai", out)
        self.assertIn("30°C", out)

    def test_drone_swarm_runs_parallel_and_synthesizes(self):
        with patch("brain.ask_ai", side_effect=["Arch", "Risks", "Steps", "Final Briefing"]):
            res = self.suite.run_drone_swarm("AI cloud assistant")
        self.assertEqual(len(res["drones"]), 3)
        self.assertEqual(res["synthesis"], "Final Briefing")

    def test_watchtower_audit_with_mock(self):
        fake_resp = Mock()
        fake_resp.status_code = 200
        fake_resp.headers = {"Strict-Transport-Security": "max-age=31536000"}
        with patch("ultron_modules.requests.get", return_value=fake_resp), \
             patch("ultron_modules.socket.gethostbyname", return_value="127.0.0.1"):
            audit = self.suite.audit_url("http://example.com")
        self.assertTrue(audit["ok"])
        self.assertEqual(audit["security_headers"]["strict-transport-security"], "present")
        self.assertEqual(audit["security_headers"]["x-frame-options"], "missing")


if __name__ == "__main__":
    unittest.main()
