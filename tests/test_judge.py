import json

import pytest

from judgebot.judge import (
    JUDGE_SYSTEM, RUBRIC_VERSION, Judge, JudgeOutputError, build_judge_prompt, parse_verdict,
)
from judgebot.llm import FakeBackend

GOOD = {"scores": {"relevance": 5, "groundedness": 4, "completeness": 4,
                   "retrieval_quality": 5, "tone": 4},
        "resolved": "yes", "overall": 4.5, "failure_mode": "none", "rationale": "fine"}


def test_parse_accepts_fenced_json_and_prose_around_it():
    v = parse_verdict("Here you go:\n```json\n" + json.dumps(GOOD) + "\n```")
    assert v.resolved == "yes" and v.scores["groundedness"] == 4


@pytest.mark.parametrize("mutate, msg", [
    (lambda o: o["scores"].pop("tone"), "missing criteria"),
    (lambda o: o["scores"].__setitem__("tone", 7), "must be a number 1-5"),
    (lambda o: o["scores"].__setitem__("tone", True), "must be a number 1-5"),
    (lambda o: o.__setitem__("resolved", "maybe"), "resolved"),
    (lambda o: o.__setitem__("overall", 0), "overall"),
    (lambda o: o.__setitem__("failure_mode", "vibes"), "failure_mode"),
])
def test_parse_rejects_invalid(mutate, msg):
    o = json.loads(json.dumps(GOOD))
    mutate(o)
    with pytest.raises(JudgeOutputError, match=msg):
        parse_verdict(json.dumps(o))


def test_prompt_contains_history_trace_and_reply(components):
    c = components
    s = c.store.create_session("u1")
    c.chat.reply(s["id"], "How do I set up a guest network?")
    r = c.chat.reply(s["id"], "Can it switch off automatically?")
    msg = r["assistant_message"]
    p = build_judge_prompt(c.store.history(s["id"]), msg, c.store.trace(r["trace_id"]))
    assert "USER: How do I set up a guest network?" in p          # earlier turn
    assert "<user_question>\nCan it switch off automatically?" in p
    assert "[retrieval] kb.bm25" in p and "doc guest-network#1" in p
    assert msg["content"] in p
    assert "groundedness" in JUDGE_SYSTEM


def test_grade_stores_versioned_judgment(components):
    c = components
    s = c.store.create_session("u1")
    r = c.chat.reply(s["id"], "How do I factory reset my node?")
    row = c.judge.grade_message(r["assistant_message"]["id"])
    assert row["error"] is None and row["resolved"] == "yes"
    js = c.store.judgments_for(r["assistant_message"]["id"], RUBRIC_VERSION)
    assert js[0]["judge_model"] == "fake-judge" and js[0]["scores"]["relevance"] >= 4


def test_repair_retry_then_success(components):
    c = components
    outputs = iter(["not json at all", json.dumps(GOOD)])
    judge = Judge(c.store, FakeBackend(lambda s, m: next(outputs)))
    s = c.store.create_session("u1")
    r = c.chat.reply(s["id"], "How do I reset?")
    row = judge.grade_message(r["assistant_message"]["id"])
    assert row["error"] is None
    # the retry carried the bad output and the validation error back to the model
    _, retry_msgs = judge.backend.calls[1]
    assert retry_msgs[1]["content"] == "not json at all"
    assert "invalid" in retry_msgs[2]["content"]


def test_persistent_bad_output_is_a_failure_not_a_score(components):
    c = components
    judge = Judge(c.store, FakeBackend(lambda s, m: "{}"))
    s = c.store.create_session("u1")
    r = c.chat.reply(s["id"], "How do I reset?")
    row = judge.grade_message(r["assistant_message"]["id"])
    assert row["error"] and row["overall"] is None
    # failed judgments do not count as graded, so the turn is retried later
    assert c.store.ungraded_assistant_messages(RUBRIC_VERSION)


def test_grade_pending_is_idempotent(components):
    c = components
    s = c.store.create_session("u1")
    for q in ["How do I reset?", "What does amber mean?"]:
        c.chat.reply(s["id"], q)
    assert c.judge.grade_pending() == {"graded": 2, "failed": 0}
    assert c.judge.grade_pending() == {"graded": 0, "failed": 0}


def test_stand_in_judge_flags_out_of_scope(components):
    c = components
    s = c.store.create_session("u1")
    for q in ["Does Beacon support WPA3 encryption?", "Does Beacon support WPA3?"]:
        r = c.chat.reply(s["id"], q)
        row = c.judge.grade_message(r["assistant_message"]["id"])
        assert row["resolved"] == "no", q
