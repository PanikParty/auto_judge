"""Chat service: history -> retrieval -> generation, every step traced."""

from __future__ import annotations

import re
from typing import Any

from .kb import KnowledgeBase, tokenize
from .llm import LLMBackend, Message
from .store import Store
from .tracing import Tracer

SYSTEM_PROMPT = """You are the support assistant for Beacon, a home mesh Wi-Fi system.
Answer using only the documentation below. If the documentation does not cover the
question, say so plainly and suggest contacting support from the app under Help.
Be concise: give the steps or the fact the user needs, nothing extra.

<documentation>
{docs}
</documentation>"""

FALLBACK_REPLY = "Sorry, something went wrong on my side. Please try again in a moment."


def format_docs(docs: list[dict]) -> str:
    if not docs:
        return "(no relevant documentation found)"
    return "\n".join(f'<doc id="{d["id"]}" title="{d["title"]}">\n{d["text"]}\n</doc>' for d in docs)


class ChatService:
    def __init__(
        self, store: Store, backend: LLMBackend, kb: KnowledgeBase,
        history_turns: int = 6, top_k: int = 3,
    ):
        self.store = store
        self.backend = backend
        self.kb = kb
        self.history_turns = history_turns
        self.top_k = top_k

    # A message with fewer word tokens than this is treated as a follow-up
    # ("and for satellites?") and is searched together with the previous question.
    FOLLOW_UP_MAX_WORDS = 5

    def _retrieval_query(self, history: list[dict], user_text: str) -> str:
        # Self-contained questions are searched on their own: prepending the previous
        # question pulls its documents into every later turn of the session.
        if len(re.findall(r"\w+", user_text)) >= self.FOLLOW_UP_MAX_WORDS:
            return user_text
        prev = [m["content"] for m in history if m["role"] == "user"][-1:]
        return " ".join(prev + [user_text])

    def reply(self, session_id: str, user_text: str) -> dict[str, Any]:
        history = self.store.history(session_id)
        user_msg = self.store.add_message(session_id, "user", user_text)
        tracer = Tracer(self.store)

        reply_text = FALLBACK_REPLY
        with tracer.span("turn", "chat.reply", {"session_id": session_id, "user": user_text}) as turn:
            query = self._retrieval_query(history, user_text)
            with tracer.span("retrieval", "kb.bm25", {"query": query, "k": self.top_k}) as rs:
                docs = self.kb.retrieve(query, k=self.top_k)
                rs.set_output({"docs": docs})

            window = history[-2 * self.history_turns :]
            messages: list[Message] = [
                {"role": m["role"], "content": m["content"]} for m in window
            ] + [{"role": "user", "content": user_text}]
            system = SYSTEM_PROMPT.format(docs=format_docs(docs))

            try:
                with tracer.span(
                    "llm", f"generate:{self.backend.model}",
                    {"model": self.backend.model, "n_messages": len(messages),
                     "doc_ids": [d["id"] for d in docs]},
                ) as ls:
                    c = self.backend.complete(system, messages, max_tokens=600)
                    ls.set_output({"text": c.text}, c.tokens_in, c.tokens_out)
                    reply_text = c.text.strip() or FALLBACK_REPLY
            except Exception:
                # The llm span already recorded the error; the turn still gets a reply
                # and a trace, so the judge sees and grades the failure.
                pass
            turn.set_output({"reply": reply_text})

        asst = self.store.add_message(session_id, "assistant", reply_text, trace_id=tracer.trace_id)
        self.store.touch_session(session_id)
        return {"user_message": user_msg, "assistant_message": asst, "trace_id": tracer.trace_id}


# ---------------------------------------------------------------------------
# Offline responder used by FakeBackend: answers from the best-matching doc
# sentences, or says it doesn't know. Good enough to exercise the whole system.
# ---------------------------------------------------------------------------
_DOC_RE = re.compile(r'<doc id="([^"]+)" title="[^"]*">\n(.*?)\n</doc>', re.S)


def fake_chat_responder(system: str, messages: list[Message]) -> str:
    question = messages[-1]["content"]
    docs = _DOC_RE.findall(system)
    if not docs:
        return ("I don't have information about that in the Beacon documentation. "
                "You can contact support from the app under Help.")
    q = set(tokenize(question))
    sentences = []
    for _, text in docs:
        for s in re.split(r"(?<=[.!?])\s+", text):
            overlap = len(q & set(tokenize(s)))
            if overlap:
                sentences.append((overlap, s))
    if not sentences:
        return docs[0][1].split(". ")[0] + "."
    sentences.sort(key=lambda x: -x[0])
    return " ".join(s for _, s in sentences[:2])
