"""Tiny knowledge base with a BM25 retriever over paragraph chunks.

Deliberately simple: the point is that every turn has a retrieval span the
judge can check groundedness against. Swap in embeddings behind `retrieve()`.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = set(
    "a an the and or of to in on for is it its at by be are with my your i you how do does can "
    "what when where why which this that from as if not no into after then".split()
)


def tokenize(text: str) -> list[str]:
    toks = [t for t in _TOKEN.findall(text.lower()) if t not in _STOP]
    # crude plural folding so "nodes" matches "node"
    return [t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith("ss") else t for t in toks]


@dataclass
class Chunk:
    id: str
    title: str
    text: str


class KnowledgeBase:
    def __init__(self, chunks: list[Chunk], k1: float = 1.5, b: float = 0.75):
        self.chunks = chunks
        self.k1, self.b = k1, b
        self._tf = [Counter(tokenize(c.title + " " + c.text)) for c in chunks]
        self._len = [sum(tf.values()) for tf in self._tf]
        self._avg = sum(self._len) / max(len(self._len), 1)
        df: Counter[str] = Counter()
        for tf in self._tf:
            df.update(tf.keys())
        n = len(chunks)
        self._idf = {t: math.log(1 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}

    @classmethod
    def from_dir(cls, path: str | Path | None = None) -> "KnowledgeBase":
        files: list[tuple[str, str]] = []
        if path is None:
            for f in sorted(resources.files("judgebot").joinpath("kb").iterdir(), key=lambda p: p.name):
                if f.name.endswith(".md"):
                    files.append((f.name[:-3], f.read_text(encoding="utf-8")))
        else:
            for f in sorted(Path(path).glob("*.md")):
                files.append((f.stem, f.read_text(encoding="utf-8")))
        chunks: list[Chunk] = []
        for stem, text in files:
            lines = text.strip().splitlines()
            title = lines[0].lstrip("# ").strip() if lines and lines[0].startswith("#") else stem
            body = "\n".join(lines[1:]) if lines and lines[0].startswith("#") else text
            paras = [p.strip() for p in body.split("\n\n") if p.strip()]
            for i, p in enumerate(paras):
                chunks.append(Chunk(id=f"{stem}#{i}", title=title, text=p))
        return cls(chunks)

    def retrieve(self, query: str, k: int = 3, min_score: float = 1.0) -> list[dict]:
        q = tokenize(query)
        scored = []
        for i, tf in enumerate(self._tf):
            s = 0.0
            for t in q:
                if t not in tf:
                    continue
                f = tf[t]
                s += self._idf[t] * f * (self.k1 + 1) / (
                    f + self.k1 * (1 - self.b + self.b * self._len[i] / self._avg)
                )
            if s >= min_score:
                scored.append((s, i))
        scored.sort(reverse=True)
        return [
            {"id": self.chunks[i].id, "title": self.chunks[i].title,
             "text": self.chunks[i].text, "score": round(s, 3)}
            for s, i in scored[:k]
        ]
