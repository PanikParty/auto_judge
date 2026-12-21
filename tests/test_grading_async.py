import time

from fastapi.testclient import TestClient

from judgebot.app import create_app
from judgebot.judge import RUBRIC_VERSION, Judge
from judgebot.llm import FakeBackend


def test_grade_endpoint_returns_immediately_and_grades_in_background(components):
    c = components
    app = create_app(c, grade_interval_s=0)
    with TestClient(app) as client:
        sid = client.post("/api/sessions", json={"user_id": "u"}).json()["session"]["id"]
        client.post(f"/api/sessions/{sid}/messages", json={"content": "How do I factory reset a node?"})
        r = client.post("/api/admin/grade")
        assert r.status_code == 202 and r.json()["status"] in {"started", "already_running"}
        for _ in range(100):
            st = client.get("/api/admin/grade").json()
            if not st["running"] and st["last_result"]:
                break
            time.sleep(0.05)
        assert st["last_result"]["graded"] == 1


def test_grade_now_while_pass_running_is_not_started_twice(components):
    app = create_app(components, grade_interval_s=0)
    worker = app.state.worker
    with worker._pass_lock:
        with TestClient(app) as client:
            assert client.post("/api/admin/grade").json()["status"] == "already_running"
            assert client.get("/api/admin/grade").json()["running"] is True


def test_failed_turns_stop_being_retried_after_max_attempts(components):
    c = components
    bad = Judge(c.store, FakeBackend(lambda s, m: "{}"))
    s = c.store.create_session("u1")
    c.chat.reply(s["id"], "How do I reset?")
    for _ in range(3):
        assert bad.grade_pending(max_attempts=3) == {"graded": 0, "failed": 1}
    assert bad.grade_pending(max_attempts=3) == {"graded": 0, "failed": 0}
    # still listed without a cap, so an operator can force a regrade
    assert c.store.ungraded_assistant_messages(RUBRIC_VERSION)
