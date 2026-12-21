"""LLM backends behind one small interface.

- AnthropicBackend: Anthropic Messages API (system prompt cached; the judge's
  rubric is long and identical across calls, so caching cuts judge cost).
- OpenAICompatBackend: any /v1/chat/completions server (Ollama, vLLM,
  llama.cpp server, LM Studio, OpenAI).
- LambdaBackend: signed invocation of the auto_judge AWS model proxy.
- FakeBackend: deterministic, offline; takes a responder function.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Callable, Protocol

import httpx


@dataclass
class Completion:
    text: str
    model: str
    tokens_in: int | None = None
    tokens_out: int | None = None


Message = dict  # {"role": "user"|"assistant", "content": str}


class LLMBackend(Protocol):
    model: str

    def complete(
        self, system: str, messages: list[Message], max_tokens: int = 1024,
        temperature: float = 0.2,
    ) -> Completion: ...


class LLMError(RuntimeError):
    pass


class AnthropicBackend:
    def __init__(
        self, model: str, api_key: str | None = None,
        base_url: str = "https://api.anthropic.com", timeout: float = 60.0,
        client: httpx.Client | None = None,
    ):
        self.model = model
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not self.api_key:
            raise LLMError("ANTHROPIC_API_KEY is not set")
        self.base_url = base_url.rstrip("/")
        self.client = client or httpx.Client(timeout=timeout)

    def complete(self, system, messages, max_tokens=1024, temperature=0.2) -> Completion:
        body = {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": messages,
        }
        r = self.client.post(
            f"{self.base_url}/v1/messages",
            json=body,
            headers={
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
        )
        if r.status_code >= 400:
            raise LLMError(f"Anthropic API {r.status_code}: {r.text[:500]}")
        data = r.json()
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        usage = data.get("usage", {})
        return Completion(
            text=text,
            model=data.get("model", self.model),
            tokens_in=usage.get("input_tokens"),
            tokens_out=usage.get("output_tokens"),
        )


class OpenAICompatBackend:
    def __init__(
        self, model: str, base_url: str = "http://localhost:11434/v1",
        api_key: str | None = None, timeout: float = 120.0, client: httpx.Client | None = None,
    ):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY")
        self.client = client or httpx.Client(timeout=timeout)

    def complete(self, system, messages, max_tokens=1024, temperature=0.2) -> Completion:
        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"
        r = self.client.post(
            f"{self.base_url}/chat/completions",
            json={
                "model": self.model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "messages": [{"role": "system", "content": system}, *messages],
            },
            headers=headers,
        )
        if r.status_code >= 400:
            raise LLMError(f"OpenAI-compatible API {r.status_code}: {r.text[:500]}")
        data = r.json()
        usage = data.get("usage") or {}
        return Completion(
            text=data["choices"][0]["message"].get("content") or "",
            model=data.get("model", self.model),
            tokens_in=usage.get("prompt_tokens"),
            tokens_out=usage.get("completion_tokens"),
        )


Responder = Callable[[str, list[Message]], str]


class FakeBackend:
    """Deterministic backend for tests and offline demos."""

    def __init__(self, responder: Responder, model: str = "fake"):
        self.model = model
        self.responder = responder
        self.calls: list[tuple[str, list[Message]]] = []

    def complete(self, system, messages, max_tokens=1024, temperature=0.2) -> Completion:
        self.calls.append((system, messages))
        text = self.responder(system, messages)
        n_in = len(system.split()) + sum(len(m["content"].split()) for m in messages)
        return Completion(text=text, model=self.model, tokens_in=n_in, tokens_out=len(text.split()))


def backend_from_env(prefix: str, default_model: str, fake: Responder | None = None) -> LLMBackend:
    """Build a backend from env vars:

    {prefix}_PROVIDER = anthropic | openai | lambda | fake
    {prefix}_MODEL, {prefix}_BASE_URL, {prefix}_API_KEY
    {prefix}_LAMBDA_FUNCTION, {prefix}_LAMBDA_REGION,
    {prefix}_LAMBDA_ENDPOINT, {prefix}_TIMEOUT
    """
    provider = os.environ.get(f"{prefix}_PROVIDER")
    if provider is None:
        provider = "anthropic" if os.environ.get("ANTHROPIC_API_KEY") else "fake"
    model = os.environ.get(f"{prefix}_MODEL", default_model)
    base_url = os.environ.get(f"{prefix}_BASE_URL")
    api_key = os.environ.get(f"{prefix}_API_KEY")
    if provider == "anthropic":
        kw = {"base_url": base_url} if base_url else {}
        return AnthropicBackend(model=model, api_key=api_key, **kw)
    if provider == "openai":
        return OpenAICompatBackend(
            model=model, base_url=base_url or "http://localhost:11434/v1", api_key=api_key
        )
    if provider == "lambda":
        from .lambda_backend import LambdaBackend
        return LambdaBackend(
            model=model,
            function_name=os.environ.get(f"{prefix}_LAMBDA_FUNCTION", ""),
            region=os.environ.get(f"{prefix}_LAMBDA_REGION") or os.environ.get("AWS_REGION", ""),
            endpoint=os.environ.get(f"{prefix}_LAMBDA_ENDPOINT"),
            timeout=float(os.environ.get(f"{prefix}_TIMEOUT", "60")),
            max_retries=int(os.environ.get(f"{prefix}_LAMBDA_RETRIES", "1")),
        )
    if provider == "fake":
        if fake is None:
            raise LLMError(f"{prefix}_PROVIDER=fake but no fake responder is available")
        return FakeBackend(fake, model=f"fake-{prefix.lower().rsplit('_', 1)[-1]}")
    raise LLMError(f"Unknown provider {provider!r} for {prefix}_PROVIDER")
