"""
Test token expansion and code request detection in brain.py.
"""
import unittest
from unittest.mock import patch, MagicMock
from brain import _is_code_request, ask_ai, ask_groq, ask_nvidia


class TestBrainTokens(unittest.TestCase):
    def test_is_code_request_detection(self):
        # Code generation prompts
        self.assertTrue(_is_code_request("generate a python script for scraping"))
        self.assertTrue(_is_code_request("write a calculator in c++"))
        self.assertTrue(_is_code_request("build a react todo app"))
        self.assertTrue(_is_code_request("create a flask backend with sqlite"))
        self.assertTrue(_is_code_request("solve binary search tree algorithm"))
        self.assertTrue(_is_code_request("write html css js portfolio"))
        self.assertTrue(_is_code_request("```print('hello')```"))
        self.assertTrue(_is_code_request("create a function to sort an array"))

        # General conversational prompts
        self.assertFalse(_is_code_request("what is the weather today"))
        self.assertFalse(_is_code_request("who was the 16th president of the united states"))
        self.assertFalse(_is_code_request("how are you doing"))

    @patch("brain.groq_client")
    def test_ask_groq_code_request_max_tokens(self, mock_client):
        mock_choice = MagicMock()
        mock_choice.message.content = "```python\ndef test():\n    return True\n```"
        mock_choice.finish_reason = "stop"
        mock_resp = MagicMock()
        mock_resp.choices = [mock_choice]
        mock_client.chat.completions.create.return_value = mock_resp

        res = ask_groq("write a python function to add two numbers")
        self.assertIn("def test()", res)

        # Check call arguments: max_tokens must be 16384 for code
        call_kwargs = mock_client.chat.completions.create.call_args[1]
        self.assertEqual(call_kwargs["max_tokens"], 16384)
        self.assertEqual(call_kwargs["temperature"], 0.2)

    @patch("brain.groq_client")
    def test_ask_groq_general_max_tokens(self, mock_client):
        mock_choice = MagicMock()
        mock_choice.message.content = "The weather is sunny."
        mock_choice.finish_reason = "stop"
        mock_resp = MagicMock()
        mock_resp.choices = [mock_choice]
        mock_client.chat.completions.create.return_value = mock_resp

        res = ask_groq("what is the weather today")
        self.assertEqual(res, "The weather is sunny.")

        call_kwargs = mock_client.chat.completions.create.call_args[1]
        self.assertEqual(call_kwargs["max_tokens"], 4096)

    @patch("brain.nvidia_api_key", "test-nvidia-key")
    @patch("brain.requests.post")
    def test_ask_nvidia_uses_configured_model_and_messages(self, mock_post):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "choices": [{
                "message": {"content": "NVIDIA response"},
                "finish_reason": "stop",
            }]
        }
        mock_post.return_value = response

        result = ask_nvidia(
            "Explain this code",
            history=[{"role": "user", "content": "Previous question"}],
            context="Relevant context",
        )

        self.assertEqual(result, "NVIDIA response")
        kwargs = mock_post.call_args.kwargs
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-nvidia-key")
        self.assertEqual(kwargs["json"]["model"], "qwen/qwen4-35b-a3b")
        self.assertEqual(kwargs["json"]["messages"][1]["content"], "Relevant conversation and memory context:\nRelevant context")
        response.raise_for_status.assert_called_once_with()

    @patch("brain.nvidia_api_key", "test-nvidia-key")
    @patch("brain.requests.post")
    def test_ask_nvidia_uses_selected_model(self, mock_post):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "choices": [{
                "message": {"content": "NVIDIA response"},
                "finish_reason": "stop",
            }]
        }
        mock_post.return_value = response

        ask_nvidia("hello", model="qwen/qwen4-35b-a3b")

        self.assertEqual(
            mock_post.call_args.kwargs["json"]["model"],
            "qwen/qwen4-35b-a3b",
        )

    @patch("brain.nvidia_api_key", "test-nvidia-key")
    @patch("brain.requests.post")
    def test_ask_nvidia_rejects_invalid_model_id(self, mock_post):
        with self.assertRaisesRegex(ValueError, "Invalid NVIDIA model ID"):
            ask_nvidia("hello", model="https://invalid.example/model")
        mock_post.assert_not_called()

    @patch("brain.nvidia_api_key", "test-nvidia-key")
    @patch("brain.groq_client", None)
    @patch("brain.gemini_client", None)
    @patch("brain._get_provider_keys", side_effect=lambda p: ["test-nvidia-key"] if p == "nvidia" else [])
    @patch("brain.ask_nvidia", return_value="NVIDIA fallback")
    def test_auto_uses_nvidia_when_it_is_the_only_configured_provider(self, mock_ask_nvidia, _mock_keys):
        self.assertEqual(ask_ai("hello"), "NVIDIA fallback")
        mock_ask_nvidia.assert_called_once_with("hello")

    @patch("brain.nvidia_api_key", None)
    @patch("brain._get_provider_keys", return_value=[])
    def test_nvidia_requires_an_api_key(self, _mock_keys):
        with self.assertRaisesRegex(ValueError, "NVIDIA_API_KEY"):
            ask_nvidia("hello")

    def test_nvidia_provider_rejects_image_input(self):
        with self.assertRaisesRegex(ValueError, "text-only"):
            ask_ai("describe this", provider="nvidia", image_bytes=b"image")

    @patch("brain.nvidia_api_key", "test-nvidia-key")
    @patch("brain.ask_nvidia", return_value="NVIDIA response")
    def test_explicit_nvidia_provider_passes_selected_model(self, mock_ask_nvidia):
        result = ask_ai(
            "hello",
            provider="nvidia",
            nvidia_model="qwen/qwen4-35b-a3b",
        )

        self.assertEqual(result, "NVIDIA response")
        mock_ask_nvidia.assert_called_once_with(
            "hello",
            history=None,
            context="",
            model="qwen/qwen4-35b-a3b",
        )

    @patch("brain._get_provider_keys", return_value=["key-1", "key-2"])
    @patch("brain.requests.post")
    def test_ask_nvidia_rotates_keys_on_429(self, mock_post, _mock_keys):
        err_resp = MagicMock()
        err_resp.status_code = 429
        err_resp.json.return_value = {"detail": "Rate limit exceeded"}
        import requests as _req
        err_resp.raise_for_status.side_effect = _req.HTTPError("429 Too Many Requests")

        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.json.return_value = {
            "choices": [{"message": {"content": "Recovered via key-2"}, "finish_reason": "stop"}]
        }
        mock_post.side_effect = [err_resp, ok_resp]

        result = ask_nvidia("hello")
        self.assertEqual(result, "Recovered via key-2")
        self.assertEqual(mock_post.call_args_list[0].kwargs["headers"]["Authorization"], "Bearer key-1")
        self.assertEqual(mock_post.call_args_list[1].kwargs["headers"]["Authorization"], "Bearer key-2")

    @patch("brain._provider_available", side_effect=lambda p: p in ("nvidia", "groq"))
    @patch("brain.ask_nvidia", side_effect=RuntimeError("NVIDIA timeout"))
    @patch("brain.ask_groq", return_value="Groq fallback answer")
    def test_ask_ai_falls_back_when_nvidia_fails(self, mock_groq, mock_nvidia, _mock_avail):
        res = ask_ai("hello", provider="nvidia")
        self.assertEqual(res, "Groq fallback answer")
        mock_nvidia.assert_called_once()
        mock_groq.assert_called_once()

    @patch("brain._generate_image_gemini", side_effect=RuntimeError("Gemini quota"))
    @patch("brain._generate_image_nvidia", side_effect=RuntimeError("No NVIDIA key"))
    @patch("brain._generate_image_hf", side_effect=RuntimeError("HF 503"))
    @patch("brain._generate_image_pollinations", return_value=(b"PNGDATA", "image/jpeg"))
    def test_generate_image_falls_back_to_pollinations(self, mock_poll, _hf, _nv, _gem):
        from brain import generate_image
        img, mime, used = generate_image("a red dragon")
        self.assertEqual(img, b"PNGDATA")
        self.assertEqual(mime, "image/jpeg")
        self.assertEqual(used, "pollinations")
        mock_poll.assert_called_once()

    @patch("brain._edge_tts_async", return_value=b"ID3FAKEMPEG")
    def test_generate_audio_b64_uses_edge_tts(self, _mock_edge):
        import base64
        from brain import generate_audio_b64
        b64, mime = generate_audio_b64("System online")
        self.assertEqual(mime, "audio/mpeg")
        self.assertEqual(base64.b64decode(b64), b"ID3FAKEMPEG")

    def test_system_prompt_anti_sycophancy_and_truth_first(self):
        import config
        prompt_lower = config.SYSTEM_PROMPT.lower()
        self.assertIn("truth-first", prompt_lower)
        self.assertIn("false premises", prompt_lower)
        self.assertIn("mislabeled images", prompt_lower)

    @patch("brain.GEMINI_MODELS", ["gemini-test"])
    def test_ask_gemini_visual_truth_injection_on_image(self):
        from brain import _run_gemini_with_client
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.text = "That is Captain America, not Iron Man."
        mock_resp.candidates = []
        mock_client.models.generate_content.return_value = mock_resp

        res = _run_gemini_with_client(
            mock_client,
            "Is this Iron Man?",
            image_bytes=b"fake-image-bytes",
            image_mime="image/jpeg",
        )
        self.assertIn("Captain America", res)
        contents = mock_client.models.generate_content.call_args.kwargs["contents"]
        prompt_sent = contents[1]
        self.assertIn("VISUAL-TRUTH DIRECTIVE", prompt_sent)
        self.assertIn("Never blindly accept or play along with a conflicting user label", prompt_sent)

    @patch("brain.requests.get", side_effect=RuntimeError("Network down"))
    def test_quick_web_research_graceful_fallback(self, _mock_get):
        from brain import _quick_web_research, _should_web_research
        self.assertFalse(_should_web_research("hello"))
        self.assertFalse(_should_web_research("open chrome"))
        self.assertTrue(_should_web_research("who invented the transistor?"))
        with patch.dict("sys.modules", {"ddgs": None, "duckduckgo_search": None}):
            res = _quick_web_research("who invented the transistor?", timeout=1.0)
        self.assertEqual(res, "")


if __name__ == "__main__":
    unittest.main()
