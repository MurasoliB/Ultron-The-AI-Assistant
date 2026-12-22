"""
Unit and API tests for ULTRON Cloud Server, Web HUD, Auth Gate, and WebSocket Bridge.
"""
import base64
import json
import os
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import actions
import cloud_server
from tool_registry import ToolRegistry


class CloudServerTests(unittest.TestCase):
    def setUp(self):
        self._client_cm = TestClient(cloud_server.app)
        self.client = self._client_cm.__enter__()

    def tearDown(self):
        self._client_cm.__exit__(None, None, None)

    def test_hud_homepage_and_health_open_without_password(self):
        with patch.dict(os.environ, {"ULTRON_CLOUD_PASSWORD": ""}, clear=False):
            res = self.client.get("/")
            self.assertEqual(res.status_code, 200)
            self.assertIn("ULTRON // Neural Intelligence", res.text)
            self.assertIn("Voice Studio", res.text)
            self.assertIn("Cerebro Memory", res.text)
            self.assertIn("Share Screen", res.text)

            health = self.client.get("/health").json()
            self.assertEqual(health["status"], "online")
            self.assertFalse(health["auth_required"])
            self.assertIn("memory_count", health)

    def test_cerebro_semantic_memory_crud_and_recall(self):
        import tempfile
        from pathlib import Path
        from cloud_memory import CerebroMemory

        with tempfile.TemporaryDirectory() as tmp:
            mem = CerebroMemory(Path(tmp) / "test_cerebro.db")
            mem.add("Murasoli prefers concise dark UI responses", category="preference")
            mem.add("Portfolio website uses React and Gemini API", category="project")
            hits = mem.recall("React Gemini portfolio", top_k=2)
            self.assertTrue(hits)
            self.assertIn("Portfolio website", hits[0]["content"])
            self.assertEqual(mem.count(), 2)
            self.assertTrue(mem.delete(hits[0]["id"]))
            self.assertEqual(mem.count(), 1)

    def test_persistent_chat_history_endpoints_and_reload(self):
        import tempfile
        from pathlib import Path
        from cloud_memory import CerebroMemory

        with tempfile.TemporaryDirectory() as tmp:
            temp_mem = CerebroMemory(Path(tmp) / "hist.db")
            temp_mem.append_chat_message("user", "Open YouTube")
            temp_mem.append_chat_message("assistant", "Opening YouTube.")

            with patch.dict(os.environ, {"ULTRON_CLOUD_PASSWORD": ""}, clear=False), \
                 patch.object(cloud_server, "cerebro", temp_mem):
                res = self.client.get("/api/history")
                self.assertEqual(res.status_code, 200)
                self.assertEqual(res.json()["count"], 2)
                self.assertEqual(res.json()["items"][0]["content"], "Open YouTube")

                clr = self.client.post("/api/history/clear")
                self.assertEqual(clr.status_code, 200)
                self.assertEqual(self.client.get("/api/history").json()["count"], 0)

    def test_password_gate_protects_endpoints_and_login_unlocks(self):
        with patch.dict(os.environ, {"ULTRON_CLOUD_PASSWORD": "secret-pass"}, clear=False):
            blocked = self.client.post("/api/chat", json={"message": "hello"})
            self.assertEqual(blocked.status_code, 401)

            bad_login = self.client.post("/api/login", json={"password": "wrong"})
            self.assertEqual(bad_login.status_code, 401)

            good_login = self.client.post("/api/login", json={"password": "secret-pass"})
            self.assertEqual(good_login.status_code, 200)
            token = good_login.json()["token"]
            self.assertTrue(token.startswith("ultron1."))

            with patch.object(cloud_server.assistant, "process_message", return_value="Cloud ready."), \
                 patch.object(cloud_server, "synthesize_cloud_tts_b64", AsyncMock(return_value="ZmFrZW1wMw==")):
                ok_res = self.client.post(
                    "/api/chat",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"message": "status", "speak": True},
                )
            self.assertEqual(ok_res.status_code, 200)
            self.assertEqual(ok_res.json()["reply"], "Cloud ready.")
            self.assertEqual(ok_res.json()["audio_b64"], "ZmFrZW1wMw==")

    def test_chat_passes_browser_shared_image_to_assistant(self):
        raw_img = b"\xff\xd8\xff\xe0screenbytes"
        img_b64 = base64.b64encode(raw_img).decode("ascii")
        with patch.dict(os.environ, {"ULTRON_CLOUD_PASSWORD": ""}, clear=False), \
             patch.object(cloud_server.assistant, "process_message", return_value="I see VS Code.") as proc_mock, \
             patch.object(cloud_server, "synthesize_cloud_tts_b64", AsyncMock(return_value=None)):
            res = self.client.post(
                "/api/chat",
                json={
                    "message": "what is on my screen?",
                    "provider": "gemini",
                    "image_b64": img_b64,
                    "image_mime": "image/jpeg",
                    "speak": False,
                },
            )

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["reply"], "I see VS Code.")
        proc_mock.assert_called_once_with(
            "what is on my screen?",
            "gemini",
            raw_img,
            "image/jpeg",
        )

    def test_chat_passes_selected_nvidia_model_to_assistant(self):
        selected_model = "qwen/qwen4-35b-a3b"
        with patch.dict(os.environ, {"ULTRON_CLOUD_PASSWORD": ""}, clear=False), \
             patch.object(cloud_server.assistant, "process_message", return_value="NVIDIA ready.") as proc_mock, \
             patch.object(cloud_server, "synthesize_cloud_tts_b64", AsyncMock(return_value=None)):
            res = self.client.post(
                "/api/chat",
                json={
                    "message": "hello",
                    "provider": "nvidia",
                    "nvidia_model": selected_model,
                    "speak": False,
                },
            )

        self.assertEqual(res.status_code, 200)
        proc_mock.assert_called_once_with(
            "hello",
            "nvidia",
            None,
            "image/jpeg",
            nvidia_model=selected_model,
        )

    def test_voice_upload_transcribes_and_returns_cloud_audio(self):
        with patch.dict(os.environ, {"ULTRON_CLOUD_PASSWORD": ""}, clear=False), \
             patch.object(cloud_server, "_transcribe_audio_bytes", return_value="what am I doing"), \
             patch.object(cloud_server.assistant, "process_message", return_value="Coding in cloud mode."), \
             patch.object(cloud_server, "synthesize_cloud_tts_b64", AsyncMock(return_value="YXVkaW8=")):
            res = self.client.post(
                "/api/voice",
                files={"audio": ("mic.webm", b"fake-audio-data", "audio/webm")},
                data={"provider": "auto", "speak": "true"},
            )

        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["transcript"], "what am I doing")
        self.assertEqual(data["reply"], "Coding in cloud mode.")
        self.assertEqual(data["audio_b64"], "YXVkaW8=")

    def test_cloud_mode_action_uses_remote_bridge_handler(self):
        with patch.dict(os.environ, {"ULTRON_CLOUD_MODE": "1"}, clear=False):
            actions.set_remote_action_handler(lambda act, tgt, ext: f"Remote executed {act}:{tgt}")
            try:
                out = actions.execute_action("open_app", "vscode")
            finally:
                actions.set_remote_action_handler(None)

        self.assertEqual(out, "Remote executed open_app:vscode")

    def test_cloud_mode_action_without_bridge_gives_clear_guidance(self):
        with patch.dict(os.environ, {"ULTRON_CLOUD_MODE": "1"}, clear=False):
            actions.set_remote_action_handler(None)
            out = actions.execute_action("open_app", "notepad")
            web_out = actions.execute_action("web_search", "python fastapi")

        self.assertIn("Laptop Bridge", out)
        self.assertIn("https://www.google.com/search?q=python+fastapi", web_out)

    def test_cloud_mode_native_command_delegates_to_remote_bridge(self):
        registry = ToolRegistry()
        registry.set_remote_command_handler(lambda cmd, ctx: f"Bridge ran: {cmd}")
        with patch.dict(os.environ, {"ULTRON_CLOUD_MODE": "1"}, clear=False):
            out = registry.execute_native_command("open downloads")
        self.assertEqual(out, "Bridge ran: open downloads")

    def test_noise_hallucination_filter_blocks_phantom_thank_you(self):
        self.assertTrue(cloud_server._is_noise_hallucination("Thank you."))
        self.assertTrue(cloud_server._is_noise_hallucination("Thanks for watching!"))
        self.assertTrue(cloud_server._is_noise_hallucination("[SILENCE]"))
        self.assertTrue(cloud_server._is_noise_hallucination("..."))
        self.assertFalse(cloud_server._is_noise_hallucination("Close the aeroplane tab"))

    def test_close_tab_action_is_registered(self):
        registry = ToolRegistry()
        registry.set_remote_command_handler(None)
        with patch.dict(os.environ, {"ULTRON_CLOUD_MODE": "1"}, clear=False), \
             patch("tool_registry.execute_action", return_value="Closed browser tab: Aeroplane") as mock_exec:
            res = registry.execute_response_action("[[ACTION:close_tab:aeroplane]]")
        self.assertIn("Closed browser tab: Aeroplane", res)
        mock_exec.assert_called_once_with("close_tab", "aeroplane")

    def test_ghost_pilot_mouse_and_keyboard_actions_registered(self):
        registry = ToolRegistry()
        registry.set_remote_command_handler(None)
        with patch.dict(os.environ, {"ULTRON_CLOUD_MODE": "1"}, clear=False), \
             patch("tool_registry.execute_action", side_effect=[
                 "Moved mouse cursor to (960, 540).",
                 "Clicked at (500, 300).",
                 "Scrolled down (5).",
                 "Typed text (5 characters).",
             ]) as mock_exec:
            res = registry.execute_response_action(
                "[[ACTION:mouse_move:500,500]] "
                "[[ACTION:mouse_click:260,278]] "
                "[[ACTION:scroll:down|5]] "
                "[[ACTION:type_text:hello]]"
            )
        self.assertIn("Moved mouse cursor", res)
        self.assertIn("Clicked at", res)
        self.assertIn("Scrolled down", res)
        self.assertIn("Typed text", res)
        self.assertEqual(mock_exec.call_count, 4)

    def test_bridge_websocket_rejects_bad_token_and_accepts_valid_token(self):
        with patch.dict(os.environ, {"ULTRON_BRIDGE_TOKEN": "bridge-xyz"}, clear=False):
            with self.assertRaises(Exception):
                with self.client.websocket_connect("/ws/bridge?token=wrong"):
                    pass

            with self.client.websocket_connect("/ws/bridge?token=bridge-xyz") as ws:
                ws.send_text(json.dumps({"type": "heartbeat", "context": "Active: Code.exe"}))
                health = self.client.get("/health").json()
                self.assertTrue(health["bridge_connected"])

    def test_generate_image_endpoint_and_chat_intent(self):
        with patch.dict(os.environ, {"ULTRON_CLOUD_PASSWORD": ""}, clear=False), \
             patch("brain.generate_image", return_value=(b"FAKEIMG", "image/png", "pollinations")), \
             patch("assistant.generate_image", return_value=(b"FAKEIMG", "image/png", "pollinations")), \
             patch.object(cloud_server, "synthesize_cloud_tts_b64", AsyncMock(return_value=None)):
            ep = self.client.post("/api/generate-image", json={"prompt": "cyberpunk city"})
            self.assertEqual(ep.status_code, 200)
            ep_json = ep.json()
            self.assertEqual(ep_json["generated_image_mime"], "image/png")
            self.assertEqual(base64.b64decode(ep_json["generated_image_b64"]), b"FAKEIMG")

            chat = self.client.post(
                "/api/chat",
                json={"message": "generate an image of a cyberpunk city", "speak": False},
            )
            self.assertEqual(chat.status_code, 200)
            chat_json = chat.json()
            self.assertEqual(chat_json["generated_image_mime"], "image/png")
            self.assertEqual(base64.b64decode(chat_json["generated_image_b64"]), b"FAKEIMG")

    def test_generate_audio_endpoint_and_chat_intent(self):
        with patch.dict(os.environ, {"ULTRON_CLOUD_PASSWORD": ""}, clear=False), \
             patch.object(cloud_server, "synthesize_cloud_tts_b64", AsyncMock(return_value="RkFLRU1Q")), \
             patch("assistant.generate_audio_b64", return_value=("RkFLRU1Q", "audio/mpeg")):
            ep = self.client.post("/api/generate-audio", json={"text": "System online"})
            self.assertEqual(ep.status_code, 200)
            ep_json = ep.json()
            self.assertEqual(ep_json["generated_audio_b64"], "RkFLRU1Q")
            self.assertEqual(ep_json["generated_audio_mime"], "audio/mpeg")
            self.assertEqual(ep_json["generated_audio_filename"], "ultron_audio.mp3")

            chat = self.client.post(
                "/api/chat",
                json={"message": "generate an audio file saying System online", "speak": False},
            )
            self.assertEqual(chat.status_code, 200)
            chat_json = chat.json()
            self.assertEqual(chat_json["generated_audio_b64"], "RkFLRU1Q")
            self.assertEqual(chat_json["generated_audio_mime"], "audio/mpeg")
            self.assertEqual(chat_json["generated_audio_filename"], "ultron_audio.mp3")


if __name__ == "__main__":
    unittest.main()
