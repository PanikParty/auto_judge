"""Support Kimi (Moonshot AI, OpenAI-compatible) alongside Anthropic.

The Lambda proxy defaults to Anthropic but can be configured for Kimi by
setting PROVIDER=kimi. Kimi's chat completions API follows the OpenAI
shape, so the request/response transformation is isolated here.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any

import boto3
from botocore.config import Config

log = __import__('logging').getLogger()
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

_SESSION = boto3.session.Session()
_CLIENTS: dict[str, Any] = {}
_SECRET_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}

PROVIDER = os.environ.get("PROVIDER", "anthropic").lower()
KIMI_BASE_URL = os.environ.get("KIMI_BASE_URL", "https://api.moonshot.ai/v1").rstrip("/")
ANTHROPIC_URL = os.environ.get("ANTHROPIC_URL", "https://api.anthropic.com/v1/messages")


def _client(name: str):
    if name not in _CLIENTS:
        _CLIENTS[name] = _SESSION.client(
            name,
            config=Config(
                connect_timeout=float(os.environ.get("AWS_CONNECT_TIMEOUT_SECONDS", "2")),
                read_timeout=float(os.environ.get("AWS_READ_TIMEOUT_SECONDS", "5")),
                retries={"max_attempts": 2, "mode": "standard"},
            ),
        )
    return _CLIENTS[name]


def _json_response(status: int, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(body, separators=(",", ":")),
    }


def _secret_json() -> dict[str, Any]:
    secret_arn = os.environ["MODEL_SECRET_ARN"]
    ttl = float(os.environ.get("SECRET_CACHE_TTL_SECONDS", "300"))
    now = time.monotonic()
    cached = _SECRET_CACHE.get(secret_arn)
    if cached and now - cached[0] < ttl:
        return cached[1]
    value = _client("secretsmanager").get_secret_value(SecretId=secret_arn)
    raw = value.get("SecretString")
    if not raw:
        raise RuntimeError("model secret has no SecretString")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("model secret must be a JSON object")
    _SECRET_CACHE[secret_arn] = (now, parsed)
    return parsed


def _api_key() -> str:
    secret = _secret_json()
    key_name = os.environ.get("SECRET_JSON_KEY", "api_key")
    key = secret.get(key_name)
    if not isinstance(key, str) or not key.strip():
        raise RuntimeError("model secret is missing a non-empty API key")
    return key.strip()


def _allowed_models() -> set[str]:
    try:
        raw = os.environ.get("MODEL_ALLOWLIST", "[]")
        models = json.loads(raw)
        if not isinstance(models, list) or not all(isinstance(m, str) and m for m in models):
            raise ValueError("MODEL_ALLOWLIST must be a JSON array of non-empty model names")
        return set(models)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError("invalid Lambda MODEL_ALLOWLIST configuration") from exc


def _decode_request(event: Any) -> tuple[Any, str]:
    if isinstance(event, dict) and "body" in event:
        body = event["body"]
        if event.get("isBase64Encoded"):
            import base64
            body = base64.b64decode(body).decode("utf-8")
        if isinstance(body, str):
            return json.loads(body), "http"
        return body, "http"
    return event, "invoke"


def _validate(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("request must be a JSON object")
    model = payload.get("model")
    messages = payload.get("messages")
    if not isinstance(model, str) or model not in _allowed_models():
        raise PermissionError("requested model is not allowlisted")
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a non-empty array")
    max_tokens = payload.get("max_tokens")
    if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or not 1 <= max_tokens <= 4096:
        raise ValueError("max_tokens must be an integer between 1 and 4096")
    if not all(isinstance(m, dict) and isinstance(m.get("role"), str) and
               isinstance(m.get("content"), str) for m in messages):
        raise ValueError("each message must contain string role and content")
    if any(m["role"] not in {"user", "assistant", "system"} for m in messages):
        raise ValueError("message role must be user, assistant, or system")
    if "system" not in payload:
        payload["system"] = ""
    if not isinstance(payload["system"], str):
        raise ValueError("system must be a string")
    max_messages = int(os.environ.get("MAX_MESSAGES", "100"))
    max_input_chars = int(os.environ.get("MAX_INPUT_CHARS", "200000"))
    if len(messages) > max_messages:
        raise ValueError(f"messages must contain at most {max_messages} entries")
    total_chars = len(payload["system"]) + sum(len(m["content"]) for m in messages)
    if total_chars > max_input_chars:
        raise ValueError(f"combined input must contain at most {max_input_chars} characters")
    return payload


def _anthropic_request(payload: dict[str, Any]) -> tuple[str, bytes, dict[str, str]]:
    body = {
        "model": payload["model"],
        "max_tokens": payload["max_tokens"],
        "temperature": payload.get("temperature", 0.2),
        "system": [
            {
                "type": "text",
                "text": payload["system"],
                "cache_control": {"type": "ephemeral"},
            }
        ],
        "messages": [m for m in payload["messages"] if m["role"] != "system"],
    }
    temperature = body["temperature"]
    if not isinstance(temperature, (int, float)) or isinstance(temperature, bool):
        raise ValueError("temperature must be numeric")
    if not 0 <= float(temperature) <= 1:
        raise ValueError("temperature must be between 0 and 1")
    return (
        ANTHROPIC_URL,
        json.dumps(body, separators=(",", ":")).encode(),
        {
            "x-api-key": _api_key(),
            "anthropic-version": os.environ.get("ANTHROPIC_VERSION", "2023-06-01"),
            "content-type": "application/json",
            "accept": "application/json",
            "user-agent": "judgebot-lambda-proxy/1.0",
        },
    )


def _kimi_request(payload: dict[str, Any]) -> tuple[str, bytes, dict[str, str]]:
    messages = []
    if payload["system"]:
        messages.append({"role": "system", "content": payload["system"]})
    messages.extend(payload["messages"])
    # Kimi's current models require temperature=1 and expose reasoning
    # before the final answer. Use the provider default rather than the
    # Anthropic-oriented 0.2 default, and reserve enough tokens for reasoning
    # plus the actual answer/judge JSON.
    body = {
        "model": payload["model"],
        "max_tokens": max(int(payload["max_tokens"]), 1024),
        "temperature": 1,
        "messages": messages,
        "stream": False,
    }
    return (
        KIMI_BASE_URL + "/chat/completions",
        json.dumps(body, separators=(",", ":")).encode(),
        {
            "authorization": "Bearer " + _api_key(),
            "content-type": "application/json",
            "accept": "application/json",
            "user-agent": "judgebot-lambda-proxy/1.0",
        },
    )


def _provider_request(payload: dict[str, Any]) -> tuple[str, bytes, dict[str, str]]:
    if PROVIDER == "anthropic":
        return _anthropic_request(payload)
    if PROVIDER == "kimi":
        return _kimi_request(payload)
    raise ValueError(f"unsupported provider: {PROVIDER!r}")


def _call_provider(payload: dict[str, Any]) -> dict[str, Any]:
    url, data, headers = _provider_request(payload)
    timeout = float(os.environ.get("PROVIDER_TIMEOUT_SECONDS", "30"))
    retry_attempts = int(os.environ.get("PROVIDER_RETRY_ATTEMPTS", "1"))
    if retry_attempts < 1:
        raise RuntimeError("PROVIDER_RETRY_ATTEMPTS must be at least 1")
    retry_statuses = {429, 500, 502, 503, 504}
    last_error: Exception | None = None

    for attempt in range(retry_attempts):
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                result = json.loads(response.read().decode())
            if not isinstance(result, dict):
                raise RuntimeError("provider returned a non-object response")
            return result
        except urllib.error.HTTPError as exc:
            # Do not retry authentication, authorization, allowlist, or other
            # client errors; only rate limiting and transient upstream errors.
            # The HTTP status is safe to log and distinguishes 400 from 429.
            err = RuntimeError(f"provider returned HTTP {exc.code}")
            err.provider_status = exc.code  # type: ignore[attr-defined]
            if exc.code not in retry_statuses:
                raise err from exc
            last_error = err
            last_error.__cause__ = exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = RuntimeError("provider request failed")
            last_error.__cause__ = exc
        if attempt + 1 < retry_attempts:
            time.sleep(min(0.5 * (2 ** attempt), 2.0))

    assert last_error is not None
    raise last_error


def _normalize_response(result: dict[str, Any], model: str) -> dict[str, Any]:
    """Convert an OpenAI-style chat completion to Anthropic-style content.

    Kimi returns choices[0].message.content plus usage fields named
    prompt_tokens/completion_tokens. The application's Lambda backend
    expects Anthropic's content blocks and input_tokens/output_tokens.
    """
    if PROVIDER == "anthropic":
        return result
    choices = result.get("choices")
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("provider response has no choices")
    message = choices[0].get("message", {}) if isinstance(choices[0], dict) else {}
    text = message.get("content", "")
    if not isinstance(text, str):
        raise RuntimeError("provider returned non-text content")
    usage = result.get("usage") or {}
    return {
        "content": [{"type": "text", "text": text}],
        "model": result.get("model", model),
        "usage": {
            "input_tokens": usage.get("prompt_tokens"),
            "output_tokens": usage.get("completion_tokens"),
        },
        "stop_reason": choices[0].get("finish_reason"),
    }


def handler(event: Any, context: Any) -> dict[str, Any]:
    # Direct Lambda Invoke authenticates the caller through IAM before this
    # handler runs. The requestContext authorizer identity used by Function
    # URLs is not present on direct Lambda invokes, so authorization belongs
    # in the Lambda resource policy and the caller's identity policy.
    try:
        payload, _mode = _decode_request(event)
    except (TypeError, ValueError, json.JSONDecodeError):
        return _json_response(400, {"error": "invalid_request", "message": "invalid JSON request"})

    try:
        request = _validate(payload)
    except PermissionError as exc:
        return _json_response(403, {"error": "permission_denied", "message": str(exc)})
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        return _json_response(400, {"error": "invalid_request", "message": str(exc)})
    except Exception as exc:
        request_id = getattr(context, "aws_request_id", "unknown")
        log.error("model proxy configuration failed request_id=%s error_type=%s",
                  request_id, type(exc).__name__)
        return _json_response(502, {"error": "upstream_failure", "message": "model proxy request failed"})

    try:
        result = _call_provider(request)
        normalized = _normalize_response(result, request["model"])
    except Exception as exc:
        # Do not log provider response bodies, request payloads, or secret
        # material. Request ID plus exception type is enough to correlate
        # with Lambda/CloudWatch telemetry without retaining sensitive text.
        # The provider's HTTP status (e.g. 400 vs 429) is not sensitive and is
        # what tells a bad request apart from rate limiting.
        request_id = getattr(context, "aws_request_id", "unknown")
        log.error("model proxy request failed request_id=%s error_type=%s provider_status=%s model=%s",
                  request_id, type(exc).__name__, getattr(exc, "provider_status", "-"),
                  request.get("model", "-"))
        return _json_response(502, {"error": "upstream_failure", "message": "model proxy request failed"})
    return _json_response(200, normalized)
