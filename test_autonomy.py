"""Tests for PROJECT ULTRON — Autonomous Computer Intelligence Engine & Bridge."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import autonomy_engine
import laptop_bridge


class TestGuardianAndBridge(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._prev_db = os.environ.get("ULTRON_MEMORY_DB")
        self._prev_pw = os.environ.get("ULTRON_CLOUD_PASSWORD")
        os.environ["ULTRON_MEMORY_DB"] = str(Path(self._tmpdir.name) / "test_auto.db")
        os.environ["ULTRON_CLOUD_PASSWORD"] = "test-auto-pw"
        autonomy_engine.configure_autonomy_bridge(None, None)

        import cloud_server
        self.client = TestClient(cloud_server.app)
        lr = self.client.post("/api/login", json={"password": "test-auto-pw"})
        self.assertEqual(lr.status_code, 200)
        self.headers = {"Authorization": f"Bearer {lr.json()['token']}"}

    def tearDown(self):
        autonomy_engine.configure_autonomy_bridge(None, None)
        if self._prev_db is None:
            os.environ.pop("ULTRON_MEMORY_DB", None)
        else:
            os.environ["ULTRON_MEMORY_DB"] = self._prev_db
        if self._prev_pw is None:
            os.environ.pop("ULTRON_CLOUD_PASSWORD", None)
        else:
            os.environ["ULTRON_CLOUD_PASSWORD"] = self._prev_pw
        self._tmpdir.cleanup()

    def test_auth_required(self):
        r = self.client.get("/api/autonomy/status")
        self.assertEqual(r.status_code, 401)

    def test_guardian_modes_and_mandatory_high_risk_approval(self):
        # Observe blocks desktop writes
        autonomy_engine.update_settings(mode="observe")
        allowed, _, _ = autonomy_engine.evaluate_permission("desktop", "desktop_open", "low")
        self.assertFalse(allowed)

        # Assisted asks approval for medium risk
        autonomy_engine.update_settings(mode="assisted")
        allowed, needs_appr, _ = autonomy_engine.evaluate_permission("desktop", "desktop_type", "medium")
        self.assertTrue(allowed)
        self.assertTrue(needs_appr)

        # Autonomous STILL forces approval for high-risk sensitive tools
        autonomy_engine.update_settings(mode="autonomous")
        allowed, needs_appr, _ = autonomy_engine.evaluate_permission("files", "files_delete", "high")
        self.assertTrue(allowed)
        self.assertTrue(needs_appr)

    def test_offline_bridge_reports_503_honestly(self):
        r = self.client.get("/api/autonomy/system", headers=self.headers)
        self.assertEqual(r.status_code, 503)
        self.assertIn("offline", r.json()["detail"].lower())

    def test_replay_protection_blocks_duplicate_request_id(self):
        r1 = self.client.post("/api/autonomy/desktop", json={"op": "list_windows", "request_id": "dup_1"}, headers=self.headers)
        self.assertIn(r1.status_code, (200, 503))
        r2 = self.client.post("/api/autonomy/desktop", json={"op": "list_windows", "request_id": "dup_1"}, headers=self.headers)
        self.assertEqual(r2.status_code, 409)

    def test_bridge_safe_path_blocks_secrets_and_outside_dirs(self):
        with self.assertRaises(PermissionError):
            laptop_bridge._resolve_safe_path(os.path.join(os.path.expanduser("~"), ".ssh", "id_rsa"))
        with self.assertRaises(PermissionError):
            laptop_bridge._resolve_safe_path(os.path.join(os.path.expanduser("~"), "Documents", ".env"))
        with self.assertRaises(PermissionError):
            laptop_bridge._resolve_safe_path("C:\\Windows\\System32\\config")

    def test_bridge_device_info_telemetry_and_rpc_dedup(self):
        info = laptop_bridge._get_bridge_device_info()
        self.assertTrue(info["device_name"])
        self.assertIn("system", info["capabilities"])

        tel = laptop_bridge._system_telemetry()
        self.assertIn("cpu_percent", tel)
        self.assertIn("ram_percent", tel)

        r1 = laptop_bridge._handle_rpc_sync("list_windows", {}, req_id="rpc_test_dedup_1")
        self.assertIn("windows", r1)
        r2 = laptop_bridge._handle_rpc_sync("list_windows", {}, req_id="rpc_test_dedup_1")
        self.assertIn("error", r2)

    def test_task_lifecycle_and_emergency_stop(self):
        with patch("autonomy_engine._generate_plan", return_value=[{
            "index": 0, "description": "Type hello", "tool": "desktop_type",
            "category": "desktop", "risk": "medium", "args": {"text": "hi"}, "status": "pending", "output": ""
        }]):
            r = self.client.post("/api/autonomy/tasks", json={"goal": "type hi"}, headers=self.headers)
            self.assertEqual(r.status_code, 200)
            tid = r.json()["id"]

        rl = self.client.get("/api/autonomy/tasks", headers=self.headers)
        self.assertTrue(any(t["id"] == tid for t in rl.json()["tasks"]))

        rs = self.client.post("/api/autonomy/stop-all", headers=self.headers)
        self.assertEqual(rs.status_code, 200)
        self.assertTrue(rs.json()["emergency_stop"])

        ra = self.client.get("/api/autonomy/audit", headers=self.headers)
        self.assertGreaterEqual(len(ra.json()["audit"]), 1)


if __name__ == "__main__":
    unittest.main()
