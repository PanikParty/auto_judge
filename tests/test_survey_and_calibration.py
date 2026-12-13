import pytest

from judgebot.calibration import build_report, cohen_kappa, format_report, spearman
from judgebot.simulate import run_simulation
from judgebot.survey import SurveyConfig, SurveyPolicy

T0 = 1_800_000_000.0
DAY = 86400


def _turns(c, sid, n, t0=T0):
    out = None
    for i in range(n):
        c.chat.reply(sid, "How do I factory reset my node?")
        c.store.touch_session(sid, now=t0 + i)
        out = c.policy.after_reply(sid, now=t0 + i)
    return out


def test_survey_after_n_turns(components):
    c = components
    s = c.store.create_session("u1", now=T0)
    assert _turns(c, s["id"], 2) is None
    sv = _turns(c, s["id"], 1)
    assert sv and sv["trigger"] == "turn_count" and sv["covers_turns"] == [1, 3, 5]


def test_pending_survey_is_returned_not_duplicated(components):
    c = components
    s = c.store.create_session("u1", now=T0)
    first = _turns(c, s["id"], 3)
    again = _turns(c, s["id"], 1)
    assert again["id"] == first["id"]
    assert len(c.store.surveys_for_session(s["id"])) == 1


def test_cooldown_blocks_second_survey_same_day(components):
    c = components
    s1 = c.store.create_session("u1", now=T0)
    sv = _turns(c, s1["id"], 3)
    c.policy.respond(sv["id"], "yes", 5, now=T0 + 10)
    s2 = c.store.create_session("u1", now=T0 + 3600)
    assert _turns(c, s2["id"], 3, t0=T0 + 3600) is None
    assert c.policy.end_session(s2["id"], now=T0 + 3700) is None
    s3 = c.store.create_session("u1", now=T0 + 2 * DAY)
    assert _turns(c, s3["id"], 3, t0=T0 + 2 * DAY) is not None


def test_dismiss_counts_toward_cooldown(components):
    c = components
    s = c.store.create_session("u1", now=T0)
    sv = _turns(c, s["id"], 3)
    c.policy.dismiss(sv["id"], now=T0 + 5)
    assert _turns(c, s["id"], 3, t0=T0 + 10) is None


def test_session_end_surveys_uncovered_turns(components):
    c = components
    s = c.store.create_session("u1", now=T0)
    _turns(c, s["id"], 2)
    sv = c.policy.end_session(s["id"], now=T0 + 100)
    assert sv["trigger"] == "session_end" and sv["covers_turns"] == [1, 3]


def test_idle_session_is_closed_and_surveyed(components):
    c = components
    s = c.store.create_session("u1", now=T0)
    _turns(c, s["id"], 1)
    assert c.policy.check_idle(s["id"], now=T0 + 60) is None
    sv = c.policy.check_idle(s["id"], now=T0 + 10_000)
    assert sv["trigger"] == "session_end"
    assert c.store.get_session(s["id"])["ended_at"] is not None


def test_sampling_is_stable_per_session(store):
    p = SurveyPolicy(store, SurveyConfig(sample_rate=0.3))
    ids = [f"s{i}" for i in range(2000)]
    picks = [p._in_sample(i) for i in ids]
    assert picks == [p._in_sample(i) for i in ids]          # stable
    assert 0.25 < sum(picks) / len(picks) < 0.35             # roughly the rate


def test_respond_validates(components):
    c = components
    s = c.store.create_session("u1", now=T0)
    sv = _turns(c, s["id"], 3)
    with pytest.raises(ValueError):
        c.policy.respond(sv["id"], "maybe", 3)
    with pytest.raises(ValueError):
        c.policy.respond(sv["id"], "yes", 9)
    c.policy.respond(sv["id"], "yes", 4, "  ")
    with pytest.raises(ValueError, match="already answered"):
        c.policy.respond(sv["id"], "yes", 4)


def test_stats():
    assert spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    assert spearman([1, 1, 1], [1, 2, 3]) is None
    assert cohen_kappa(["yes", "no", "yes"], ["yes", "no", "yes"]) == pytest.approx(1.0)
    assert cohen_kappa(["yes", "no"], ["no", "yes"]) < 0


def test_report_joins_judgments_to_surveys(components):
    c = components
    s = c.store.create_session("u1", now=T0)
    _turns(c, s["id"], 2)
    c.chat.reply(s["id"], "Does Beacon support WPA3 encryption?")    # out of scope
    sv = c.policy.after_reply(s["id"], now=T0 + 5)
    c.policy.respond(sv["id"], "yes", 5, now=T0 + 6)                 # user disagrees
    c.judge.grade_pending()
    rep = build_report(c.store)
    a = rep["agreement"]
    assert a["pairs"] == 1
    assert a["confusion_judge_rows_user_cols"]["no"]["yes"] == 1   # worst-turn aggregate
    assert len(rep["disagreements"]) == 1
    last = build_report(c.store, aggregate="last")
    assert last["agreement"]["confusion_judge_rows_user_cols"]["no"]["yes"] == 1
    assert "Confusion" in format_report(rep)


def test_ungraded_surveys_are_skipped(components):
    c = components
    s = c.store.create_session("u1", now=T0)
    sv = _turns(c, s["id"], 3)
    c.policy.respond(sv["id"], "yes", 5, now=T0 + 5)
    assert build_report(c.store)["agreement"]["pairs"] == 0


def test_partially_graded_surveys_wait_for_all_covered_turns(components):
    c = components
    s = c.store.create_session("u1", now=T0)
    sv = _turns(c, s["id"], 3)
    assert sv is not None
    assert sv["covers_turns"] == [1, 3, 5]
    c.policy.respond(sv["id"], "yes", 5, now=T0 + 5)
    msgs = [m for m in c.store.history(s["id"]) if m["role"] == "assistant"]

    # One of three covered turns is not enough: the user rated the whole
    # conversation, so a partial aggregate would manufacture an agreement pair.
    c.judge.grade_message(msgs[0]["id"])
    rep = build_report(c.store)
    assert rep["agreement"]["pairs"] == 0
    assert rep["agreement"]["pairs_pending"] == 1
    assert rep["agreement"]["resolved_exact"] is None

    for m in msgs[1:]:
        c.judge.grade_message(m["id"])
    rep = build_report(c.store)
    assert rep["agreement"]["pairs"] == 1
    assert rep["agreement"]["pairs_pending"] == 0


def test_simulation_end_to_end(components):
    c = components
    stats = run_simulation(c, users=15, seed=3)
    assert stats["answered"] > 5
    c.judge.grade_pending(10_000)
    rep = build_report(c.store)
    assert rep["agreement"]["pairs"] == stats["answered"]
    assert rep["judge"]["judge_failures"] == 0
    # the stand-in judge should beat chance against simulated users
    assert rep["agreement"]["resolved_kappa"] > 0.2
