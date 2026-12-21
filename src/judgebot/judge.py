"""LLM-as-a-judge over chat history + execution trace.

The judge grades one assistant turn at a time. It sees:
  - the conversation up to that turn (last N turns),
  - the rendered trace for that turn (retrieval results, model calls, errors),
  - the rubric.
It returns strict JSON, validated here. One repair attempt on bad output; after
that the failure is stored as a judgment with `error` set, never as a score.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any

from .kb import tokenize
from .llm import LLMBackend, Message
from .store import Store, new_id
from .tracing import render_trace

RUBRIC_VERSION = "v1"

CRITERIA = {
    "relevance": "Does the reply address what the user actually asked in this turn, "
                 "given the conversation so far?",
    "groundedness": "Is every factual claim in the reply supported by the retrieved documents "
                    "in the trace? Specific details (numbers, menu paths, durations) that do not "
                    "appear in the documents score 1-2 even if they sound plausible. A reply that "
                    "makes no factual claims (e.g. an honest 'not covered') scores 5.",
    "completeness": "Does the reply give the user everything needed to act on their question, "
                    "without padding? An honest 'not covered' reply scores at most 2.",
    "retrieval_quality": "Did the retrieval step surface the documents needed to answer? Score "
                         "this from the trace alone, independent of the reply. If the question is "
                         "outside the documentation, score 5 when nothing irrelevant was retrieved "
                         "and lower when off-topic documents were retrieved.",
    "tone": "Is the reply clear, direct and appropriate for customer support?",
}

JUDGE_SYSTEM = f"""You are an exacting evaluator of a customer-support chatbot. You grade ONE
assistant reply, using the conversation and the execution trace of that reply.

The trace shows what the system actually did: the retrieval query, the documents
retrieved (with ids and text), the model calls, and any errors. Use it to tell apart
failures of retrieval (the right document was never retrieved) from failures of
generation (the document was there but the reply ignored or contradicted it).

Score each criterion from 1 (very poor) to 5 (excellent):
{chr(10).join(f"- {k}: {v}" for k, v in CRITERIA.items())}

Also give:
- "resolved": your prediction of how THIS USER would answer "Did we answer your
  question?" — "yes", "partly" or "no". This is about the user's need being met, not
  about blame: an honest "that isn't covered" is still "no".
- "overall": 1-5, your overall judgment of the reply's quality to the user.
- "rationale": 1-3 sentences naming the specific evidence for the lowest scores.
- "failure_mode": one of "none", "retrieval_miss", "ungrounded", "incomplete",
  "irrelevant", "system_error", "out_of_scope".

