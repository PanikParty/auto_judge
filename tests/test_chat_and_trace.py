from judgebot.chatbot import FALLBACK_REPLY, ChatService
from judgebot.llm import FakeBackend
from judgebot.tracing import render_trace


def test_retrieval_finds_relevant_doc(kb):
    assert kb.retrieve("how do I factory reset a node")[0]["id"].startswith("reset")
    assert kb.retrieve("guest wifi for visitors")[0]["id"].startswith("guest-network")


def test_reply_records_messages_and_nested_trace(components):
    c = components
    s = c.store.create_session("u1")
    r = c.chat.reply(s["id"], "How do I factory reset my node?")
    assert "15 seconds" in r["assistant_message"]["content"]

    hist = c.store.history(s["id"])
    assert [m["role"] for m in hist] == ["user", "assistant"]
    assert hist[1]["trace_id"] == r["trace_id"]

    spans = c.store.trace(r["trace_id"])
    kinds = {sp["kind"]: sp for sp in spans}
    assert set(kinds) == {"turn", "retrieval", "llm"}
    assert kinds["retrieval"]["parent_id"] == kinds["turn"]["id"]
    assert kinds["llm"]["parent_id"] == kinds["turn"]["id"]
    assert kinds["llm"]["tokens_in"] > 0
    assert kinds["retrieval"]["output"]["docs"]
    assert "doc reset#0" in render_trace(spans)


def test_history_is_sent_to_model(components):
    c = components
    s = c.store.create_session("u1")
    c.chat.reply(s["id"], "How do I set up guest Wi-Fi?")
    c.chat.reply(s["id"], "Can it turn off automatically?")
    _, messages = c.chat.backend.calls[-1]
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]


def test_followup_retrieval_uses_previous_question(components):
    c = components
    s = c.store.create_session("u1")
    c.chat.reply(s["id"], "How do I set up a guest network?")
    r = c.chat.reply(s["id"], "Can it switch off automatically?")
    ret = [sp for sp in c.store.trace(r["trace_id"]) if sp["kind"] == "retrieval"][0]
    assert ret["output"]["docs"][0]["id"].startswith("guest-network")


def test_backend_failure_is_traced_and_user_gets_fallback(store, kb):
    def boom(system, messages):
        raise RuntimeError("upstream 529")

    chat = ChatService(store, FakeBackend(boom), kb)
    s = store.create_session("u1")
    r = chat.reply(s["id"], "How do I reset?")
    assert r["assistant_message"]["content"] == FALLBACK_REPLY
    llm = [sp for sp in store.trace(r["trace_id"]) if sp["kind"] == "llm"][0]
    assert "upstream 529" in llm["error"]
    assert "ERROR" in render_trace(store.trace(r["trace_id"]))
