import json
import os
import sys
import types
import unittest
from unittest import mock

# Keep unit tests independent of installed boto3/botocore.
boto3 = types.ModuleType("boto3")
boto3.session = types.SimpleNamespace(Session=lambda: object())
sys.modules["boto3"] = boto3
botocore = types.ModuleType("botocore")
botocore_config = types.ModuleType("botocore.config")
botocore_config.Config = lambda **kwargs: object()
sys.modules["botocore"] = botocore
sys.modules["botocore.config"] = botocore_config

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lambda"))

import proxy


class Context:
    aws_request_id = "test-request-id"


def response_body(response):
    return json.loads(response["body"])


class ProxyTests(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {
            "MODEL_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123456789012:secret:test",
            "MODEL_ALLOWLIST": '["kimi-k3", "claude-sonnet-5-5"]',
            "SECRET_CACHE_TTL_SECONDS": "300",
            "PROVIDER": "kimi",
            "KIMI_BASE_URL": "https://api.moonshot.ai/v1",
        })
        self.env.start()
        proxy._SECRET_CACHE.clear()
        proxy.PROVIDER = "kimi"

    def tearDown(self):
        self.env.stop()
        proxy.PROVIDER = "anthropic"

    def _request(self, **overrides):
        payload = {
            "provider": "kimi",
            "model": "kimi-k3",
            "system": "You are a judge.",
            "messages": [{"role": "user", "content": "Grade this."}],
            "max_tokens": 512,
            "temperature": 0.2,
        }
        payload.update(overrides)
        return payload

    @mock.patch.object(proxy, "_api_key", return_value="secret-key")
    def test_kimi_request_shape(self, _key):
        url, body, headers = proxy._provider_request(self._request())
        payload = json.loads(body)
        self.assertEqual(url, "https://api.moonshot.ai/v1/chat/completions")
        self.assertEqual(headers["authorization"], "Bearer secret-key")
        self.assertEqual(payload["messages"][0], {"role": "system", "content": "You are a judge."})
        self.assertFalse(payload["stream"])
        self.assertEqual(payload["model"], "kimi-k3")
        self.assertEqual(payload["temperature"], 1)
        self.assertGreaterEqual(payload["max_tokens"], 1024)

    @mock.patch.object(proxy, "_api_key", return_value="secret-key")
    def test_kimi_normalization(self, _key):
        result = {
            "choices": [{"message": {"content": "{\"overall\": 4}"}, "finish_reason": "stop"}],
            "model": "kimi-k3",
            "usage": {"prompt_tokens": 11, "completion_tokens": 7},
        }
        normalized = proxy._normalize_response(result, "kimi-k3")
        self.assertEqual(normalized["content"], [{"type": "text", "text": "{\"overall\": 4}"}])
        self.assertEqual(normalized["usage"], {"input_tokens": 11, "output_tokens": 7})
        self.assertEqual(normalized["model"], "kimi-k3")

    @mock.patch.object(proxy, "_call_provider", return_value={
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "model": "kimi-k3",
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    })
    def test_handler_passes_valid_request(self, call):
        response = proxy.handler(self._request(), Context())
        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(response_body(response)["content"][0]["text"], "ok")
        call.assert_called_once()

    @mock.patch.object(proxy, "_call_provider")
    def test_rejects_unapproved_model(self, call):
        response = proxy.handler(self._request(model="unknown-model"), Context())
        self.assertEqual(response["statusCode"], 403)
        call.assert_not_called()

    @mock.patch.object(proxy, "_call_provider")
    def test_rejects_excessive_tokens(self, call):
        response = proxy.handler(self._request(max_tokens=4097), Context())
        self.assertEqual(response["statusCode"], 400)
        call.assert_not_called()

    @mock.patch.object(proxy, "_call_provider")
    def test_rejects_bad_message_shape(self, call):
        response = proxy.handler(self._request(messages=[{"role": "user"}]), Context())
        self.assertEqual(response["statusCode"], 400)
        call.assert_not_called()

    @mock.patch.object(proxy.urllib.request, "urlopen")
    @mock.patch.object(proxy, "_api_key", return_value="secret-key")
    def test_retries_timeout_then_succeeds(self, _key, urlopen):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "model": "kimi-k3",
        }).encode()
        urlopen.side_effect = [TimeoutError("timed out"), response]
        with mock.patch.dict(os.environ, {"PROVIDER_RETRY_ATTEMPTS": "2", "PROVIDER_TIMEOUT_SECONDS": "1"}):
            result = proxy._call_provider(self._request())
        self.assertEqual(result["choices"][0]["message"]["content"], "ok")
        self.assertEqual(urlopen.call_count, 2)

    @mock.patch.object(proxy.urllib.request, "urlopen")
    @mock.patch.object(proxy, "_api_key", return_value="secret-key")
    def test_does_not_retry_client_error(self, _key, urlopen):
        body = b'{"error":"bad request"}'
        urlopen.side_effect = proxy.urllib.error.HTTPError(
            "https://api.moonshot.ai/v1/chat/completions", 400, "Bad Request", {}, None
        )
        with mock.patch.dict(os.environ, {"PROVIDER_RETRY_ATTEMPTS": "2", "PROVIDER_TIMEOUT_SECONDS": "1"}):
            with self.assertRaisesRegex(RuntimeError, "provider returned HTTP 400"):
                proxy._call_provider(self._request())
        self.assertEqual(urlopen.call_count, 1)

    @mock.patch.object(proxy, "_api_key", return_value="secret-key")
    def test_rejects_nonpositive_retry_attempts(self, _key):
        with mock.patch.dict(os.environ, {"PROVIDER_RETRY_ATTEMPTS": "0"}):
            with self.assertRaisesRegex(RuntimeError, "must be at least 1"):
                proxy._call_provider(self._request())

    @mock.patch.object(proxy, "_call_provider", side_effect=RuntimeError("secret detail"))
    def test_does_not_leak_exception_detail(self, _call):
        response = proxy.handler(self._request(), Context())
        self.assertEqual(response["statusCode"], 502)
        self.assertNotIn("secret detail", json.dumps(response))

    @mock.patch.object(proxy, "_api_key", return_value="secret-key")
    def test_logs_provider_http_status_without_body(self, _key):
        import io
        import urllib.error

        body = io.BytesIO(b'{"error": "rate limited, key secret-key"}')
        err = urllib.error.HTTPError("https://x", 429, "Too Many Requests", {}, body)
        with mock.patch.object(proxy.urllib.request, "urlopen", side_effect=err), \
                self.assertLogs(proxy.log, level="ERROR") as logs:
            response = proxy.handler(self._request(), Context())
        self.assertEqual(response["statusCode"], 502)
        line = "\n".join(logs.output)
        self.assertIn("provider_status=429", line)
        self.assertIn("model=kimi-k3", line)
        self.assertNotIn("secret-key", line)
        self.assertNotIn("rate limited", line)


class AnthropicCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {
            "MODEL_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123456789012:secret:test",
            "MODEL_ALLOWLIST": '["claude-sonnet-5-5"]',
        })
        self.env.start()
        proxy._SECRET_CACHE.clear()
        proxy.PROVIDER = "anthropic"

    def tearDown(self):
        self.env.stop()
        proxy.PROVIDER = "anthropic"

    @mock.patch.object(proxy, "_api_key", return_value="secret-key")
    def test_anthropic_request_shape(self, _key):
        payload = {
            "model": "claude-sonnet-5-5",
            "system": "You are a judge.",
            "messages": [{"role": "user", "content": "Grade this."}],
            "max_tokens": 512,
            "temperature": 0.2,
        }
        url, body, headers = proxy._provider_request(payload)
        decoded = json.loads(body)
        self.assertEqual(url, "https://api.anthropic.com/v1/messages")
        self.assertEqual(headers["x-api-key"], "secret-key")
        self.assertEqual(decoded["system"][0]["text"], "You are a judge.")


if __name__ == "__main__":
    unittest.main()
