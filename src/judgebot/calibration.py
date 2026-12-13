"""How far can we trust the judge? Compare it with what users said.

For each answered survey, the judgments of the turns it covers are aggregated
into one judge prediction, then compared with the user's answer.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

from .judge import CRITERIA, RUBRIC_VERSION
from .store import Store

LEVELS = ["no", "partly", "yes"]
_RANK = {v: i for i, v in enumerate(LEVELS)}


def _ranks(xs: list[float]) -> list[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        avg = (i + j) / 2 + 1
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def spearman(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) < 3:
        return None
    rx, ry = _ranks(xs), _ranks(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    vx = sum((a - mx) ** 2 for a in rx) ** 0.5
    vy = sum((b - my) ** 2 for b in ry) ** 0.5
    if vx == 0 or vy == 0:
        return None
    return cov / (vx * vy)


def cohen_kappa(a: list[str], b: list[str]) -> float | None:
    n = len(a)
    if n == 0:
        return None
    po = sum(x == y for x, y in zip(a, b)) / n
    ca, cb = Counter(a), Counter(b)
    pe = sum(ca[k] * cb[k] for k in LEVELS) / (n * n)
    if pe == 1:
        return None
    return (po - pe) / (1 - pe)


def build_report(
    store: Store, rubric_version: str = RUBRIC_VERSION, aggregate: str = "worst",
    disagreement_gap: float = 2.0,
) -> dict[str, Any]:
    """aggregate: how to combine several judged turns into one survey-level prediction.
    'worst' (default) — the session is only as resolved as its weakest turn;
    'last'  — the final turn decides (good when users iterate toward an answer)."""
    surveys = store.all(
        "SELECT s.*, r.answered, r.rating, r.comment FROM surveys s"
        " JOIN survey_responses r ON r.survey_id = s.id WHERE s.status = 'answered'"
        " ORDER BY s.created_at"
    )
    pairs = []
    pairs_pending = 0
    for s in surveys:
        turns = json.loads(s["covers_turns"])
        msgs = store.all(
            f"SELECT * FROM messages WHERE session_id = ? AND role='assistant'"
            f" AND turn_index IN ({','.join('?' * len(turns))}) ORDER BY turn_index",
            (s["session_id"], *turns),
        ) if turns else []
        js = []
        for m in msgs:
            j = store.judgments_for(m["id"], rubric_version)
            if j:
                js.append(j[0])
        if not turns:
            continue  # malformed/legacy row with nothing to compare
        if len(js) < len(turns):
            # The user answered about the whole covered conversation. Aggregating
            # a subset would compare their whole-conversation verdict against a
            # partial judge prediction (and could emit a spurious `yes` agreement
            # from the one turn that happened to be graded first). Wait until the
            # background grader has caught up.
            pairs_pending += 1
            continue
        if aggregate == "last":
            j_res, j_overall = js[-1]["resolved"], js[-1]["overall"]
        else:
            j_res = min((j["resolved"] for j in js), key=lambda v: _RANK[v])
            j_overall = sum(j["overall"] for j in js) / len(js)
        pairs.append({
            "survey_id": s["id"], "session_id": s["session_id"], "trigger": s["trigger"],
            "user_answered": s["answered"], "user_rating": s["rating"],
            "user_comment": s["comment"], "judge_resolved": j_res,
            "judge_overall": round(j_overall, 2), "n_turns": len(js),
            "judge_rationales": [j["rationale"] for j in js],
        })

    confusion = {jr: {u: 0 for u in LEVELS} for jr in LEVELS}
    for p in pairs:
        confusion[p["judge_resolved"]][p["user_answered"]] += 1

    disagreements = [
        p for p in pairs
        if abs(p["judge_overall"] - p["user_rating"]) >= disagreement_gap
        or (p["judge_resolved"] == "yes" and p["user_answered"] == "no")
        or (p["judge_resolved"] == "no" and p["user_answered"] == "yes")
    ]

    # whole-population view of the judge, independent of surveys
    all_j = store.all(
        "SELECT scores_json, overall, resolved FROM judgments WHERE rubric_version = ?"
        " AND error IS NULL", (rubric_version,),
    )
    failed = store.one(
        "SELECT COUNT(*) AS n FROM judgments WHERE rubric_version = ? AND error IS NOT NULL",
        (rubric_version,),
    )["n"]  # type: ignore[index]
    crit_means = {}
    fm: Counter[str] = Counter()
    for c in CRITERIA:
        vals = [json.loads(j["scores_json"])[c] for j in all_j]
        crit_means[c] = round(sum(vals) / len(vals), 2) if vals else None
    for j in all_j:
        fm[json.loads(j["scores_json"]).get("failure_mode", "none")] += 1

    n_surveys = store.one("SELECT COUNT(*) AS n FROM surveys")["n"]  # type: ignore[index]
    n_answered = store.one("SELECT COUNT(*) AS n FROM surveys WHERE status='answered'")["n"]  # type: ignore[index]

    return {
        "rubric_version": rubric_version,
        "aggregate": aggregate,
        "judge": {
            "turns_graded": len(all_j),
            "judge_failures": failed,
            "criteria_means": crit_means,
            "resolved_dist": dict(Counter(j["resolved"] for j in all_j)),
            "failure_modes": dict(fm.most_common()),
        },
        "surveys": {
            "asked": n_surveys,
            "answered": n_answered,
            "response_rate": round(n_answered / n_surveys, 3) if n_surveys else None,
            "user_answered_dist": dict(Counter(s["answered"] for s in surveys)),
            "mean_rating": round(sum(s["rating"] for s in surveys) / len(surveys), 2)
            if surveys else None,
        },
        "agreement": {
            "pairs": len(pairs),
            "pairs_pending": pairs_pending,
            "resolved_exact": round(
                sum(p["judge_resolved"] == p["user_answered"] for p in pairs) / len(pairs), 3
            ) if pairs else None,
            "resolved_kappa": _r(cohen_kappa([p["judge_resolved"] for p in pairs],
                                             [p["user_answered"] for p in pairs])),
            "overall_vs_rating_spearman": _r(spearman([p["judge_overall"] for p in pairs],
                                                      [float(p["user_rating"]) for p in pairs])),
            "confusion_judge_rows_user_cols": confusion,
        },
        "disagreements": disagreements,
    }


def _r(x: float | None) -> float | None:
    return None if x is None else round(x, 3)


def format_report(r: dict[str, Any], max_disagreements: int = 10) -> str:
    j, s, a = r["judge"], r["surveys"], r["agreement"]
    out = [
        f"Judge report (rubric {r['rubric_version']}, aggregate={r['aggregate']})",
        "",
        f"Turns graded: {j['turns_graded']}   judge failures: {j['judge_failures']}",
        "Criteria means: " + ", ".join(f"{k} {v}" for k, v in j["criteria_means"].items()),
        f"Judge resolved: {j['resolved_dist']}",
        f"Failure modes:  {j['failure_modes']}",
        "",
        f"Surveys asked {s['asked']}, answered {s['answered']} "
        f"(response rate {s['response_rate']}), mean rating {s['mean_rating']}",
        f"User answered: {s['user_answered_dist']}",
        "",
        f"Judge vs user on {a['pairs']} surveys"
        f" ({a['pairs_pending']} awaiting full grading):",
        f"  resolved exact agreement {a['resolved_exact']}   Cohen's kappa {a['resolved_kappa']}",
        f"  Spearman(judge overall, user rating) {a['overall_vs_rating_spearman']}",
        "",
        "  Confusion (rows = judge, cols = user):",
        "            " + "".join(f"{u:>8}" for u in LEVELS),
    ]
    for jr in LEVELS:
        row = a["confusion_judge_rows_user_cols"][jr]
        out.append(f"  {jr:>8}  " + "".join(f"{row[u]:>8}" for u in LEVELS))
    d = r["disagreements"]
    out += ["", f"Disagreements for review: {len(d)}"]
    for p in d[:max_disagreements]:
        out.append(
            f"  session {p['session_id'][:8]}  judge {p['judge_resolved']}/{p['judge_overall']}"
            f"  user {p['user_answered']}/{p['user_rating']}"
            + (f"  comment: {p['user_comment']!r}" if p["user_comment"] else "")
        )
        if p["judge_rationales"]:
            out.append(f"      judge: {p['judge_rationales'][-1]}")
    return "\n".join(out)
