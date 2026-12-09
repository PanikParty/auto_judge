"""judgebot CLI: serve | grade | report | simulate | show"""

from __future__ import annotations

import argparse
import json
import logging
import sys

from .app import build_components, create_app
from .calibration import build_report, format_report
from .judge import RUBRIC_VERSION
from .tracing import render_trace


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="judgebot")
    p.add_argument("--db", default=None, help="SQLite path (default: $JUDGEBOT_DB or judgebot.db)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the chat API and web UI")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--grade-interval", type=float, default=60.0,
                   help="seconds between background grading passes (0 disables)")

    g = sub.add_parser("grade", help="grade all ungraded assistant turns now")
    g.add_argument("--limit", type=int, default=1000)

    r = sub.add_parser("report", help="judge vs. user calibration report")
    r.add_argument("--aggregate", choices=["worst", "last"], default="worst")
    r.add_argument("--json", action="store_true")

    m = sub.add_parser("simulate", help="generate simulated sessions and survey answers")
    m.add_argument("--users", type=int, default=25)
    m.add_argument("--seed", type=int, default=7)
    m.add_argument("--grade", action="store_true", help="grade and print the report afterwards")

    sh = sub.add_parser("show", help="print a session with traces and judgments")
    sh.add_argument("session_id")

    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    c = build_components(a.db)

    if a.cmd == "serve":
        import uvicorn

        uvicorn.run(create_app(c, a.grade_interval), host=a.host, port=a.port)
        return 0

    if a.cmd == "grade":
        print(json.dumps(c.judge.grade_pending(a.limit)))
        return 0

    if a.cmd == "report":
        rep = build_report(c.store, aggregate=a.aggregate)
        print(json.dumps(rep, indent=2) if a.json else format_report(rep))
        return 0

    if a.cmd == "simulate":
        from .simulate import run_simulation

        print(json.dumps(run_simulation(c, users=a.users, seed=a.seed)))
        if a.grade:
            print(json.dumps(c.judge.grade_pending(100000)))
            print()
            print(format_report(build_report(c.store)))
        return 0

    if a.cmd == "show":
        sess = c.store.get_session(a.session_id)
        if not sess:
            print("session not found", file=sys.stderr)
            return 1
        for msg in c.store.history(a.session_id):
            print(f"\n{msg['role'].upper()} [{msg['turn_index']}]: {msg['content']}")
            if msg["role"] == "assistant":
                if msg["trace_id"]:
                    print(render_trace(c.store.trace(msg["trace_id"])))
                for j in c.store.judgments_for(msg["id"], RUBRIC_VERSION)[:1]:
                    print(f"  JUDGE {j['judge_model']}: overall {j['overall']}, "
                          f"resolved {j['resolved']}, {j['scores']}\n  {j['rationale']}")
        for sv in c.store.surveys_for_session(a.session_id):
            resp = c.store.one("SELECT * FROM survey_responses WHERE survey_id=?", (sv["id"],))
            print(f"\nSURVEY {sv['trigger']} covers {sv['covers_turns']}: {sv['status']}"
                  + (f" -> {resp['answered']}, {resp['rating']}/5 {resp['comment'] or ''}"
                     if resp else ""))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
