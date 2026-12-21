"""SQLite persistence. One connection per Store; safe for a single-process app."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    last_surveyed_at REAL
);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    started_at REAL NOT NULL,
    last_active_at REAL NOT NULL,
    ended_at REAL
);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    role TEXT NOT NULL CHECK (role IN ('user','assistant')),
    content TEXT NOT NULL,
    turn_index INTEGER NOT NULL,
    trace_id TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_messages_session ON messages(session_id, turn_index);
CREATE TABLE IF NOT EXISTS spans (
    id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL,
    parent_id TEXT,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    input_json TEXT,
    output_json TEXT,
    started_at REAL NOT NULL,
    latency_ms REAL,
    tokens_in INTEGER,
    tokens_out INTEGER,
    error TEXT
);
CREATE INDEX IF NOT EXISTS ix_spans_trace ON spans(trace_id, started_at);
CREATE TABLE IF NOT EXISTS surveys (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    user_id TEXT NOT NULL REFERENCES users(id),
    trigger TEXT NOT NULL,
    covers_turns TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','answered','dismissed')),
    created_at REAL NOT NULL,
    answered_at REAL
);
CREATE TABLE IF NOT EXISTS survey_responses (
    survey_id TEXT PRIMARY KEY REFERENCES surveys(id),
    answered TEXT NOT NULL CHECK (answered IN ('yes','partly','no')),
    rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
    comment TEXT
);
CREATE TABLE IF NOT EXISTS judgments (
    id TEXT PRIMARY KEY,
    message_id TEXT NOT NULL REFERENCES messages(id),
    judge_model TEXT NOT NULL,
    rubric_version TEXT NOT NULL,
    scores_json TEXT,
    overall REAL,
    resolved TEXT,
    rationale TEXT,
    error TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_judgments_message ON judgments(message_id, rubric_version);
"""


def new_id() -> str:
    return uuid.uuid4().hex


