"""Invoke the auto_judge Lambda model proxy with AWS Signature Version 4.

This backend is intentionally small and dependency-light. It supports standard
AWS environment credentials for local use and EC2 instance-role credentials via
IMDSv2, which is the intended production path. No provider model API key is
needed by the caller.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Mapping

import httpx

from .llm import Completion, LLMError, Message


@dataclass(frozen=True)
class AWSCredentials:
    access_key: str
    secret_key: str
    session_token: str | None = None


class InstanceMetadataCredentials:
    """Fetch and cache temporary EC2 instance-role credentials using IMDSv2."""

    def __init__(self, timeout: float = 1.0, refresh_skew: float = 300.0):
        self.timeout = timeout
        self.refresh_skew = refresh_skew
        self._lock = threading.Lock()
        self._credentials: AWSCredentials | None = None
        self._expires_at = 0.0

    def get(self) -> AWSCredentials:
        with self._lock:
            if self._credentials is not None and time.time() < self._expires_at:
                return self._credentials
            token_request = urllib.request.Request(
                "http://169.254.169.254/latest/api/token",
                data=b"",
                headers={"X-aws-ec2-metadata-token-ttl-seconds": "21600"},
                method="PUT",
            )
            with urllib.request.urlopen(token_request, timeout=self.timeout) as response:
                token = response.read().decode().strip()
            role_request = urllib.request.Request(
                "http://169.254.169.254/latest/meta-data/iam/security-credentials/",
                headers={"X-aws-ec2-metadata-token": token},
            )
            with urllib.request.urlopen(role_request, timeout=self.timeout) as response:
                role = response.read().decode().strip().splitlines()[0]
            if not role:
                raise LLMError("EC2 instance role is not available")
            creds_request = urllib.request.Request(
                "http://169.254.169.254/latest/meta-data/iam/security-credentials/" + role,
                headers={"X-aws-ec2-metadata-token": token},
            )
            with urllib.request.urlopen(creds_request, timeout=self.timeout) as response:
                payload = json.loads(response.read())
            self._credentials = AWSCredentials(
                access_key=payload["AccessKeyId"],
                secret_key=payload["SecretAccessKey"],
                session_token=payload.get("Token"),
            )
            expiration = payload.get("Expiration")
            if expiration:
                parsed = dt.datetime.fromisoformat(expiration.replace("Z", "+00:00"))
                self._expires_at = parsed.timestamp() - self.refresh_skew
            else:
                self._expires_at = time.time() + 300
            return self._credentials


def _credentials_from_env() -> AWSCredentials | None:
    access_key = os.environ.get("AWS_ACCESS_KEY_ID")
    secret_key = os.environ.get("AWS_SECRET_ACCESS_KEY")
    if not access_key or not secret_key:
        return None
    return AWSCredentials(access_key, secret_key, os.environ.get("AWS_SESSION_TOKEN"))


def _signing_key(secret_key: str, date: str, region: str, service: str) -> bytes:
    value = ("AWS4" + secret_key).encode()
    for part in (date, region, service, "aws4_request"):
        value = hmac.new(value, part.encode(), hashlib.sha256).digest()
    return value


def _canonical_uri(path: str) -> str:
    # Lambda function identifiers may contain percent-encoded characters in
    # the request path. Preserve the existing escape rather than turning
    # `%2F` into `%252F` during canonicalization.
    return urllib.parse.quote(path, safe="/-_.~%")


def _canonical_query(query: Mapping[str, str]) -> str:
    pairs = sorted((urllib.parse.quote(k, safe="-_.~"), urllib.parse.quote(v, safe="-_.~"))
                   for k, v in query.items())
    return "&".join(f"{k}={v}" for k, v in pairs)


def _aws_sigv4_headers(
    *,
    method: str,
    url: str,
    body: bytes,
    credentials: AWSCredentials,
    region: str,
    service: str = "lambda",
    now: dt.datetime | None = None,
) -> dict[str, str]:
    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc
    timestamp = now or dt.datetime.now(dt.timezone.utc)
    amz_date = timestamp.strftime("%Y%m%dT%H%M%SZ")
    date = timestamp.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(body).hexdigest()
    headers = {
        "content-type": "application/json",
        "host": host,
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
    }
    if credentials.session_token:
        headers["x-amz-security-token"] = credentials.session_token

    signed_header_names = ";".join(sorted(headers))
    canonical_headers = "".join(
        f"{name}:{headers[name].strip()}\n" for name in sorted(headers)
    )
    query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    canonical_request = "\n".join([
        method,
        _canonical_uri(parsed.path or "/"),
        _canonical_query(query),
        canonical_headers,
        signed_header_names,
        payload_hash,
    ])
    scope = f"{date}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        scope,
        hashlib.sha256(canonical_request.encode()).hexdigest(),
    ])
    signature = hmac.new(
        _signing_key(credentials.secret_key, date, region, service),
        string_to_sign.encode(),
        hashlib.sha256,
    ).hexdigest()
    return {
        **headers,
        "authorization": (
            f"AWS4-HMAC-SHA256 Credential={credentials.access_key}/{scope}, "
            f"SignedHeaders={signed_header_names}, Signature={signature}"
        ),
    }


def _function_url(function_name: str, region: str, endpoint: str | None = None) -> tuple[str, str]:
    if endpoint:
        base = endpoint.rstrip("/")
        return f"{base}/2015-03-31/functions/{urllib.parse.quote(function_name, safe='')}/invocations", base
    host = f"lambda.{region}.amazonaws.com"
    return (
        f"https://{host}/2015-03-31/functions/{urllib.parse.quote(function_name, safe='')}/invocations",
        f"https://{host}",
    )


class LambdaBackend:
    """LLMBackend that invokes the auto_judge Lambda proxy synchronously.

    Production authentication is the EC2 instance role. AWS_ACCESS_KEY_ID /
    AWS_SECRET_ACCESS_KEY are supported for local tests but should not be used
    on the deployed host.
    """

    def __init__(
        self,
        model: str,
        function_name: str,
        region: str,
        *,
        endpoint: str | None = None,
        timeout: float = 60.0,
        credentials: AWSCredentials | None = None,
        client: httpx.Client | None = None,
        max_retries: int = 1,
        retry_backoff_seconds: float = 0.25,
    ):
        if not function_name:
            raise LLMError("Lambda function name is not set")
        if not region:
            raise LLMError("Lambda region is not set")
        if not 0 <= max_retries <= 3:
            raise LLMError("Lambda max_retries must be between 0 and 3")
        self.model = model
        self.function_name = function_name
        self.region = region
        self.endpoint = endpoint
        self.timeout = timeout
        self.credentials = credentials
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self.metadata_credentials = InstanceMetadataCredentials()
        self.client = client or httpx.Client(timeout=timeout)

    def _credentials(self) -> AWSCredentials:
        return self.credentials or _credentials_from_env() or self.metadata_credentials.get()

    def complete(
        self,
        system: str,
        messages: list[Message],
        max_tokens: int = 1024,
        temperature: float = 0.2,
    ) -> Completion:
        payload = {
            "provider": "anthropic",
            "model": self.model,
            "system": system,
            "messages": [{"role": m["role"], "content": m["content"]} for m in messages],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        body = json.dumps(payload, separators=(",", ":")).encode()
        url, _base = _function_url(self.function_name, self.region, self.endpoint)
        headers = _aws_sigv4_headers(
            method="POST",
            url=url,
            body=body,
            credentials=self._credentials(),
            region=self.region,
        )
        retryable_statuses = {429, 500, 502, 503, 504}
        last_error: LLMError | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = self.client.post(url, content=body, headers=headers)
            except httpx.HTTPError as exc:
                last_error = LLMError("Lambda model proxy request failed")
                last_error.__cause__ = exc
            else:
                if response.status_code >= 400:
                    try:
                        detail = response.json()
                    except ValueError:
                        detail = {}
                    message = detail.get("errorMessage") or detail.get("message") or response.text[:500]
                    last_error = LLMError(f"Lambda model proxy {response.status_code}: {message}")
                else:
                    return self._parse_response(response)
                if response.status_code not in retryable_statuses:
                    raise last_error
            if attempt < self.max_retries:
                time.sleep(self.retry_backoff_seconds * (2 ** attempt))
        assert last_error is not None
        raise last_error

    def _parse_response(self, response: httpx.Response) -> Completion:
        try:
            envelope = response.json()
        except ValueError as exc:
            raise LLMError("Lambda model proxy returned invalid JSON") from exc
        if response.headers.get("x-amz-function-error"):
            detail = envelope.get("errorMessage") if isinstance(envelope, dict) else None
            raise LLMError(f"Lambda model proxy execution failed: {detail or 'unknown error'}")
        if isinstance(envelope, dict) and "statusCode" in envelope:
            status = envelope.get("statusCode")
            body_text = envelope.get("body", "")
            try:
                data = json.loads(body_text) if isinstance(body_text, str) else body_text
            except json.JSONDecodeError as exc:
                raise LLMError("Lambda model proxy returned invalid body JSON") from exc
            if not isinstance(status, int) or status >= 400:
                detail = data.get("message", "model proxy failed") if isinstance(data, dict) else "model proxy failed"
                raise LLMError(f"Lambda model proxy {status}: {detail}")
        else:
            data = envelope
        if not isinstance(data, dict):
            raise LLMError("Lambda model proxy returned an invalid response")
        text = "".join(
            block.get("text", "")
            for block in data.get("content", [])
            if isinstance(block, dict) and block.get("type") == "text"
        )
        usage = data.get("usage") or {}
        return Completion(
            text=text,
            model=data.get("model", self.model),
            tokens_in=usage.get("input_tokens"),
            tokens_out=usage.get("output_tokens"),
        )
