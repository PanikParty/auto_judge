from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
from typing import Any

import boto3
from botocore.config import Config

log = logging.getLogger()
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

_SESSION = boto3.session.Session()
_CLIENTS: dict[str, Any] = {}
_SECRET_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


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
    if any(m["role"] not in {"user", "assistant"} for m in messages):
        raise ValueError("message role must be user or assistant")
    if payload.get("provider", "anthropic") != "anthropic":
        raise ValueError("unsupported provider")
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


def _provider_request(payload: dict[str, Any]) -> tuple[str, bytes, dict[str, str]]:
    max_tokens = payload["max_tokens"]
    body = {
        "model": payload["model"],
        "max_tokens": max_tokens,
        "temperature": payload.get("temperature", 0.2),
        "system": [
            {
                "type": "text",
                "text": payload["system"],
                "cache_control": {"type": "ephemeral"},
            }
        ],
        "messages": payload["messages"],
    }
    if not isinstance(body["temperature"], (int, float)) or isinstance(body["temperature"], bool):
        raise ValueError("temperature must be numeric")
    if not 0 <= float(body["temperature"]) <= 1:
        raise ValueError("temperature must be between 0 and 1")
    timeout = float(os.environ.get("PROVIDER_TIMEOUT_SECONDS", "30"))
    return (
        "https://api.anthropic.com/v1/messages",
        json.dumps(body, separators=(",", ":")).encode(),
        {
            "x-api-key": _api_key(),
            "anthropic-version": os.environ.get("ANTHROPIC_VERSION", "2023-06-01"),
            "content-type": "application/json",
            "accept": "application/json",
            "user-agent": "judgebot-lambda-proxy/1.0",
        },
    )


def _call_provider(payload: dict[str, Any]) -> dict[str, Any]:
    url, data, headers = _provider_request(payload)
    timeout = float(os.environ.get("PROVIDER_TIMEOUT_SECONDS", "30"))
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        # Do not retain or log the provider response body; it can contain
        # account-specific operational details.
        raise RuntimeError(f"provider returned HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError("provider request failed") from exc
    if not isinstance(result, dict):
        raise RuntimeError("provider returned a non-object response")
    return result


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
    except Exception as exc:
        # Do not log provider response bodies, request payloads, or secret
        # material. Request ID plus exception type is enough to correlate
        # with Lambda/CloudWatch telemetry without retaining sensitive text.
        request_id = getattr(context, "aws_request_id", "unknown")
        log.error("model proxy request failed request_id=%s error_type=%s",
                  request_id, type(exc).__name__)
        return _json_response(502, {"error": "upstream_failure", "message": "model proxy request failed"})
    return _json_response(200, result)
