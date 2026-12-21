# judgebot — chatbot with trace-based LLM-as-a-judge and user surveys

A reference implementation for a support-style chatbot whose quality is
measured two ways, then cross-checked:

1. **Automated**: an LLM judge grades every assistant turn from the full
   execution trace (retrieval, tool calls, model calls) plus chat history.
2. **Human**: the user is periodically surveyed about whether the system
   answered their question.
3. **Calibration**: judge scores are compared against survey answers so you
   know how far to trust the judge, and where it disagrees with users.

The third piece is the point. A judge you have never checked against humans is
an opinion, not a metric.

## Components

```
            ┌──────────── HTTP API (FastAPI) / web UI ────────────┐
user ──────►│ sessions · messages · survey prompts · responses    │
            └───────┬───────────────────────────┬─────────────────┘
                    │                           │
              ChatService                  SurveyPolicy
         (retrieve → generate)        (when to ask, what to ask)
                    │  Tracer (spans)           │
                    ▼                           ▼
            ┌──────────────── SQLite Store ───────────────────────┐
            │ users · sessions · messages · spans · surveys ·     │
            │ survey_responses · judgments                        │
            └───────┬───────────────────────────┬─────────────────┘
                    │                           │
              Judge (batch worker)        Calibration report
     (history + trace → rubric scores)   (judge vs. human agreement)
```

| Module | Responsibility |
|---|---|
| `store.py` | SQLite schema and queries. One file, no ORM. |
| `tracing.py` | `Tracer` records spans (kind, name, input, output, latency, tokens, error) per turn, nested by `parent_id`. |
| `llm.py` | `LLMBackend` protocol and env-based backend selection: Anthropic, OpenAI-compatible, Lambda proxy, and deterministic fake. |
| `lambda_backend.py` | Dependency-light SigV4 Lambda client; uses EC2 instance-role credentials via IMDSv2 or standard AWS environment credentials. |
| `kb.py` | Tiny knowledge base + keyword retriever, so traces contain a retrieval step the judge can check groundedness against. |
| `chatbot.py` | `ChatService.reply()`: load history → retrieve → generate, all traced. |
| `judge.py` | Rubric, prompt, JSON parsing with one repair retry, per-turn grading, batch grading of ungraded turns. |
| `survey.py` | `SurveyPolicy`: decides when a survey is due; creates and records surveys. |
| `calibration.py` | Agreement between judge and users: correlation, confusion matrix, disagreement list. |
| `api.py` | FastAPI app + static chat page. |
| `simulate.py` | Simulated users producing sessions + survey answers, for demos and tests. |
| `cli.py` | `judgebot serve | grade | report | simulate`. |

## Data model

- **users** — `id`, `created_at`, `last_surveyed_at`
- **sessions** — `id`, `user_id`, `started_at`, `last_active_at`, `ended_at`
- **messages** — `id`, `session_id`, `role`, `content`, `turn_index`, `trace_id`, `created_at`
- **spans** — `id`, `trace_id`, `parent_id`, `kind` (`turn` | `retrieval` | `llm` | `tool`),
  `name`, `input_json`, `output_json`, `started_at`, `latency_ms`, `tokens_in`, `tokens_out`, `error`
- **surveys** — `id`, `session_id`, `user_id`, `trigger`, `covers_turns` (JSON list), `status`
  (`pending` | `answered` | `dismissed`), `created_at`, `answered_at`
- **survey_responses** — `survey_id`, `answered` (`yes`|`partly`|`no`), `rating` (1–5), `comment`
- **judgments** — `id`, `message_id`, `judge_model`, `rubric_version`, `scores_json`,
  `overall` (1–5), `resolved` (`yes`|`partly`|`no`), `rationale`, `created_at`

A *turn* is one user message plus the assistant reply. Its trace id is stored on
the assistant message, so the judge can pull every span for that reply.

## Judge

Input to the judge for one assistant turn:

- chat history up to and including that turn (trimmed to the last N turns)
- the trace for the turn, rendered compactly: retrieved documents with ids,
  model calls with latency/tokens, errors
- the rubric

Rubric (`rubric_version = "v1"`), each criterion 1–5:

| Criterion | Question |
|---|---|
| `relevance` | Does the reply address what the user actually asked? |
| `groundedness` | Is every factual claim supported by retrieved documents? Unsupported specifics score low even if plausible. |
| `completeness` | Does it cover everything needed to act on, without padding? |
| `retrieval_quality` | Did retrieval surface the documents needed? (Diagnoses *where* failure came from.) |
| `tone` | Clear, direct, appropriate. |

Plus `resolved` (`yes`/`partly`/`no`) — the judge's prediction of what the user
would answer on the survey — and `overall` 1–5. Predicting the survey answer
directly is what makes calibration possible.

Design choices:

- **Output is strict JSON**, validated in code. On a parse or validation failure
  the judge gets one repair attempt with the error; then the turn is recorded as
  a judge failure, never silently scored.
- **Judge model and rubric version are stored on every judgment**, so you can
  re-grade with a new rubric and compare without overwriting history.
- **The judge sees the trace, not just the text.** That lets it separate
  "retrieval missed the doc" from "model ignored the doc" — two different fixes.
- **Grading is a batch job**, not on the request path. Users never wait on the judge.

## Surveys

`SurveyPolicy` (all thresholds configurable):

- **Every N assistant turns** in a session (default 3) → trigger `turn_count`.
- **On session end** (explicit end, or idle > timeout when the next request arrives)
  if the session has unsurveyed turns → trigger `session_end`.
- **Per-user cooldown** (default 24h): never ask the same user twice within it.
- **Sampling rate** (default 1.0): set < 1 in production to limit fatigue.
- At most one pending survey per session; dismissing counts toward cooldown.

The survey asks three things: *Did we answer your question?* (yes/partly/no),
*Rating* (1–5), optional comment. Each survey records `covers_turns`, the
assistant turns it is about, so the answer can be joined to judgments.

## Calibration

For each answered survey, take the judge's judgments for the covered turns and
aggregate (`resolved`: worst-case across turns; `overall`: mean). A survey is
only paired once **every** covered turn has a successful judgment: the user
rated the whole conversation, so a partially graded aggregate would compare
their verdict against a subset of the judge's. Surveys still waiting on the
grader are excluded from `agreement.pairs` and counted in
`agreement.pairs_pending`. Report:

- **Resolved agreement**: exact-match rate and a 3×3 confusion matrix (judge vs user)
- **Cohen's kappa** on `resolved`
- **Spearman correlation** between judge `overall` and user `rating`
- **Disagreements**: sessions where |judge overall − user rating| ≥ 2, or
  judge says `yes` and user says `no` — the queue for human review and rubric fixes

## Backends

All model calls go through `LLMBackend.complete(system, messages) -> Completion`.
Chat and judge can use different backends and models (`JUDGEBOT_CHAT_*`,
`JUDGEBOT_JUDGE_*` env vars). Using a stronger model for the judge than for the
chatbot is the usual setup. `FakeBackend` makes the whole system runnable and
testable with no API key.

For the AWS deployment, `terraform/` defines a Lambda model proxy. The EC2
host gets only `lambda:InvokeFunction`; the Lambda execution role alone can
read the provider secret from Secrets Manager and use its KMS key. The
provider key is never present on EC2 or in Terraform state.

## Not in scope (yet)

Auth (user id is passed by the client), streaming replies, pairwise/A-B judging,
multi-judge ensembles, embedding retrieval, Postgres. Each is a contained change
behind an existing interface.
