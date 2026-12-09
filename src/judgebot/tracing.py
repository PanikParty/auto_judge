"""Minimal span tracer. Each assistant turn gets one trace; spans nest via parent_id.

Spans are written when they close, so a crash mid-turn still leaves the spans
that finished. Errors are recorded on the span and re-raised.
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from typing import Any, Iterator

from .store import Store, new_id


def _dump(v: Any) -> str | None:
    if v is None:
        return None
    return json.dumps(v, default=str)


class Span:
    def __init__(self, tracer: "Tracer", kind: str, name: str, parent_id: str | None, input: Any):
        self.id = new_id()
        self.tracer = tracer
        self.kind = kind
        self.name = name
        self.parent_id = parent_id
        self.input = input
        self.output: Any = None
        self.tokens_in: int | None = None
        self.tokens_out: int | None = None
        self.error: str | None = None
        self._t0 = time.time()
        self._p0 = time.perf_counter()

    def set_output(self, output: Any, tokens_in: int | None = None, tokens_out: int | None = None):
        self.output = output
        if tokens_in is not None:
            self.tokens_in = tokens_in
        if tokens_out is not None:
            self.tokens_out = tokens_out

    def _close(self) -> None:
        self.tracer.store.add_span(
            {
                "id": self.id,
                "trace_id": self.tracer.trace_id,
                "parent_id": self.parent_id,
                "kind": self.kind,
                "name": self.name,
                "input_json": _dump(self.input),
                "output_json": _dump(self.output),
                "started_at": self._t0,
                "latency_ms": round((time.perf_counter() - self._p0) * 1000, 2),
                "tokens_in": self.tokens_in,
                "tokens_out": self.tokens_out,
                "error": self.error,
            }
        )


class Tracer:
    def __init__(self, store: Store, trace_id: str | None = None):
        self.store = store
        self.trace_id = trace_id or new_id()
        self._stack: list[Span] = []

    @contextmanager
    def span(self, kind: str, name: str, input: Any = None) -> Iterator[Span]:
        parent = self._stack[-1].id if self._stack else None
        s = Span(self, kind, name, parent, input)
        self._stack.append(s)
        try:
            yield s
        except Exception as e:  # record, then propagate
            s.error = f"{type(e).__name__}: {e}"
            raise
        finally:
            self._stack.pop()
            s._close()


def render_trace(spans: list[dict[str, Any]], max_doc_chars: int = 600) -> str:
    """Compact, judge-readable rendering of a trace."""
    by_parent: dict[str | None, list[dict]] = {}
    for s in spans:
        by_parent.setdefault(s["parent_id"], []).append(s)

    lines: list[str] = []

    def walk(parent: str | None, depth: int) -> None:
        for s in by_parent.get(parent, []):
            pad = "  " * depth
            meta = f"{s['latency_ms']}ms"
            if s.get("tokens_in") is not None:
                meta += f", tokens in/out {s['tokens_in']}/{s['tokens_out']}"
            lines.append(f"{pad}- [{s['kind']}] {s['name']} ({meta})")
            if s.get("error"):
                lines.append(f"{pad}  ERROR: {s['error']}")
            if s["kind"] == "retrieval":
                q = (s.get("input") or {}).get("query", "")
                lines.append(f"{pad}  query: {q!r}")
                docs = (s.get("output") or {}).get("docs", [])
                if not docs:
                    lines.append(f"{pad}  (no documents retrieved)")
                for d in docs:
                    text = d["text"][:max_doc_chars].replace("\n", " ")
                    lines.append(f"{pad}  doc {d['id']} (score {d['score']:.2f}): {text}")
            elif s["kind"] == "tool":
                lines.append(f"{pad}  input: {json.dumps(s.get('input'))[:400]}")
                lines.append(f"{pad}  output: {json.dumps(s.get('output'))[:400]}")
            walk(s["id"], depth + 1)

    walk(None, 0)
    return "\n".join(lines) if lines else "(empty trace)"
