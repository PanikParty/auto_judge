"""When to ask users how we did, and recording their answers.

Triggers
  turn_count   every N assistant turns not yet covered by a survey
  session_end  session ended explicitly or went idle, with uncovered turns

Guards
  per-user cooldown   asking (even if dismissed) starts the cooldown
  session sampling    a stable hash of the session id decides if it is surveyed,
                      so a session is either in the sample or not (no re-rolling
                      every turn, which would bias toward long sessions)
  one pending survey per session
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Any

from .store import Store

QUESTIONS = [
    {"id": "answered", "text": "Did we answer your question?", "type": "choice",
     "options": ["yes", "partly", "no"]},
    {"id": "rating", "text": "How would you rate this conversation?", "type": "scale",
     "min": 1, "max": 5},
    {"id": "comment", "text": "Anything we could have done better?", "type": "text",
     "optional": True},
]


@dataclass
class SurveyConfig:
    every_n_turns: int = 3
    idle_timeout_s: float = 30 * 60
    cooldown_s: float = 24 * 3600
    sample_rate: float = 1.0


class SurveyPolicy:
    def __init__(self, store: Store, config: SurveyConfig | None = None):
        self.store = store
        self.cfg = config or SurveyConfig()

    # -- helpers ------------------------------------------------------------
    def _in_sample(self, session_id: str) -> bool:
        if self.cfg.sample_rate >= 1.0:
            return True
        h = int(hashlib.sha256(session_id.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
        return h < self.cfg.sample_rate

    def _user_eligible(self, user_id: str, now: float) -> bool:
        u = self.store.one("SELECT last_surveyed_at FROM users WHERE id = ?", (user_id,))
        last = u["last_surveyed_at"] if u else None
        return last is None or now - last >= self.cfg.cooldown_s

    def _uncovered_turns(self, session_id: str) -> list[int]:
        covered: set[int] = set()
        for s in self.store.surveys_for_session(session_id):
            covered.update(s["covers_turns"])
        rows = self.store.all(
            "SELECT turn_index FROM messages WHERE session_id = ? AND role = 'assistant'"
            " ORDER BY turn_index", (session_id,),
        )
        return [r["turn_index"] for r in rows if r["turn_index"] not in covered]

    def pending(self, session_id: str) -> dict[str, Any] | None:
        for s in self.store.surveys_for_session(session_id):
            if s["status"] == "pending":
                return s
        return None

    def _maybe_create(self, session: dict, trigger: str, min_turns: int, now: float):
        if self.pending(session["id"]):
            return None
        if not self._in_sample(session["id"]) or not self._user_eligible(session["user_id"], now):
            return None
        turns = self._uncovered_turns(session["id"])
        if len(turns) < min_turns:
            return None
        s = self.store.create_survey(session["id"], session["user_id"], trigger, turns, now=now)
        self.store.mark_user_surveyed(session["user_id"], now=now)
        return s

    # -- triggers -------------------------------------------------------------
    def after_reply(self, session_id: str, now: float | None = None) -> dict[str, Any] | None:
        """Call after each assistant reply. Returns a survey to show, if one is due."""
        now = now if now is not None else time.time()
        existing = self.pending(session_id)
        if existing:
            return existing
        session = self.store.get_session(session_id)
        return self._maybe_create(session, "turn_count", self.cfg.every_n_turns, now)

    def end_session(self, session_id: str, now: float | None = None) -> dict[str, Any] | None:
        now = now if now is not None else time.time()
        self.store.end_session(session_id, now=now)
        session = self.store.get_session(session_id)
        return self.pending(session_id) or self._maybe_create(session, "session_end", 1, now)

    def check_idle(self, session_id: str, now: float | None = None) -> dict[str, Any] | None:
        """If the session idled past the timeout, end it (and maybe survey). Returns survey."""
        now = now if now is not None else time.time()
        s = self.store.get_session(session_id)
        if s and s["ended_at"] is None and now - s["last_active_at"] > self.cfg.idle_timeout_s:
            return self.end_session(session_id, now=now)
        return None

    def sweep_idle(self, now: float | None = None) -> list[dict[str, Any]]:
        """Periodic job: close idle sessions. Surveys created here are shown on next visit."""
        now = now if now is not None else time.time()
        rows = self.store.all(
            "SELECT id FROM sessions WHERE ended_at IS NULL AND last_active_at < ?",
            (now - self.cfg.idle_timeout_s,),
        )
        out = []
        for r in rows:
            s = self.end_session(r["id"], now=now)
            if s:
                out.append(s)
        return out

    # -- responses ----------------------------------------------------------
    def respond(
        self, survey_id: str, answered: str, rating: int, comment: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        s = self.store.get_survey(survey_id)
        if s is None:
            raise KeyError(survey_id)
        if s["status"] != "pending":
            raise ValueError(f"survey is already {s['status']}")
        if answered not in ("yes", "partly", "no"):
            raise ValueError("answered must be yes|partly|no")
        if not isinstance(rating, int) or not 1 <= rating <= 5:
            raise ValueError("rating must be an integer 1-5")
        self.store.answer_survey(survey_id, answered, rating, (comment or "").strip() or None, now)
        return self.store.get_survey(survey_id)  # type: ignore[return-value]

    def dismiss(self, survey_id: str, now: float | None = None) -> None:
        self.store.dismiss_survey(survey_id, now)