def _row(r: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(r) if r is not None else None


class Store:
    def __init__(self, path: str = "judgebot.db"):
        self.path = path
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(SCHEMA)

    # -- low level -------------------------------------------------------
    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, tuple(params))

    def one(self, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
        return _row(self.execute(sql, params).fetchone())

    def all(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self.execute(sql, params).fetchall()]

    def close(self) -> None:
        self._conn.close()

    # -- users / sessions --------------------------------------------------
    def ensure_user(self, user_id: str) -> dict[str, Any]:
        self.execute(
            "INSERT OR IGNORE INTO users(id, created_at) VALUES (?, ?)", (user_id, time.time())
        )
        return self.one("SELECT * FROM users WHERE id = ?", (user_id,))  # type: ignore[return-value]

    def create_session(self, user_id: str, now: float | None = None) -> dict[str, Any]:
        self.ensure_user(user_id)
        now = now if now is not None else time.time()
        sid = new_id()
        self.execute(
            "INSERT INTO sessions(id, user_id, started_at, last_active_at) VALUES (?,?,?,?)",
            (sid, user_id, now, now),
        )
        return self.get_session(sid)  # type: ignore[return-value]

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM sessions WHERE id = ?", (session_id,))

    def touch_session(self, session_id: str, now: float | None = None) -> None:
        self.execute(
            "UPDATE sessions SET last_active_at = ? WHERE id = ?",
            (now if now is not None else time.time(), session_id),
        )

    def end_session(self, session_id: str, now: float | None = None) -> None:
        self.execute(
            "UPDATE sessions SET ended_at = COALESCE(ended_at, ?) WHERE id = ?",
            (now if now is not None else time.time(), session_id),
        )

    # -- messages -------------------------------------------------------
    def add_message(
        self, session_id: str, role: str, content: str, trace_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            n = self.one(
                "SELECT COALESCE(MAX(turn_index), -1) AS n FROM messages WHERE session_id = ?",
                (session_id,),
            )["n"]  # type: ignore[index]
            mid = new_id()
            self.execute(
                "INSERT INTO messages(id, session_id, role, content, turn_index, trace_id, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (mid, session_id, role, content, n + 1, trace_id,
                 now if now is not None else time.time()),
            )
        return self.one("SELECT * FROM messages WHERE id = ?", (mid,))  # type: ignore[return-value]

    def history(self, session_id: str, up_to_turn: int | None = None) -> list[dict[str, Any]]:
        if up_to_turn is None:
            return self.all(
                "SELECT * FROM messages WHERE session_id = ? ORDER BY turn_index", (session_id,)
            )
        return self.all(
            "SELECT * FROM messages WHERE session_id = ? AND turn_index <= ? ORDER BY turn_index",
            (session_id, up_to_turn),
        )

    def get_message(self, message_id: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM messages WHERE id = ?", (message_id,))

    # -- spans ------------------------------------------------------------
    def add_span(self, span: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO spans(id, trace_id, parent_id, kind, name, input_json, output_json,"
                " started_at, latency_ms, tokens_in, tokens_out, error)"
                " VALUES (:id,:trace_id,:parent_id,:kind,:name,:input_json,:output_json,"
                " :started_at,:latency_ms,:tokens_in,:tokens_out,:error)",
                span,
            )

    def trace(self, trace_id: str) -> list[dict[str, Any]]:
        rows = self.all("SELECT * FROM spans WHERE trace_id = ? ORDER BY started_at", (trace_id,))
        for r in rows:
            r["input"] = json.loads(r.pop("input_json") or "null")
            r["output"] = json.loads(r.pop("output_json") or "null")
        return rows

    # -- surveys -----------------------------------------------------------
    def create_survey(
        self, session_id: str, user_id: str, trigger: str, covers_turns: list[int],
        now: float | None = None,
    ) -> dict[str, Any]:
        sid = new_id()
        self.execute(
            "INSERT INTO surveys(id, session_id, user_id, trigger, covers_turns, status, created_at)"
            " VALUES (?,?,?,?,?, 'pending', ?)",
            (sid, session_id, user_id, trigger, json.dumps(covers_turns),
             now if now is not None else time.time()),
        )
        return self.get_survey(sid)  # type: ignore[return-value]

    def get_survey(self, survey_id: str) -> dict[str, Any] | None:
        s = self.one("SELECT * FROM surveys WHERE id = ?", (survey_id,))
        if s:
            s["covers_turns"] = json.loads(s["covers_turns"])
        return s

    def surveys_for_session(self, session_id: str) -> list[dict[str, Any]]:
        rows = self.all(
            "SELECT * FROM surveys WHERE session_id = ? ORDER BY created_at", (session_id,)
        )
        for r in rows:
            r["covers_turns"] = json.loads(r["covers_turns"])
        return rows

    def answer_survey(
        self, survey_id: str, answered: str, rating: int, comment: str | None,
        now: float | None = None,
    ) -> None:
        now = now if now is not None else time.time()
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.execute(
                    "INSERT INTO survey_responses(survey_id, answered, rating, comment)"
                    " VALUES (?,?,?,?)",
                    (survey_id, answered, rating, comment),
                )
                self._conn.execute(
                    "UPDATE surveys SET status='answered', answered_at=? WHERE id=?",
                    (now, survey_id),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def dismiss_survey(self, survey_id: str, now: float | None = None) -> None:
        self.execute(
            "UPDATE surveys SET status='dismissed', answered_at=? WHERE id=? AND status='pending'",
            (now if now is not None else time.time(), survey_id),
        )

    def mark_user_surveyed(self, user_id: str, now: float | None = None) -> None:
        self.execute(
            "UPDATE users SET last_surveyed_at = ? WHERE id = ?",
            (now if now is not None else time.time(), user_id),
        )

    # -- judgments ---------------------------------------------------------
    def add_judgment(self, j: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO judgments(id, message_id, judge_model, rubric_version, scores_json,"
                " overall, resolved, rationale, error, created_at)"
                " VALUES (:id,:message_id,:judge_model,:rubric_version,:scores_json,"
                " :overall,:resolved,:rationale,:error,:created_at)",
                j,
            )

    def ungraded_assistant_messages(
        self, rubric_version: str, limit: int = 100, max_attempts: int | None = None,
    ) -> list[dict]:
        """Assistant messages with no successful judgment.

        With `max_attempts`, messages that already failed that many times are left
        out, so a turn the judge cannot grade is not retried on every pass.
        """
        sql = (
            "SELECT m.* FROM messages m WHERE m.role='assistant' AND NOT EXISTS ("
            " SELECT 1 FROM judgments j WHERE j.message_id = m.id AND j.rubric_version = ?"
            " AND j.error IS NULL)"
        )
        params: list[Any] = [rubric_version]
        if max_attempts is not None:
            sql += (
                " AND (SELECT COUNT(*) FROM judgments f WHERE f.message_id = m.id"
                " AND f.rubric_version = ? AND f.error IS NOT NULL) < ?"
            )
            params += [rubric_version, max_attempts]
        sql += " ORDER BY m.created_at LIMIT ?"
        params.append(limit)
        return self.all(sql, tuple(params))

    def judgments_for(self, message_id: str, rubric_version: str) -> list[dict[str, Any]]:
        rows = self.all(
            "SELECT * FROM judgments WHERE message_id = ? AND rubric_version = ? AND error IS NULL"
            " ORDER BY created_at DESC",
            (message_id, rubric_version),
        )
        for r in rows:
            r["scores"] = json.loads(r.pop("scores_json") or "{}")
        return rows
