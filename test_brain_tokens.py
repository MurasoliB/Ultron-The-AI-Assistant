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
    @patch("brain.ask_nvidia", return_value="NVIDIA fallback")
    def test_auto_uses_nvidia_when_it_is_the_only_configured_provider(self, mock_ask_nvidia):
        self.assertEqual(ask_ai("hello"), "NVIDIA fallback")
        mock_ask_nvidia.assert_called_once_with("hello")

    @patch("brain.nvidia_api_key", None)
    def test_nvidia_requires_an_api_key(self):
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


if __name__ == "__main__":
    unittest.main()
