"""Tests for ULTRON Study Lab RAG + IDE Extensions/MCP/Rules."""

import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import study_engine


class TestStudyLabAndIDE(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._prev_db = os.environ.get("ULTRON_MEMORY_DB")
        self._prev_pw = os.environ.get("ULTRON_CLOUD_PASSWORD")
        os.environ["ULTRON_MEMORY_DB"] = str(Path(self._tmpdir.name) / "test.db")
        os.environ["ULTRON_CLOUD_PASSWORD"] = "test-pass"

        import cloud_server
        self.client = TestClient(cloud_server.app)
        lr = self.client.post("/api/login", json={"password": "test-pass"})
        self.assertEqual(lr.status_code, 200)
        self.headers = {"Authorization": f"Bearer {lr.json()['token']}"}

    def tearDown(self):
        if self._prev_db is None:
            os.environ.pop("ULTRON_MEMORY_DB", None)
        else:
            os.environ["ULTRON_MEMORY_DB"] = self._prev_db
        if self._prev_pw is None:
            os.environ.pop("ULTRON_CLOUD_PASSWORD", None)
        else:
            os.environ["ULTRON_CLOUD_PASSWORD"] = self._prev_pw
        self._tmpdir.cleanup()

    def test_sm2_scheduler(self):
        ease, interval, reps = study_engine.sm2_next(2.5, 0, 0, "good")
        self.assertEqual((interval, reps), (1, 1))
        ease2, interval2, reps2 = study_engine.sm2_next(ease, interval, reps, "good")
        self.assertEqual((interval2, reps2), (6, 2))
        ease3, interval3, reps3 = study_engine.sm2_next(ease2, interval2, reps2, "again")
        self.assertEqual((interval3, reps3), (1, 0))
        self.assertLess(ease3, ease2)

    def test_study_upload_dedup_list_delete(self):
        r1 = self.client.post(
            "/api/study/upload",
            files={"file": ("os_notes.txt", b"Deadlock requires mutual exclusion, hold and wait, no preemption, circular wait.", "text/plain")},
            headers=self.headers,
        )
        self.assertEqual(r1.status_code, 200)
        self.assertFalse(r1.json()["duplicate"])
        sid = r1.json()["source"]["id"]

        r2 = self.client.post(
            "/api/study/upload",
            files={"file": ("os_notes.txt", b"Deadlock requires mutual exclusion, hold and wait, no preemption, circular wait.", "text/plain")},
            headers=self.headers,
        )
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.json()["duplicate"])

        rl = self.client.get("/api/study/sources", headers=self.headers)
        self.assertEqual(len(rl.json()["sources"]), 1)

        rd = self.client.delete(f"/api/study/sources/{sid}", headers=self.headers)
        self.assertEqual(rd.status_code, 200)
        self.assertTrue(rd.json()["deleted"])

    def test_ide_extensions_rules_and_mcp(self):
        re1 = self.client.post("/api/ide/extensions", json={"extensions": {"mcp_bridge": True, "prettier": False}}, headers=self.headers)
        self.assertEqual(re1.status_code, 200)
        re2 = self.client.get("/api/ide/extensions", headers=self.headers)
        self.assertEqual(re2.json()["extensions"]["mcp_bridge"], True)
        self.assertEqual(re2.json()["extensions"]["prettier"], False)

        # SSRF blocked on local MCP URL
        rm_bad = self.client.post("/api/ide/mcp", json={"name": "local", "url": "http://127.0.0.1:9000/mcp"}, headers=self.headers)
        self.assertEqual(rm_bad.status_code, 400)

        # Valid public MCP server saved & deleted
        rm_ok = self.client.post("/api/ide/mcp", json={"name": "docs", "url": "https://example.com/mcp"}, headers=self.headers)
        self.assertEqual(rm_ok.status_code, 200)
        rm_list = self.client.get("/api/ide/mcp", headers=self.headers)
        self.assertEqual(len(rm_list.json()["servers"]), 1)
        rm_del = self.client.delete("/api/ide/mcp/docs", headers=self.headers)
        self.assertTrue(rm_del.json()["deleted"])

        # Antigravity agent rules
        rr1 = self.client.post("/api/ide/rules", json={"content": "Use strict typing and clean docstrings."}, headers=self.headers)
        self.assertEqual(rr1.status_code, 200)
        rr2 = self.client.get("/api/ide/rules", headers=self.headers)
        self.assertIn("strict typing", rr2.json()["content"])


if __name__ == "__main__":
    unittest.main()
