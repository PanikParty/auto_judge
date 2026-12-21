import json

import httpx
import pytest
from fastapi.testclient import TestClient

from judgebot.app import create_app
from judgebot.llm import AnthropicBackend, LLMError, OpenAICompatBackend


@pytest.fixture
def client(components):
    with TestClient(create_app(components, grade_interval_s=0)) as cl:
        yield cl


def test_full_flow_over_http(client, components):
    sid = client.post("/api/sessions", json={"user_id": "web-1"}).json()["session"]["id"]
    survey = None
    for q in ["How do I factory reset my node?", "What does amber mean?", "Guest Wi-Fi?"]:
        r = client.post(f"/api/sessions/{sid}/messages", json={"content": q})
        assert r.status_code == 200, r.text
        body = r.json()
        survey = body["survey"]
    assert survey and survey["trigger"] == "turn_count"
    assert [q["id"] for q in survey["questions"]] == ["answered", "rating", "comment"]

    tr = client.get(f"/api/traces/{body['trace_id']}").json()
    assert {s["kind"] for s in tr["spans"]} == {"turn", "retrieval", "llm"}

    ans = client.post(f"/api/surveys/{survey['id']}/response",
                      json={"answered": "yes", "rating": 5, "comment": "great"})
    assert ans.json()["survey"]["status"] == "answered"
    assert client.post(f"/api/surveys/{survey['id']}/response",
                       json={"answered": "yes", "rating": 5}).status_code == 409

    g = client.post("/api/admin/grade?wait=true").json()
    assert g["status"] == "done" and g["graded"] == 3
    j = client.get(f"/api/messages/{body['reply']['id']}/judgments").json()["judgments"]
    assert j and j[0]["rubric_version"] == "v1"

    rep = client.get("/api/report").json()
    assert rep["agreement"]["pairs"] == 1

    sess = client.get(f"/api/sessions/{sid}").json()
    assert len(sess["messages"]) == 6 and len(sess["surveys"]) == 1


def test_validation_and_404s(client):
    assert client.post("/api/sessions", json={"user_id": ""}).status_code == 422
    assert client.post("/api/sessions/nope/messages", json={"content": "hi"}).status_code == 404
    assert client.get("/api/traces/nope").status_code == 404
    sid = client.post("/api/sessions", json={"user_id": "u"}).json()["session"]["id"]
    assert client.post(f"/api/sessions/{sid}/messages", json={"content": ""}).status_code == 422


def test_ended_session_rejects_messages(client):
    sid = client.post("/api/sessions", json={"user_id": "u2"}).json()["session"]["id"]
    client.post(f"/api/sessions/{sid}/messages", json={"content": "How do I reset?"})
    end = client.post(f"/api/sessions/{sid}/end").json()
    assert end["survey"]["trigger"] == "session_end"
    r = client.post(f"/api/sessions/{sid}/messages", json={"content": "hello?"})
    assert r.status_code == 409
    assert r.json()["detail"]["survey"]["id"] == end["survey"]["id"]


def test_index_page_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "Did we answer your question?" in r.text


# -- backends against mock HTTP --------------------------------------------------
def test_anthropic_backend_request_and_parse():
    seen = {}

    def handler(req: httpx.Request):
        seen["url"] = str(req.url)
        seen["headers"] = req.headers
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={
            "model": "claude-x", "content": [{"type": "text", "text": "hello"}],
            "usage": {"input_tokens": 12, "output_tokens": 3}})

    b = AnthropicBackend("claude-x", api_key="k",
                         client=httpx.Client(transport=httpx.MockTransport(handler)))
    c = b.complete("sys", [{"role": "user", "content": "hi"}])
    assert c.text == "hello" and c.tokens_in == 12 and c.tokens_out == 3
    assert seen["url"].endswith("/v1/messages")
    assert seen["headers"]["x-api-key"] == "k"
    assert seen["body"]["system"][0]["cache_control"] == {"type": "ephemeral"}


def test_anthropic_backend_error():
    b = AnthropicBackend("m", api_key="k", client=httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(529, text="overloaded"))))
    with pytest.raises(LLMError, match="529"):
        b.complete("s", [{"role": "user", "content": "x"}])


def test_openai_compat_backend():
    def handler(req: httpx.Request):
        body = json.loads(req.content)
        assert body["messages"][0] == {"role": "system", "content": "sys"}
        return httpx.Response(200, json={
            "model": "llama", "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1}})

    b = OpenAICompatBackend("llama", base_url="http://x/v1",
                            client=httpx.Client(transport=httpx.MockTransport(handler)))
    c = b.complete("sys", [{"role": "user", "content": "hi"}])
    assert c.text == "ok" and c.tokens_in == 5
