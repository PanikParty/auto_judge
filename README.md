# judgebot

A support chatbot whose answers are graded two ways, then compared:

- an **LLM judge** grades every assistant turn from its **execution trace**
  (retrieval results, model calls, errors) plus the **chat history**;
- users are **periodically surveyed** ("Did we answer your question?" + 1–5 rating);
- a **calibration report** measures how well the judge agrees with users and lists
  the disagreements to review.

See `DESIGN.md` for the architecture, rubric, survey policy and data model.

## Quick start (offline, no API key)

```bash
pip install -e '.[dev]'
pytest                                   # 37 tests
judgebot --db demo.db simulate --users 40 --grade   # simulated users + report
judgebot --db demo.db serve              # http://127.0.0.1:8000
```

With no key set, both the chatbot and the judge use deterministic stand-ins
(`FakeBackend`). The stand-in judge is a token-overlap heuristic, there only to
exercise the pipeline; its agreement numbers say nothing about a real judge.

With real models (direct provider):

```bash
export ANTHROPIC_API_KEY=...
export JUDGEBOT_CHAT_MODEL=claude-haiku-5-5      # default
export JUDGEBOT_JUDGE_MODEL=claude-sonnet-5-5    # default; use a stronger judge than chatbot
judgebot serve
```

With the AWS Lambda model-key broker (recommended for the EC2 deployment):

```bash
export JUDGEBOT_CHAT_PROVIDER=lambda
export JUDGEBOT_JUDGE_PROVIDER=lambda
export JUDGEBOT_CHAT_MODEL=kimi-k2.6
export JUDGEBOT_JUDGE_MODEL=kimi-k3.1-pro
export JUDGEBOT_CHAT_LAMBDA_FUNCTION=judgebot-model-proxy
export JUDGEBOT_JUDGE_LAMBDA_FUNCTION=judgebot-model-proxy
export JUDGEBOT_CHAT_LAMBDA_REGION=us-east-1
export JUDGEBOT_JUDGE_LAMBDA_REGION=us-east-1
export JUDGEBOT_CHAT_TIMEOUT=180
export JUDGEBOT_JUDGE_TIMEOUT=180
judgebot serve
```

The Lambda backend signs requests with the EC2 instance role via IMDSv2. The
provider key stays in Secrets Manager behind the Lambda. See `terraform/` for
the repeatable KMS, Secrets Manager, Lambda, and IAM deployment.

Local or OpenAI-compatible models (Ollama, vLLM, llama.cpp server, LM Studio):

```bash
export JUDGEBOT_CHAT_PROVIDER=openai
export JUDGEBOT_CHAT_BASE_URL=http://localhost:11434/v1
export JUDGEBOT_CHAT_MODEL=llama3.1:8b
export JUDGEBOT_JUDGE_PROVIDER=anthropic         # chat and judge are configured separately
```

| Variable | Default | |
|---|---|---|
| `JUDGEBOT_{CHAT,JUDGE}_PROVIDER` | `anthropic` if key set, else `fake` | `anthropic` \| `openai` \| `lambda` \| `fake` |
| `JUDGEBOT_{CHAT,JUDGE}_MODEL` | `claude-haiku-5-5` / `claude-sonnet-5-5` | |
| `JUDGEBOT_{CHAT,JUDGE}_LAMBDA_FUNCTION` | | Lambda proxy function name |
| `JUDGEBOT_{CHAT,JUDGE}_LAMBDA_REGION` | | Lambda region; falls back to `AWS_REGION` |
| `JUDGEBOT_{CHAT,JUDGE}_LAMBDA_ENDPOINT` | | test-only endpoint override |
| `JUDGEBOT_{CHAT,JUDGE}_LAMBDA_RETRIES` | `1` | retry count for timeout/429/5xx responses |
| `JUDGEBOT_{CHAT,JUDGE}_BASE_URL`, `_API_KEY`, `_TIMEOUT` | | direct-provider options |
| `JUDGEBOT_DB` | `judgebot.db` | SQLite path |
| `JUDGEBOT_KB_DIR` | bundled Beacon docs | folder of `.md` files |
| `JUDGEBOT_SURVEY_EVERY` | `3` | assistant turns between surveys |
| `JUDGEBOT_SURVEY_COOLDOWN_S` | `86400` | min seconds between surveys per user |
| `JUDGEBOT_SURVEY_SAMPLE_RATE` | `1.0` | fraction of sessions eligible |
| `JUDGEBOT_IDLE_TIMEOUT_S` | `1800` | idle time that ends a session |

## CLI

```
judgebot serve [--port 8000] [--grade-interval 60]   API + web UI + background grader
judgebot grade                                       grade all ungraded turns now
judgebot report [--aggregate worst|last] [--json]    judge vs. user calibration
judgebot simulate [--users N] [--grade]              synthetic sessions + survey answers
judgebot show SESSION_ID                             transcript, traces, judgments, surveys
```

## HTTP API

| Method | Path | |
|---|---|---|
| POST | `/api/sessions` `{user_id}` | start a session |
| POST | `/api/sessions/{id}/messages` `{content}` | reply + `survey` if one is due; 409 if the session ended |
| POST | `/api/sessions/{id}/end` | end session; may return a `session_end` survey |
| GET | `/api/sessions/{id}` | messages and surveys |
| POST | `/api/surveys/{id}/response` `{answered, rating, comment?}` | |
| POST | `/api/surveys/{id}/dismiss` | counts toward the cooldown |
| GET | `/api/traces/{trace_id}` | spans for one turn |
| GET | `/api/messages/{id}/judgments` | judge output for one reply |
| POST | `/api/admin/grade` | start a grading pass in the background (202); `?wait=true` runs it inline |
| GET | `/api/admin/grade` | whether a grading pass is running, and the last result |
| GET | `/api/report?aggregate=worst` | calibration report (JSON) |

## Reading the report

- **Cohen's kappa** on resolved (yes/partly/no): agreement beyond chance.
  Below ~0.4, don't use the judge's `resolved` as a KPI yet.
- **Spearman(judge overall, user rating)**: does the judge rank turns as users do?
- **Confusion matrix**: the judge-`yes` / user-`no` cell is the expensive one —
  the judge is approving answers users found useless.
- **Disagreements**: review these, then change the rubric, bump
  `RUBRIC_VERSION`, re-grade with `judgebot grade`, and compare reports.
  Old judgments stay, keyed by rubric version.

## Not built yet

Auth (the client supplies `user_id`), streaming, pairwise/A-B judging, multiple
judges, embedding retrieval, Postgres. Each fits behind an existing interface.
