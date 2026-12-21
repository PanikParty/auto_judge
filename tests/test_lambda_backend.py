import datetime as dt
import hashlib
import json
from unittest import mock

import httpx
import pytest

from judgebot.lambda_backend import (
    AWSCredentials,
    LambdaBackend,
    _aws_sigv4_headers,
    _function_url,
)
from judgebot.llm import LLMError, backend_from_env


def make_backend(response, **kwargs):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.content)
        return response

    backend = LambdaBackend(
        model=kwargs.pop("model", "claude-haiku-5-5"),
        function_name=kwargs.pop("function_name", "judgebot-model-proxy"),
        region=kwargs.pop("region", "us-east-1"),
        credentials=AWSCredentials("AKIDEXAMPLE", "secret", "session-token"),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        **kwargs,
    )
    return backend, seen


def test_sigv4_headers_deterministic():
    headers = _aws_sigv4_headers(
        method="POST",
        url="https://lambda.us-east-1.amazonaws.com/2015-03-31/functions/f/invocations",
        body=b"{}",
        credentials=AWSCredentials("AKID", "secret", "token"),
        region="us-east-1",
        now=dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc),
    )
    assert headers["x-amz-date"] == "20260102T030405Z"
    assert headers["x-amz-security-token"] == "token"
    assert headers["x-amz-content-sha256"] == hashlib.sha256(b"{}").hexdigest()
    assert headers["authorization"].startswith(
        "AWS4-HMAC-SHA256 Credential=AKID/20260102/us-east-1/lambda/aws4_request"
    )
    assert "SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date;x-amz-security-token" in headers["authorization"]
    assert "Signature=" in headers["authorization"]


def test_function_url_encodes_names_and_supports_endpoint():
    url, _ = _function_url("judgebot/proxy", "us-west-2")
    assert url == "https://lambda.us-west-2.amazonaws.com/2015-03-31/functions/judgebot%2Fproxy/invocations"
    url, _ = _function_url("f", "us-east-1", "http://localhost:9000/")
    assert url == "http://localhost:9000/2015-03-31/functions/f/invocations"


def test_lambda_backend_signs_and_parses_anthropic_response():
    response = httpx.Response(200, json={
        "statusCode": 200,
        "body": json.dumps({
            "model": "claude-haiku-5-5",
            "content": [{"type": "text", "text": "hello"}],
            "usage": {"input_tokens": 12, "output_tokens": 3},
        }),
    })
    backend, seen = make_backend(response)
    completion = backend.complete(
        "system",
        [{"role": "user", "content": "hi"}],
        max_tokens=123,
        temperature=0.1,
    )
    assert completion.text == "hello"
    assert completion.tokens_in == 12
    assert completion.tokens_out == 3
    assert seen["body"] == {
        "provider": "anthropic",
        "model": "claude-haiku-5-5",
        "system": "system",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 123,
        "temperature": 0.1,
    }
    assert seen["headers"]["authorization"].startswith(
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/"
    )
    assert seen["headers"]["x-amz-security-token"] == "session-token"
    assert seen["url"].endswith(
        "/2015-03-31/functions/judgebot-model-proxy/invocations"
    )


def test_lambda_backend_surfaces_lambda_errors():
    response = httpx.Response(200, json={
        "statusCode": 403,
        "body": json.dumps({
            "error": "permission_denied",
            "message": "model not allowlisted",
        }),
    })
    backend, _seen = make_backend(response)
    with pytest.raises(LLMError, match="403"):
        backend.complete("s", [{"role": "user", "content": "x"}])


def test_lambda_backend_rejects_malformed_envelopes():
    backend, _seen = make_backend(
        httpx.Response(200, json={"statusCode": 200, "body": "not-json"})
    )
    with pytest.raises(LLMError, match="invalid body JSON"):
        backend.complete("s", [{"role": "user", "content": "x"}])


def test_lambda_backend_retries_retryable_errors():
    responses = [
        httpx.Response(502, json={"message": "upstream_failure"}),
        httpx.Response(200, json={
            "statusCode": 200,
            "body": json.dumps({
                "model": "kimi-k3.1-pro",
                "content": [{"type": "text", "text": "recovered"}],
                "usage": {"input_tokens": 10, "output_tokens": 2},
            }),
        }),
    ]
    seen = []

    def handler(request):
        seen.append(request)
        return responses[len(seen) - 1]

    backend = LambdaBackend(
        model="kimi-k3.1-pro",
        function_name="judgebot-model-proxy",
        region="us-east-1",
        credentials=AWSCredentials("a", "b"),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_retries=1,
        retry_backoff_seconds=0,
    )
    completion = backend.complete("s", [{"role": "user", "content": "x"}])
    assert completion.text == "recovered"
    assert len(seen) == 2


def test_lambda_backend_does_not_retry_nonretryable_errors():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(403, json={"message": "not allowed"})

    backend = LambdaBackend(
        model="kimi-k3.1-pro",
        function_name="judgebot-model-proxy",
        region="us-east-1",
        credentials=AWSCredentials("a", "b"),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_retries=3,
        retry_backoff_seconds=0,
    )
    with pytest.raises(LLMError, match="403"):
        backend.complete("s", [{"role": "user", "content": "x"}])
    assert len(seen) == 1


def test_lambda_backend_requires_function_and_region():
    with pytest.raises(LLMError, match="function name"):
        LambdaBackend("m", "", "us-east-1", credentials=AWSCredentials("a", "b"))
    with pytest.raises(LLMError, match="region"):
        LambdaBackend("m", "f", "", credentials=AWSCredentials("a", "b"))


def test_backend_from_env_lambda_provider():
    env = {
        "JUDGEBOT_CHAT_PROVIDER": "lambda",
        "JUDGEBOT_CHAT_MODEL": "claude-haiku-5-5",
        "JUDGEBOT_CHAT_LAMBDA_FUNCTION": "judgebot-model-proxy",
        "JUDGEBOT_CHAT_LAMBDA_REGION": "us-east-1",
        "JUDGEBOT_CHAT_LAMBDA_ENDPOINT": "http://localhost:9000",
    }
    with mock.patch.dict("os.environ", env, clear=True), \
         mock.patch("judgebot.lambda_backend.InstanceMetadataCredentials") as metadata:
        metadata.return_value.get.return_value = AWSCredentials("a", "b")
        backend = backend_from_env("JUDGEBOT_CHAT", "unused", fake=lambda s, m: "fake")
    assert isinstance(backend, LambdaBackend)
    assert backend.model == "claude-haiku-5-5"
    assert backend.function_name == "judgebot-model-proxy"
    assert backend.region == "us-east-1"
    assert backend.endpoint == "http://localhost:9000"
