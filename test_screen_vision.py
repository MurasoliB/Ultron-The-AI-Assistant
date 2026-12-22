"""
Unit tests for ULTRON's screen vision, window/activity awareness, and multimodal routing.
"""
import unittest
from unittest.mock import Mock, patch

import assistant
import brain
import commands
import screen_vision
from intent_router import Intent, classify_intent


class ScreenVisionTests(unittest.TestCase):
    def test_activity_classification_covers_core_workflows(self):
        self.assertEqual(
            screen_vision.classify_activity("Code.exe", "geminiService.js - Visual Studio Code"),
            "Coding / Development",
        )
        self.assertEqual(
            screen_vision.classify_activity("chrome.exe", "React Docs - Google Chrome"),
            "Web Dev / Research",
        )
        self.assertEqual(
            screen_vision.classify_activity("WindowsTerminal.exe", "PowerShell"),
            "Terminal / CLI",
        )
        self.assertEqual(
            screen_vision.classify_activity("chrome.exe", "CodeTantra - Test"),
            "Coding Exam / CodeTantra",
        )

    def test_should_attach_screen_triggers_appropriately(self):
        self.assertTrue(screen_vision.should_attach_screen("what is on my screen right now?"))
        self.assertTrue(screen_vision.should_attach_screen("what am I doing?"))
        self.assertTrue(screen_vision.should_attach_screen("look at my screen and fix this error"))
        self.assertTrue(screen_vision.should_attach_screen("explain this code"))
        self.assertTrue(screen_vision.should_attach_screen("what apps are open?"))

        self.assertFalse(screen_vision.should_attach_screen("set volume to 50"))
        self.assertFalse(screen_vision.should_attach_screen("take a screenshot"))
        self.assertFalse(screen_vision.should_attach_screen("who is Alan Turing"))

        # Watch mode forces attachment for general prompts while respecting OS screenshot exclusion
        self.assertTrue(screen_vision.should_attach_screen("tell me more", watch_enabled=True))
        self.assertFalse(screen_vision.should_attach_screen("take a screenshot", watch_enabled=True))

    def test_intent_router_does_not_misroute_screen_questions_as_open_app(self):
        for query in (
            "show me what is on my screen",
            "show me what I am doing",
            "look at my screen",
            "read my screen",
        ):
            result = classify_intent(query)
            self.assertEqual(result.intent, Intent.OTHER, msg=f"Misrouted: {query}")

    def test_screen_observer_skips_ultron_hud_and_builds_timeline(self):
        observer = screen_vision.ScreenObserver()
        hud = screen_vision.WindowInfo(
            hwnd=1,
            title="ULTRON Core",
            process_name="pythonw.exe",
            pid=100,
            rect=(10, 10, 150, 150),
            is_foreground=True,
        )
        vscode = screen_vision.WindowInfo(
            hwnd=2,
            title="geminiService.js - Visual Studio Code",
            process_name="Code.exe",
            pid=200,
            rect=(0, 0, 1920, 1080),
            is_foreground=False,
            region="full screen",
        )
        with patch.object(screen_vision, "get_visible_windows", return_value=(hud, [vscode])), \
             patch.object(screen_vision, "get_idle_seconds", return_value=2.0):
            ctx = observer.build_context_block(include_uia=False)

        self.assertIn("Code.exe", ctx)
        self.assertIn("geminiService.js - Visual Studio Code", ctx)
        self.assertIn("Coding / Development", ctx)
        self.assertNotIn("Active User App: pythonw.exe", ctx)

    def test_watch_mode_commands_toggle_state(self):
        observer = screen_vision.ScreenObserver()
        with patch.object(screen_vision, "screen_observer", observer):
            res_on = commands.handle_command("start watching my screen")
            self.assertTrue(observer.watch_enabled)
            self.assertIn("activated", res_on.lower())

            status = commands.handle_command("screen vision status")
            self.assertIn("Continuous Watch", status)

            res_off = commands.handle_command("stop watching my screen")
            self.assertFalse(observer.watch_enabled)
            self.assertIn("disabled", res_off.lower())

    def test_ask_ai_prioritizes_gemini_vision_with_ocr_fallback(self):
        mock_gemini = Mock()
        mock_gemini.models.generate_content.return_value.text = "You are editing geminiService.js in VS Code."
        mock_gemini.models.generate_content.return_value.candidates = []

        with patch.object(brain, "gemini_client", mock_gemini), \
             patch.object(brain, "GEMINI_MODELS", ["gemini-flash-lite-latest"]):
            reply = brain.ask_ai(
                "what am I doing on my screen?",
                provider="auto",
                context="Active User App: Code.exe",
                image_bytes=b"\xff\xd8\xff\xe0fakejpeg",
                image_mime="image/jpeg",
            )

        self.assertEqual(reply, "You are editing geminiService.js in VS Code.")
        payload = mock_gemini.models.generate_content.call_args.kwargs["contents"]
        self.assertIsInstance(payload, list)
        self.assertEqual(len(payload), 2)

    def test_ask_ai_falls_back_to_ocr_plus_groq_if_gemini_vision_fails(self):
        mock_gemini = Mock()
        mock_gemini.models.generate_content.side_effect = RuntimeError("Network offline")
        mock_groq = Mock()
        mock_choice = Mock()
        mock_choice.message.content = "I see a TypeError in terminal from OCR."
        mock_choice.finish_reason = "stop"
        mock_groq.chat.completions.create.return_value.choices = [mock_choice]

        with patch.object(brain, "gemini_client", mock_gemini), \
             patch.object(brain, "groq_client", mock_groq), \
             patch.object(brain, "GROQ_MODELS", ["test-groq"]), \
             patch.object(screen_vision, "extract_screen_text_ocr", return_value="TypeError: undefined"):
            reply = brain.ask_ai(
                "what error is on my screen?",
                provider="auto",
                image_bytes=b"fakebytes",
                image_mime="image/jpeg",
            )

        self.assertIn("TypeError", reply)
        messages = mock_groq.chat.completions.create.call_args.kwargs["messages"]
        self.assertTrue(any("TypeError: undefined" in m["content"] for m in messages))

    def test_assistant_attaches_screen_and_context_for_visual_queries(self):
        mock_observer = Mock()
        mock_observer.watch_enabled = False
        mock_observer.build_context_block.return_value = "[LIVE LAPTOP SCREEN & USER ACTIVITY]\nActive User App: Code.exe"

        with patch.object(assistant, "screen_observer", mock_observer), \
             patch.object(assistant, "capture_screen", return_value=(b"jpegdata", "image/jpeg", 1920, 1080)) as cap, \
             patch.object(assistant.tool_registry, "execute_native_command", return_value=None), \
             patch.object(assistant, "ask_ai", return_value="You are coding in VS Code.") as ask_ai_mock, \
             patch.object(assistant.tool_registry, "execute_response_action", side_effect=lambda x: x):
            reply = assistant.process_message("what am I doing on my screen?")

        self.assertEqual(reply, "You are coding in VS Code.")
        cap.assert_called_once()
        self.assertEqual(ask_ai_mock.call_args.kwargs["image_bytes"], b"jpegdata")
        self.assertEqual(ask_ai_mock.call_args.kwargs["image_mime"], "image/jpeg")
        self.assertIn("Active User App: Code.exe", ask_ai_mock.call_args.kwargs["context"])


if __name__ == "__main__":
    unittest.main()
