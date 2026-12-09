"""Simulated users: generate sessions and survey answers to exercise the pipeline.

Each question has a ground truth: the phrase a correct answer must contain, or
None when the docs don't cover it. Simulated users answer surveys from that
ground truth (with noise), independently of the judge, so the calibration report
measures something real about the judge — even the offline heuristic one.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

from .app import Components

DAY = 86400.0


@dataclass
class Q:
    text: str
    must_contain: str | None  # None: not covered by the docs


QUESTIONS = [
    Q("How do I factory reset my Beacon node?", "15 seconds"),
    Q("What does an amber light on a satellite mean?", "weak"),
    Q("How do I turn on a guest network for visitors?", "Guest Network"),
    Q("Can I turn off automatic firmware updates?", "cannot be turned off"),
    Q("How do I pause my kids' internet at bedtime?", "bedtime"),
    Q("How long is the warranty on Beacon hardware?", "two years"),
    Q("How far apart should I place satellite nodes?", "two rooms"),
    Q("My internet is slow, what should I check first?", "speed test"),
    Q("Does resetting a satellite delete my parental controls?", "only removes that satellite"),
    Q("Does Beacon support WPA3 encryption?", None),
    Q("Can I run my own VPN server on the Beacon?", None),
    Q("How do I change my Wi-Fi password later?", None),
    Q("Is there a per-guest speed limit on the guest network?", "no per-guest speed limit"),
]


def _user_verdict(q: Q, reply: str, rng: random.Random) -> tuple[str, int, str | None]:
    if q.must_contain is None:
        answered, rating, comment = "no", rng.choice([2, 3]), "It couldn't answer my question."
    elif q.must_contain.lower() in reply.lower():
        answered, rating, comment = "yes", rng.choice([4, 5, 5]), None
    else:
        answered, rating, comment = "no", rng.choice([1, 2]), "That didn't answer what I asked."
    if rng.random() < 0.12:  # humans are noisy
        answered = rng.choice(["yes", "partly", "no"])
        rating = max(1, min(5, rating + rng.choice([-2, -1, 1, 2])))
        comment = None
    return answered, rating, comment


def run_simulation(
    c: Components, users: int = 25, sessions_per_user: tuple[int, int] = (1, 3),
    turns_per_session: tuple[int, int] = (1, 5), dismiss_rate: float = 0.2, seed: int = 7,
    start: float = 1_800_000_000.0,
) -> dict[str, int]:
    rng = random.Random(seed)
    stats = {"sessions": 0, "turns": 0, "surveys_shown": 0, "answered": 0, "dismissed": 0}

    def handle(survey: dict | None, asked: list[tuple[Q, str]], now: float) -> None:
        if not survey or survey["status"] != "pending":
            return
        stats["surveys_shown"] += 1
        if rng.random() < dismiss_rate:
            c.policy.dismiss(survey["id"], now=now)
            stats["dismissed"] += 1
            return
        covered = set(survey["covers_turns"])
        relevant = [(q, r) for i, (q, r) in enumerate(asked) if 2 * i + 1 in covered] or asked
        verdicts = [_user_verdict(q, r, rng) for q, r in relevant]
        order = {"no": 0, "partly": 1, "yes": 2}
        answered = min((v[0] for v in verdicts), key=order.__getitem__)
        rating = round(sum(v[1] for v in verdicts) / len(verdicts))
        if answered == "no":
            rating = min(rating, 3)  # an unanswered question caps how happy anyone is
        comment = next((v[2] for v in verdicts if v[2]), None)
        c.policy.respond(survey["id"], answered, rating, comment, now=now)
        stats["answered"] += 1

    for u in range(users):
        user_id = f"sim-user-{u:03d}"
        day = 0.0
        for _ in range(rng.randint(*sessions_per_user)):
            day += rng.choice([0.5, 1.0, 2.0, 3.0])
            now = start + day * DAY
            sess = c.store.create_session(user_id, now=now)
            stats["sessions"] += 1
            asked: list[tuple[Q, str]] = []
            for _t in range(rng.randint(*turns_per_session)):
                q = rng.choice(QUESTIONS)
                r = c.chat.reply(sess["id"], q.text)
                asked.append((q, r["assistant_message"]["content"]))
                stats["turns"] += 1
                now += 60
                c.store.touch_session(sess["id"], now=now)
                handle(c.policy.after_reply(sess["id"], now=now), asked, now)
            handle(c.policy.end_session(sess["id"], now=now + 30), asked, now + 30)
    return stats