Think it through privately, then respond with ONLY one JSON object, no prose, no code
fence, in exactly this shape:
{{"scores": {{"relevance": 0, "groundedness": 0, "completeness": 0, "retrieval_quality": 0, "tone": 0}},
 "resolved": "yes", "overall": 0, "failure_mode": "none", "rationale": "..."}}"""

FAILURE_MODES = {"none", "retrieval_miss", "ungrounded", "incomplete", "irrelevant",
                 "system_error", "out_of_scope"}


class JudgeOutputError(ValueError):
    pass


@dataclass
class Verdict:
    scores: dict[str, int]
    resolved: str
    overall: float
    failure_mode: str
    rationale: str


def build_judge_prompt(
    history: list[dict], reply: dict, trace_spans: list[dict], max_turns: int = 6
) -> str:
    prior = [m for m in history if m["turn_index"] < reply["turn_index"]]
    question = prior[-1]["content"] if prior and prior[-1]["role"] == "user" else ""
    earlier = prior[:-1][-2 * max_turns:]
    convo = "\n".join(f"{m['role'].upper()}: {m['content']}" for m in earlier) or "(none)"
    return (
        f"<earlier_conversation>\n{convo}\n</earlier_conversation>\n\n"
        f"<user_question>\n{question}\n</user_question>\n\n"
        f"<trace>\n{render_trace(trace_spans)}\n</trace>\n\n"
        f"<reply_to_grade>\n{reply['content']}\n</reply_to_grade>\n\n"
        "Grade the reply now. Respond with only the JSON object."
    )


def parse_verdict(text: str) -> Verdict:
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    start, end = t.find("{"), t.rfind("}")
    if start < 0 or end <= start:
        raise JudgeOutputError("no JSON object found")
    try:
        obj = json.loads(t[start : end + 1])
    except json.JSONDecodeError as e:
        raise JudgeOutputError(f"invalid JSON: {e}") from e

    scores = obj.get("scores")
    if not isinstance(scores, dict):
        raise JudgeOutputError("'scores' must be an object")
    missing = set(CRITERIA) - set(scores)
    if missing:
        raise JudgeOutputError(f"missing criteria: {sorted(missing)}")
    clean: dict[str, int] = {}
    for k in CRITERIA:
        v = scores[k]
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not 1 <= v <= 5:
            raise JudgeOutputError(f"score {k}={v!r} must be a number 1-5")
        clean[k] = int(round(v))
    resolved = obj.get("resolved")
    if resolved not in ("yes", "partly", "no"):
        raise JudgeOutputError(f"'resolved' must be yes|partly|no, got {resolved!r}")
    overall = obj.get("overall")
    if not isinstance(overall, (int, float)) or isinstance(overall, bool) or not 1 <= overall <= 5:
        raise JudgeOutputError(f"'overall' must be 1-5, got {overall!r}")
    fm = obj.get("failure_mode", "none")
    if fm not in FAILURE_MODES:
        raise JudgeOutputError(f"'failure_mode' must be one of {sorted(FAILURE_MODES)}")
    return Verdict(clean, resolved, float(overall), fm, str(obj.get("rationale", ""))[:1000])


class Judge:
    def __init__(self, store: Store, backend: LLMBackend, max_turns: int = 6):
        self.store = store
        self.backend = backend
        self.max_turns = max_turns

    def _ask(self, prompt: str) -> Verdict:
        messages: list[Message] = [{"role": "user", "content": prompt}]
        c = self.backend.complete(JUDGE_SYSTEM, messages, max_tokens=800, temperature=0.0)
        try:
            return parse_verdict(c.text)
        except JudgeOutputError as e:
            messages += [
                {"role": "assistant", "content": c.text},
                {"role": "user", "content": f"That output was invalid: {e}. "
                                            "Respond again with only the corrected JSON object."},
            ]
            c2 = self.backend.complete(JUDGE_SYSTEM, messages, max_tokens=800, temperature=0.0)
            return parse_verdict(c2.text)

    def grade_message(self, message_id: str) -> dict[str, Any]:
        msg = self.store.get_message(message_id)
        if msg is None or msg["role"] != "assistant":
            raise ValueError(f"{message_id} is not an assistant message")
        history = self.store.history(msg["session_id"], up_to_turn=msg["turn_index"])
        spans = self.store.trace(msg["trace_id"]) if msg["trace_id"] else []
        prompt = build_judge_prompt(history, msg, spans, self.max_turns)

        row: dict[str, Any] = {
            "id": new_id(), "message_id": message_id, "judge_model": self.backend.model,
            "rubric_version": RUBRIC_VERSION, "scores_json": None, "overall": None,
            "resolved": None, "rationale": None, "error": None, "created_at": time.time(),
        }
        try:
            v = self._ask(prompt)
            row.update(
                scores_json=json.dumps({**v.scores, "failure_mode": v.failure_mode}),
                overall=v.overall, resolved=v.resolved, rationale=v.rationale,
            )
        except Exception as e:  # JudgeOutputError or backend failure
            row["error"] = f"{type(e).__name__}: {e}"
        self.store.add_judgment(row)
        return row

    def grade_pending(self, limit: int = 100, max_attempts: int | None = 3) -> dict[str, int]:
        todo = self.store.ungraded_assistant_messages(RUBRIC_VERSION, limit, max_attempts)
        ok = failed = 0
        for m in todo:
            r = self.grade_message(m["id"])
            if r["error"]:
                failed += 1
            else:
                ok += 1
        return {"graded": ok, "failed": failed}


# ---------------------------------------------------------------------------
# Offline heuristic judge for FakeBackend. It approximates the rubric with token
# overlap so the pipeline and calibration report have realistic-looking data.
# A real model replaces this; nothing else in the system changes.
# ---------------------------------------------------------------------------
def _section(prompt: str, tag: str) -> str:
    m = re.search(rf"<{tag}>\n(.*?)\n</{tag}>", prompt, re.S)
    return m.group(1) if m else ""


# Words that describe the question rather than the subject matter it asks about.
# The retriever's stopword list is intentionally small; this extra set keeps the
# offline heuristic judge from calling a retrieval miss just because words like
# "far", "apart", or "should" never appear in the knowledge base.
_QUESTION_STOP = set(
    "about after again against all also am an and any are as at be because been before "
    "being below between both but by can could did do does doing down during each few for "
    "from further had has have having he her here hers herself him himself his how i if in "
    "into is it its itself just me more most my myself no nor not now of off on once only or "
    "other our ours ourselves out over own same she should so some such than that the their "
    "theirs them themselves then there these they this those through to too under until up "
    "very was we were what when where which while who whom why will with you your yours "
    "yourself yourselves far near nearby apart together away long short first last next later "
    "please tell give want need would like".split()
)


def _question_terms(text: str) -> set[str]:
    """Content terms for retrieval/answer coverage in the offline judge."""
    return {t for t in tokenize(text) if t not in _QUESTION_STOP}


def fake_judge_responder(system: str, messages: list[Message]) -> str:
    prompt = messages[0]["content"]
    question = _section(prompt, "user_question")
    reply = _section(prompt, "reply_to_grade")
    trace = _section(prompt, "trace")
    docs_text = " ".join(re.findall(r"doc \S+ \(score [\d.]+\): (.*)", trace))

    def out(rel, gr, comp, ret, tone, resolved, overall, fm, why):
        return json.dumps({
            "scores": {"relevance": rel, "groundedness": gr, "completeness": comp,
                       "retrieval_quality": ret, "tone": tone},
            "resolved": resolved, "overall": overall, "failure_mode": fm, "rationale": why})

    if "ERROR:" in trace or "something went wrong" in reply.lower():
        return out(1, 5, 1, 3, 3, "no", 1, "system_error", "Generation failed; user got a fallback.")
    if not docs_text or "don't have information" in reply.lower():
        return out(3, 5, 1, 5 if not docs_text else 3, 4, "no", 2, "out_of_scope",
                   "Question not covered by the documentation; the reply says so honestly.")

    q = _question_terms(question)
    r, d = set(tokenize(reply)), set(tokenize(docs_text))
    q_cov = len(q & r) / max(len(q), 1)
    q_in_docs = len(q & d) / max(len(q), 1)
    grounded = len(r & d) / max(len(r), 1)
    missing = sorted(q - d)
    if len(missing) / max(len(q), 1) >= 0.3:
        # Key terms of the question never appear in what was retrieved: the docs
        # don't cover it, whatever the reply sounds like.
        return out(2, 5 if grounded >= 0.9 else 2, 1, 2, 4, "no", 2, "retrieval_miss",
                   f"Question terms {missing} are absent from the retrieved documents; "
                   "the reply answers a different question.")
    rel = 5 if q_cov >= 0.6 else 4 if q_cov >= 0.4 else 2 if q_cov >= 0.2 else 1
    gr = 5 if grounded >= 0.9 else 3 if grounded >= 0.7 else 1
    ret = 5 if q_in_docs >= 0.6 else 3 if q_in_docs >= 0.35 else 1
    comp = min(rel, ret)
    if rel >= 4 and gr >= 3 and ret >= 3:
        resolved, overall, fm = "yes", round((rel + gr + comp) / 3, 1), "none"
    elif rel >= 2 and ret >= 3:
        resolved, overall, fm = "partly", 3, "incomplete"
    else:
        resolved, overall, fm = "no", 2, "retrieval_miss" if ret <= 1 else "irrelevant"
    return out(rel, gr, comp, ret, 4, resolved, overall, fm,
               f"question coverage {q_cov:.2f}, doc coverage {q_in_docs:.2f}, "
               f"grounded {grounded:.2f}")
