"""Wiring: build components from env, expose a FastAPI app, run the grading worker."""

from __future__ import annotations

import logging
import os
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib import resources
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from .calibration import build_report
from .chatbot import ChatService, fake_chat_responder
from .judge import RUBRIC_VERSION, Judge, fake_judge_responder
from .kb import KnowledgeBase
from .llm import backend_from_env
from .store import Store
from .survey import QUESTIONS, SurveyConfig, SurveyPolicy

log = logging.getLogger("judgebot")

DEFAULT_CHAT_MODEL = "claude-haiku-5-5"
DEFAULT_JUDGE_MODEL = "claude-sonnet-5-5"


@dataclass
class Components:
    store: Store
    chat: ChatService
    judge: Judge
    policy: SurveyPolicy


def build_components(db: str | None = None, survey: SurveyConfig | None = None) -> Components:
    store = Store(db or os.environ.get("JUDGEBOT_DB", "judgebot.db"))
    kb = KnowledgeBase.from_dir(os.environ.get("JUDGEBOT_KB_DIR"))
    chat_backend = backend_from_env("JUDGEBOT_CHAT", DEFAULT_CHAT_MODEL, fake_chat_responder)
    judge_backend = backend_from_env("JUDGEBOT_JUDGE", DEFAULT_JUDGE_MODEL, fake_judge_responder)
    if survey is None:
        survey = SurveyConfig(
            every_n_turns=int(os.environ.get("JUDGEBOT_SURVEY_EVERY", 3)),
            idle_timeout_s=float(os.environ.get("JUDGEBOT_IDLE_TIMEOUT_S", 1800)),
            cooldown_s=float(os.environ.get("JUDGEBOT_SURVEY_COOLDOWN_S", 86400)),
            sample_rate=float(os.environ.get("JUDGEBOT_SURVEY_SAMPLE_RATE", 1.0)),
        )
    return Components(
        store=store,
        chat=ChatService(store, chat_backend, kb),
        judge=Judge(store, judge_backend),
        policy=SurveyPolicy(store, survey),
    )


class GradingWorker:
    """Background loop: grade new turns and close idle sessions every `interval_s`."""

    def __init__(self, c: Components, interval_s: float):
        self.c, self.interval_s = c, interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> dict:
        swept = self.c.policy.sweep_idle()
        res = self.c.judge.grade_pending()
        return {**res, "sessions_closed_with_survey": len(swept)}

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_s):
            try:
                r = self.run_once()
                if r["graded"] or r["failed"]:
                    log.info("grading pass: %s", r)
            except Exception:  # keep the worker alive
                log.exception("grading pass failed")

    def start(self) -> None:
        if self.interval_s > 0:
            self._thread = threading.Thread(target=self._loop, daemon=True, name="grader")
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)


# -- request bodies ------------------------------------------------------------
class NewSession(BaseModel):
    user_id: str = Field(min_length=1, max_length=128)


class NewMessage(BaseModel):
    content: str = Field(min_length=1, max_length=4000)


class SurveyAnswer(BaseModel):
    answered: Literal["yes", "partly", "no"]
    rating: int = Field(ge=1, le=5)
    comment: str | None = Field(default=None, max_length=2000)


def create_app(c: Components | None = None, grade_interval_s: float = 60.0) -> FastAPI:
    c = c or build_components()
    worker = GradingWorker(c, grade_interval_s)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        worker.start()
        yield
        worker.stop()

    app = FastAPI(title="judgebot", lifespan=lifespan)
    app.state.components = c
    app.state.worker = worker

    def _session(sid: str) -> dict:
        s = c.store.get_session(sid)
        if s is None:
            raise HTTPException(404, "session not found")
        return s

    def _survey_view(s: dict | None) -> dict | None:
        if not s:
            return None
        return {"id": s["id"], "trigger": s["trigger"], "status": s["status"],
                "covers_turns": s["covers_turns"], "questions": QUESTIONS}

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return resources.files("judgebot").joinpath("static/index.html").read_text("utf-8")

    @app.post("/api/sessions")
    def new_session(body: NewSession) -> dict:
        s = c.store.create_session(body.user_id)
        return {"session": s}

    @app.get("/api/sessions/{sid}")
    def get_session(sid: str) -> dict:
        s = _session(sid)
        return {"session": s, "messages": c.store.history(sid),
                "surveys": c.store.surveys_for_session(sid)}

    @app.post("/api/sessions/{sid}/messages")
    def post_message(sid: str, body: NewMessage) -> dict:
        _session(sid)
        idle_survey = c.policy.check_idle(sid)
        s = _session(sid)
        if s["ended_at"] is not None:
            raise HTTPException(
                409, {"error": "session_ended",
                      "survey": _survey_view(idle_survey or c.policy.pending(sid))},
            )
        r = c.chat.reply(sid, body.content)
        survey = c.policy.after_reply(sid)
        return {"reply": r["assistant_message"], "trace_id": r["trace_id"],
                "survey": _survey_view(survey)}

    @app.post("/api/sessions/{sid}/end")
    def end_session(sid: str) -> dict:
        _session(sid)
        return {"survey": _survey_view(c.policy.end_session(sid))}

    @app.post("/api/surveys/{survey_id}/response")
    def answer(survey_id: str, body: SurveyAnswer) -> dict:
        try:
            s = c.policy.respond(survey_id, body.answered, body.rating, body.comment)
        except KeyError:
            raise HTTPException(404, "survey not found")
        except ValueError as e:
            raise HTTPException(409, str(e))
        return {"survey": s}

    @app.post("/api/surveys/{survey_id}/dismiss")
    def dismiss(survey_id: str) -> dict:
        if c.store.get_survey(survey_id) is None:
            raise HTTPException(404, "survey not found")
        c.policy.dismiss(survey_id)
        return {"survey": c.store.get_survey(survey_id)}

    @app.get("/api/traces/{trace_id}")
    def trace(trace_id: str) -> dict:
        spans = c.store.trace(trace_id)
        if not spans:
            raise HTTPException(404, "trace not found")
        return {"trace_id": trace_id, "spans": spans}

    @app.get("/api/messages/{mid}/judgments")
    def judgments(mid: str) -> dict:
        if c.store.get_message(mid) is None:
            raise HTTPException(404, "message not found")
        return {"judgments": c.store.judgments_for(mid, RUBRIC_VERSION)}

    @app.post("/api/admin/grade")
    def grade_now() -> dict:
        return worker.run_once()

    @app.get("/api/report")
    def report(aggregate: Literal["worst", "last"] = "worst") -> dict:
        return build_report(c.store, aggregate=aggregate)

    return app
