import json
import os
import sys
import types
import unittest
from unittest import mock

# Keep unit tests independent of installed boto3/botocore.
boto3 = types.ModuleType("boto3")
boto3.session = types.SimpleNamespace(Session=lambda: object())
botocore = types.ModuleType("botocore")
botocore_config = types.ModuleType("botocore.config")
botocore_config.Config = lambda **kwargs: object()
sys.modules.setdefault("boto3", boto3)
sys.modules.setdefault("botocore", botocore)
sys.modules.setdefault("botocore.config", botocore_config)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lambda"))
import proxy  # noqa: E402


class Context:
    invoked_function_arn = "arn:aws:lambda:us-east-1:123456789012:function:judgebot-proxy"


@mock.patch.dict(os.environ, {
    "MODEL_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123456789012:secret:model-abc",
    "MODEL_ALLOWLIST": '["claude-haiku-5-5", "claude-sonnet-5-5"]',
    "PROVIDER_TIMEOUT_SECONDS": "30",
})
class ProxyTests(unittest.TestCase):
    def setUp(self):
        proxy._SECRET_CACHE.clear()
        proxy._CLIENTS.clear()
        self.secret = mock.patch.object(proxy, "_api_key", return_value="sk-ant-secret")
        self.secret.start()
        self.addCleanup(self.secret.stop)

    def _request(self, **overrides):
        payload = {
            "provider": "anthropic",
            "model": "claude-haiku-5-5",
            "system": "You are helpful.",
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 128,
            "temperature": 0.2,
        }
        payload.update(overrides)
        return {"body": json.dumps(payload)}

    def test_valid_request_returns_provider_response(self):
        response = {
            "model": "claude-haiku-5-5",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 3, "output_tokens": 1},
        }
        with mock.patch.object(proxy, "_call_provider", return_value=response) as call:
            result = proxy.handler(self._request(), Context())
        self.assertEqual(result["statusCode"], 200)
        self.assertEqual(json.loads(result["body"]), response)
        call.assert_called_once()

    def test_rejects_unapproved_model(self):
        result = proxy.handler(
            self._request(model="evil-exfiltration-model"), Context()
        )
        self.assertEqual(result["statusCode"], 403)
        self.assertEqual(json.loads(result["body"])["error"], "permission_denied")

    def test_rejects_bad_message_shape(self):
        result = proxy.handler(
            self._request(messages=[{"role": "system", "content": "x"}]), Context()
        )
        self.assertEqual(result["statusCode"], 400)

    def test_rejects_excessive_tokens(self):
        result = proxy.handler(self._request(max_tokens=999999), Context())
        self.assertEqual(result["statusCode"], 400)

    def test_does_not_leak_exception_detail(self):
        with mock.patch.object(
            proxy,
            "_call_provider",
            side_effect=RuntimeError("provider key sk-ant-secret broke"),
        ):
            result = proxy.handler(self._request(), Context())
        self.assertEqual(result["statusCode"], 502)
        self.assertNotIn("sk-ant-secret", result["body"])

    def test_decodes_direct_invoke_event(self):
        payload = json.loads(self._request()["body"])
        with mock.patch.object(proxy, "_call_provider", return_value={}):
            result = proxy.handler(payload, Context())
        self.assertEqual(result["statusCode"], 200)

    def test_secret_cache_avoids_repeat_fetch(self):
        value = {"SecretString": '{"api_key":"sk-ant-secret"}'}
        client = mock.Mock()
        client.get_secret_value.return_value = value
        with mock.patch.object(proxy, "_client", return_value=client):
            self.assertEqual(proxy._secret_json(), {"api_key": "sk-ant-secret"})
            self.assertEqual(proxy._secret_json(), {"api_key": "sk-ant-secret"})
        client.get_secret_value.assert_called_once()


if __name__ == "__main__":
    unittest.main()
