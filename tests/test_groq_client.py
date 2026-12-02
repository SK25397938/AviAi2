import json
import unittest
from unittest.mock import Mock, patch

from app.intelligence.mistral import client as groq_client


class GroqClientTests(unittest.TestCase):
    @patch.object(groq_client, "_request_model")
    def test_primary_failure_uses_configured_fallback(self, request_model):
        request_model.side_effect = [None, json.dumps({"choice": "NONE", "reason": "safe"})]
        with patch.object(groq_client, "client", object()), \
             patch.object(groq_client, "MODEL", "primary"), \
             patch.object(groq_client, "FALLBACK_MODEL", "fallback"):
            result = groq_client.generate("prompt")
        self.assertEqual(json.loads(result)["choice"], "NONE")
        self.assertEqual([call.args[0] for call in request_model.call_args_list], ["primary", "fallback"])

    @patch.object(groq_client.requests, "post")
    def test_openai_compatible_response_is_parsed(self, post):
        post.return_value = Mock(status_code=200, headers={}, json=lambda: {
            "choices": [{"message": {"content": '{"choice":"A","reason":"clear"}'}}]
        })
        with patch.object(groq_client, "API_KEY", "test-key"):
            result = groq_client._request_model("openai/gpt-oss-120b", "prompt")
        self.assertEqual(json.loads(result)["choice"], "A")
        self.assertTrue(post.call_args.args[0].endswith("/chat/completions"))

    @patch.object(groq_client.time, "sleep")
    @patch.object(groq_client.requests, "post")
    def test_rate_limit_respects_retry_after(self, post, sleep):
        limited = Mock(status_code=429, headers={"Retry-After": "0"})
        limited.raise_for_status.side_effect = Exception("429")
        post.return_value = limited
        with patch.object(groq_client, "API_KEY", "test-key"), \
             patch.object(groq_client, "MAX_RETRIES", 1):
            self.assertIsNone(groq_client._request_model("primary", "prompt"))
        sleep.assert_called_once_with(0.0)


if __name__ == "__main__":
    unittest.main()
