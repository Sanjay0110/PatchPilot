# PatchPilot

PatchPilot is a multi-agent software-engineering pipeline. You give it a GitHub repository and a
request in plain language ("review the changes on this branch", "add a rate limit to login").
An orchestrator decides which stages the request needs, then hands the work from one
specialised agent to the next over the [A2A (Agent2Agent) protocol](https://a2a-protocol.org).

Five agents cover the lifecycle of a change:

| Stage | Agent | Reads | Writes to GitHub |
|---|---|---|---|
| 1 | Analysis & planning | file list, issue, chosen files | nothing |
| 2 | Development & testing | files named in the plan | work branch, one commit per file |
| 3 | Code review | diff of the work branch, or chosen files | nothing |
| 4 | Security | diff of the work branch, or chosen files | nothing |
| 5 | Integration & release | diff of the work branch | pull request |

Any OpenAI-compatible model works: a hosted provider or a local server (Ollama, LM Studio,
vLLM, MLX). The model is chosen in `.env` and can be swapped without code changes.

> **Status: early prototype.** Complete `full` runs have gone through all five stages against
> real GitHub with a small local model (4B parameters): plan, commits on a work branch, code
> review and security assessment. The security gate then blocked the pull request on the
> model's findings, as designed. See [Limitations](#limitations) and
> [Design decisions](#design-decisions).

---

## Contents

- [How it works](#how-it-works)
- [Directory structure](#directory-structure)
- [Requirements](#requirements)
- [Configuration](#configuration)
- [Running PatchPilot](#running-patchpilot)
- [Scopes (modes)](#scopes-modes)
- [Command-line reference](#command-line-reference)
- [Output](#output)
- [Security model](#security-model)
- [Design decisions](#design-decisions)
- [Extending PatchPilot](#extending-patchpilot)
- [Troubleshooting](#troubleshooting)
- [Limitations](#limitations)
- [Roadmap](#roadmap)

---

## How it works

```
                 ┌───────────────────────────── orchestrator (runs once per request) ─────────────────────────────┐
 you ── request ─►  1. choose scope  ──►  2. discover agents  ──►  3. run stages in order  ──►  WorkflowResult JSON │
                 └───────┬─────────────────────────┬───────────────────────────┬──────────────────────────────────┘
                         │ 1 LLM call              │ GET agent card            │ A2A message (JSON-RPC, bearer token)
                         ▼                         ▼                           ▼
                    LLM provider        ┌──────────────────────────────────────────────────────────┐
                                        │ planning → development → review → security → release    │  5 long-running
                                        │   each agent:  fetch from GitHub → LLM → (write back)    │  agent servers
                                        └──────────────────────────────────────────────────────────┘
```

1. **Choose the scope.** One small LLM call classifies the request into a fixed scope, such as
   `code_review` or `full` (see [Scopes](#scopes-modes)). Each scope is a fixed, ordered list
   of stages. `--scope` skips this call.
2. **Discover the agents.** The orchestrator reads the Agent Card of every agent the scope
   needs. If any of them is down, the run stops before any tokens are spent.
3. **Run the stages in order.** Each agent receives a small `StageInput` message: the request,
   the repository, the work branch, an optional issue number, and **only the report of the
   stage just before it**. The first failing stage stops the run.
4. **Rework when the gates fail** (`full` scope). After code review and security, the gates are
   checked in code. If something blocks, every open finding goes back to development, most
   severe first, and review and security check again, for at most 2 rounds (see
   [Rework loop](#rework-loop)).
5. **Write the run report.** Every run, including one that fails, leaves a report in `runs/`
   (see [Run report](#run-report)).

### Inside one agent

Agents do not use model tool-calling. Each agent's own Python code works in three phases
around the LLM:

1. **Fetch:** call the GitHub API and collect what the model needs (a diff, or files the
   model picked from the file list).
2. **Think:** send that material to the LLM as data. The reply must match the agent's
   Pydantic schema and is validated.
3. **Apply** (development and release only): write the result back to GitHub as commits
   or a pull request.

The LLM never sees the GitHub token and never makes network calls itself.

### Failure handling

| Failure | Handling |
|---|---|
| LLM timeout, network error, HTTP 408/409/429/5xx, reply that is not valid JSON or does not match the schema | Retried up to **3 times** (4 calls in total), waiting 2s, 4s, then 8s |
| LLM key refused (401/403), wrong URL or model name | Fails at once with a clear message |
| GitHub read could not connect (for example a failed DNS lookup) | Retried **twice**, waiting 1s, then 3s. Writes are never retried, so nothing is created twice. |
| Agent unreachable, timed out, or returned output in the wrong shape | The stage fails and the run stops |
| Agent reports `FAILED` or `BLOCKED` | The stage fails and the run stops. Its report is kept in the output. |
| Code review or security report contains a critical or high finding, or the review decision is `BLOCKED` | In the `full` scope, the findings go back to development for up to 2 rework rounds. If a blocking finding is still open after that, the release stage refuses to open a pull request and reports `BLOCKED`; the run completes with outcome `blocked` and lists the findings as pending. |
| Only medium or low findings remain | The pull request is opened, with those findings listed in its description, and the run is marked `needs_attention`. |
| A prompt would not fit the model's context (`LLM_CONTEXT_TOKENS`) | Review and security split the material into parts, review every part and merge the reports. Planning and development fail at once with a clear message. Nothing is ever cut from what is reviewed. The release stage, which only writes the pull request text, describes a diff that does not fit from its changed files and line counts. |

Retries happen only around single LLM calls and GitHub reads. The orchestrator asks each agent
once, so retries never multiply.

---

## Directory structure

```
PatchPilot/
├── agents/                              one package per agent; each runs as its own server
│   ├── analysis_planning_agent/         port 9101
│   │   ├── __main__.py                  Agent Card (identity) + start the server
│   │   ├── logic.py                     run(): fetch → LLM → result
│   │   └── prompts.py                   the agent's system prompt
│   ├── development_testing_agent/       port 9102  (same four files)
│   ├── code_review_agent/               port 9103
│   ├── security_agent/                  port 9104
│   └── integration_release_agent/       port 9105
├── orchestrator/                        the coordinator; runs once per request, then exits
│   ├── __main__.py                      command-line entry
│   ├── scope.py                         scopes, their stage lists, and the scope LLM call
│   ├── workflows.py                     agent registry, discovery, stage runner, run_pipeline()
│   ├── outcome.py                       what a finished run means: outcome and pending items
│   ├── client.py                        A2A client: fetch a card, ask an agent, validate the reply
│   └── report.py                        builds the run report and writes report.json / report.md
├── common/                              shared library; never runs on its own
│   ├── a2a_server.py                    Agent Card, executor, bearer-token check, web app, server
│   ├── llm.py                           the only code that calls the LLM (OpenAI-style API + retries)
│   ├── github.py                        the only code that calls GitHub (read, branch, commit, PR)
│   ├── stage.py                         steps agents share: pick and read files, review in parts
│   ├── gates.py                         the gates over review and security reports, decided in code
│   ├── trace.py                         records the steps of one run for the run report
│   └── config.py                        required settings, trusted plain-http hosts
├── schemas/                             the contract: Pydantic models exchanged between processes
│   ├── common.py                        StageInput, AgentStatus, Severity, Finding, ...
│   ├── analysis_planning.py             ImplementationPlan
│   ├── development_testing.py           DevelopmentDraft (from the LLM), DevelopmentResult
│   ├── code_review.py                   CodeReviewReport
│   ├── security.py                      SecurityAssessment
│   ├── integration_release.py           ReleaseDraft (from the LLM), IntegrationReleaseReport
│   └── run_report.py                    RunReport: one run, stage by stage
├── runs/                                run reports (created on first run; not committed)
├── Dockerfile                           one image for all six services
├── docker-compose.yml                   five agent containers + the orchestrator on a private network
├── .dockerignore                        keeps .env and .venv out of the image
├── .env.example                         template for .env
├── pyproject.toml                       dependencies
└── uv.lock                              exact dependency versions
```

### How an agent is built

Every agent is the same four steps, all in [common/a2a_server.py](common/a2a_server.py):

| Step | Code | What it does |
|---|---|---|
| Identity | `make_card()` | Builds the Agent Card served at `/.well-known/agent-card.json` |
| Adapter | `LogicExecutor.execute()` | Called by the A2A SDK for each message: creates the task, runs `logic.run()`, returns the result as an artifact |
| Web app | `build_app()` | Two routes (card, JSON-RPC messages) plus the bearer-token check |
| Server | `serve()` | Starts uvicorn and blocks |

An agent's `__main__.py` supplies the card and port. Its `logic.py` supplies the `run()`
function the executor calls.

---

## Requirements

- **Python 3.11 or later**, and [uv](https://docs.astral.sh/uv/), for running locally
- **Docker** with Compose v2, for running in containers
- An **OpenAI-compatible LLM endpoint** (`/v1/chat/completions`)
- Optional: a **GitHub fine-grained token**, needed for private repositories and for any
  scope that writes

---

## Configuration

Copy the template and fill it in. `.env` is ignored by git and Docker; never commit it.

```bash
cp .env.example .env
```

### Required

| Variable | Purpose |
|---|---|
| `LLM_BASE_URL` | The provider's base URL, ending at `/v1`, for example `https://api.openai.com/v1` or `http://localhost:11434/v1`. Do not include `/chat/completions`. |
| `LLM_API_KEY` | The provider's key. Use any non-empty value for a local server that needs none. |
| `LLM_MODEL` | The model name exactly as the provider reports it at `/v1/models`. |
| `A2A_SERVICE_TOKEN` | Shared secret the orchestrator sends to every agent. Agents refuse to start without it. |

Generate the service token with:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

### Optional

| Variable | Default | Purpose |
|---|---|---|
| `GITHUB_TOKEN` | empty | Fine-grained token with *Contents* and *Pull requests* read/write on the target repositories. Without it, only public repositories can be read and nothing can be written. |
| `GITHUB_BRANCH_PREFIX` | `patchpilot/` | Agents may write only to branches with this prefix. |
| `GITHUB_API_URL` | `https://api.github.com` | GitHub API base URL. |
| `TRUSTED_HTTP_HOSTS` | empty | Comma-separated hosts that may be reached over plain `http`, for example a model server on your LAN. Everything else must be `https`, except `localhost`. |
| `LLM_MAX_TOKENS` | not sent | Maximum reply length. Set it for servers that cut replies short by default (many local servers stop at 512 tokens). |
| `LLM_TIMEOUT_S` | `120` | Seconds allowed for one LLM call. Raise it for slow local models. |
| `LLM_JSON_MODE` | `none` | `json_object` asks the provider to force JSON output. Leave it unset for providers that reject it. |
| `LLM_CONTEXT_TOKENS` | not set | The model's context window. When set, every prompt is checked before it is sent and must leave `LLM_REPLY_TOKENS` free. Set it for small local models. |
| `LLM_REPLY_TOKENS` | `2000` | Room kept free for the model's reply. |
| `LLM_CHARS_PER_TOKEN` | `3.5` | Characters per token, used to estimate prompt size. A run report shows the real ratio: `prompt_chars` divided by `prompt_tokens`. |
| `MAX_PROMPT_CHARS` | `120000` | A hard cap on any prompt, also when no context window is set. |
| `REWORK_MAX_ROUNDS` | `2` | Most rework rounds in the `full` scope when review or security block. `0` turns the loop off. `--max-rework` overrides it for one run. |
| `RUN_REPORT_DETAIL` | `summary` | `full` also stores every prompt and model reply in the run report. They contain repository content, so keep it off for private repositories. |
| `PATCHPILOT_RUNS_DIR` | `runs` | Where run reports are written when running without Docker. |

Example for a local model on another machine:

```dotenv
LLM_BASE_URL=http://192.168.1.50:8080/v1
LLM_API_KEY=not-needed
LLM_MODEL=mlx-community/Qwen3-4B-Instruct-2507-4bit
LLM_MAX_TOKENS=4000
LLM_TIMEOUT_S=300
TRUSTED_HTTP_HOSTS=192.168.1.50
A2A_SERVICE_TOKEN=<generated value>
GITHUB_TOKEN=
```

Agents read their settings only at startup. Restart them after editing `.env`.

---

## Running PatchPilot

The five agents are long-running servers. The orchestrator is a command-line program that runs
once per request and exits. Start the agents first, then run the orchestrator as often as you
like.

### Option A: Docker Compose (recommended)

```bash
docker compose up -d --build
```

This builds one image and starts the five agents. Then send a request:

```bash
docker compose run --rm orchestrator --repo https://github.com/OWNER/REPO --branch BRANCH --scope code_review "Review the changes on this branch"
```

Everyday commands:

| Command | Purpose |
|---|---|
| `docker compose ps` | See which agents are running |
| `docker compose logs -f code-review` | Follow one agent's log |
| `docker compose up -d --build` | Rebuild and restart after a code or `.env` change |
| `docker compose down` | Stop and remove the containers |

How the containers are set up:

- Containers reach each other by service name (`http://security:9104`) on a private network.
  No agent port is published to your machine.
- The orchestrator is in the `run` profile, so `up` does not start it.
- The orchestrator container gets an empty `GITHUB_TOKEN`, because it never calls GitHub.
- Containers run as a non-root user, with a read-only filesystem, all capabilities dropped and
  `no-new-privileges`.
- A model running on your own machine is reachable from containers as
  `http://host.docker.internal:PORT/v1`.

### Option B: Local processes with uv

```bash
uv sync
```

Start each agent in its own terminal:

```bash
uv run --env-file .env python -m agents.analysis_planning_agent
```

```bash
uv run --env-file .env python -m agents.development_testing_agent
```

```bash
uv run --env-file .env python -m agents.code_review_agent
```

```bash
uv run --env-file .env python -m agents.security_agent
```

```bash
uv run --env-file .env python -m agents.integration_release_agent
```

You only need the agents your scope uses. For example, `code_review` needs only the code
review agent. Then, from another terminal:

```bash
uv run --env-file .env python -m orchestrator --repo https://github.com/OWNER/REPO --branch BRANCH --scope code_review "Review the changes on this branch"
```

Locally, the orchestrator finds agents at `http://127.0.0.1:9101` to `9105`. Override this
with `ANALYSIS_PLANNING_AGENT_URL`, `DEVELOPMENT_TESTING_AGENT_URL`, `CODE_REVIEW_AGENT_URL`,
`SECURITY_AGENT_URL` and `INTEGRATION_RELEASE_AGENT_URL`.

To check that an agent is up, read its card (no token needed):

```bash
curl http://127.0.0.1:9103/.well-known/agent-card.json
```

---

## Scopes (modes)

A scope is a fixed, ordered list of stages. Without `--scope`, one LLM call picks the smallest
scope that fits the request. A request that fits none is rejected as `unsupported`.

| Scope | Stages | Writes to GitHub | Needs `--allow-write` |
|---|---|---|---|
| `plan` | planning | no | no |
| `plan_develop` | planning → development | commits to a work branch | **yes** |
| `code_review` | code review | no | no |
| `security` | security | no | no |
| `review_and_security` | code review → security | no | no |
| `full` | planning → development → code review → security → release | commits and a pull request | **yes** |

### What the reviewing agents look at

- **`--branch` has changes compared with the default branch:** the diff of those changes.
- **No `--branch`, or the branch is the default branch:** the agent lists the repository's
  files, one LLM call picks up to 12 that matter for your request, and those files are reviewed.
  Name files in the request ("review only `src/auth.py`") to steer the choice.

### Examples

Plan a change, read-only:

```bash
docker compose run --rm orchestrator --repo https://github.com/OWNER/REPO --scope plan "Plan adding rate limiting to the login endpoint"
```

Plan from an issue:

```bash
docker compose run --rm orchestrator --repo https://github.com/OWNER/REPO --issue 42 --scope plan "Plan a fix for this issue"
```

Security assessment of a branch:

```bash
docker compose run --rm orchestrator --repo https://github.com/OWNER/REPO --branch feature/login --scope security "Assess the changes on this branch for security issues"
```

Review and security together:

```bash
docker compose run --rm orchestrator --repo https://github.com/OWNER/REPO --branch feature/login --scope review_and_security "Review and security-check this branch"
```

Full pipeline, ending in a pull request (needs `GITHUB_TOKEN`):

```bash
docker compose run --rm orchestrator --repo https://github.com/OWNER/REPO --scope full --allow-write "Add a rate limit to the login endpoint"
```

Let the LLM choose the scope:

```bash
docker compose run --rm orchestrator --repo https://github.com/OWNER/REPO "Is there anything insecure in how passwords are stored?"
```

For writing scopes without `--branch`, the orchestrator creates a fresh work branch named
`<GITHUB_BRANCH_PREFIX><random>`, for example `patchpilot/3f9a1c2e`.

---

## Command-line reference

```
python -m orchestrator --repo REPO [--scope SCOPE] [--branch BRANCH] [--issue N] [--allow-write] REQUEST...
```

| Argument | Required | Description |
|---|---|---|
| `REQUEST` | yes | What you want done, in plain language |
| `--repo` | yes | `https://github.com/owner/repo` (`.git` and a trailing slash are fine) or `owner/repo`. Other hosts are refused. |
| `--scope` | no | One of `full`, `plan`, `plan_develop`, `code_review`, `security`, `review_and_security`. Skips the scope LLM call. |
| `--branch` | no | The branch to review, or the work branch to write to. Writing scopes require the branch prefix. |
| `--issue` | no | An issue number. The planning agent reads it. |
| `--allow-write` | no | Allows scopes that change the repository. Writing is never decided by the LLM alone. |
| `--max-rework` | no | Most rework rounds for this run (default `REWORK_MAX_ROUNDS`, or 2). `0` turns the loop off. |

| Exit code | Meaning |
|---|---|
| `0` | Ready: every stage completed and nothing is pending (for `full`, the pull request is open and every gate passed). |
| `2` | Finished, but blocked by a gate, without changes, or with items a person should look at (see `outcome` and `pending`). A review-only or security-only run that finds issues also exits `2`. |
| `1` | A stage failed, the input was invalid, a setting is missing, or an agent is down. |

---

## Output

The orchestrator prints one JSON object:

```json
{
  "status": "completed",
  "outcome": "needs_attention",
  "pending": ["[code_review] high: Missing input validation (src/login.py:42)"],
  "run_id": "3f9a1c2e",
  "scope": "code_review",
  "repo": "owner/repo",
  "branch": "feature/login",
  "results": {
    "code_review": { "status": "COMPLETED", "decision": "CHANGES_REQUESTED", "findings": [ ... ] }
  },
  "failed_stage": null,
  "blocked_stage": null,
  "error": null,
  "report": "runs/20261205-103149-3f9a1c2e"
}
```

`status` says whether the pipeline ran: `completed`, or `failed` when a stage broke (with
`failed_stage` and `error`). When it completed, `outcome` says what the result means:

| Outcome | Meaning |
|---|---|
| `ready` | Nothing is left to do: for `full`, the pull request is open and every gate passed. |
| `needs_attention` | Finished, and `pending` lists findings, a review that asked for changes, or open items. |
| `blocked` | A gate (or an agent) stopped the run on purpose; `blocked_stage` names where. No pull request. |
| `no_changes` | The work branch has no changes, so there was nothing to release. |

`results` holds each stage's report, in its own schema from [schemas/](schemas/). Reports from
the stages that ran, including one that failed or was blocked, are kept.

**Gates.** After code review and security, the orchestrator checks their findings in code
([common/gates.py](common/gates.py)). A critical or high finding from either, or a review
decision of `BLOCKED`, blocks the pull request. Findings that do not block (medium, low, and in a
re-check new high ones) are listed in the pull request description and in `pending`, and the run
is marked `needs_attention`.

### Rework loop

In the `full` scope, a failed gate does not end the run straight away:

```
plan → develop → review → security ─ gates pass ──────────────► release (pull request)
                    ▲                    │ blocking findings, rounds left
                    └── develop (fix) ◄──┘ every open finding, most severe first
                         rounds used up, still blocking → no pull request (outcome blocked)
```

1. **Development fixes.** It receives every open finding from review and security, blocking ones
   first (critical, then high), then medium and low. Blocking ones must be fixed. It reads the
   files from the work branch, so its earlier changes are kept, and commits the fixes there.
2. **Review and security re-check.** Each receives its own earlier open findings and reports each
   one `resolved` or `still_open`; only new problems are listed as findings. A finding that is
   not mentioned stays open.
3. **The gates are checked again.** Earlier blocking findings still open keep blocking. A new
   finding blocks only if it is critical, so rounds converge instead of chasing fresh findings.
4. **After at most 2 rounds** (`REWORK_MAX_ROUNDS`, `--max-rework`): if nothing blocks, the pull
   request opens and its description lists the open findings and the ones fixed during rework.
   Otherwise no pull request is opened, and the blocking findings are listed as pending.

Only quality problems start a rework round. A network error, a timeout or an agent that is down
fails the stage instead. Each round adds three LLM-heavy stages, about 6–7 minutes on a small
local model.

| Stage | Report | Key verdict |
|---|---|---|
| Planning | `ImplementationPlan` | the plan's steps, relevant files and risks |
| Development | `DevelopmentResult` | files created or modified, branch, head commit |
| Code review | `CodeReviewReport` | `APPROVED`, `APPROVED_WITH_COMMENTS`, `CHANGES_REQUESTED` or `BLOCKED` |
| Security | `SecurityAssessment` | `overall_risk` and findings by severity |
| Release | `IntegrationReleaseReport` | `READY`, `READY_WITH_WARNINGS`, `NOT_READY` or `BLOCKED`, plus the pull request link |

### Run report

Every run writes a folder `runs/<started>-<run id>/`, also when it fails or is refused before it
starts. With Docker Compose it appears in the project's `runs/` folder.

- **`report.md`** to read: a summary, a table of stages with status, duration, which earlier
  report each stage received and its key outcome (findings by severity, readiness, pull request),
  then each stage's input, error, steps and report.
- **`report.json`**: the same as a `RunReport` ([schemas/run_report.py](schemas/run_report.py)).

The steps are recorded by the agents as they work: every GitHub call (with status, retries and
timing), every LLM call (purpose, attempt, duration, prompt size, tokens used), and which files
were picked and read. The run id is on every log line of every agent, and the work branch is
named after it (`patchpilot/<run id>`), so a branch, its logs and its report are easy to match.

By default the report holds no file contents or prompts. Set `RUN_REPORT_DETAIL=full` to include
prompts and model replies when debugging.

---

## Security model

- **Agent authentication.** Every A2A message carries `A2A_SERVICE_TOKEN` as a bearer token,
  compared in constant time. Only the Agent Card is public.
- **Agent addresses** come only from configuration, never from model output. A card that points
  to a different host is refused, so the token cannot be sent elsewhere.
- **Transport.** The LLM and the agents must be `https`, except `localhost` and hosts listed in
  `TRUSTED_HTTP_HOSTS`. The GitHub API must be `https`, except `localhost`. With a plain-http
  model server, prompts and repository content travel unencrypted on that network.
- **GitHub token.** It is read from the environment by agent code only. It is never put in a
  prompt, an A2A message, or the orchestrator's environment.
- **Write restrictions.** Writes need `--allow-write` and go only to branches with
  `GITHUB_BRANCH_PREFIX`. Paths are validated, and files are checked before the first commit.
- **Prompt injection.** Repository content, diffs, issues and earlier reports are passed to the
  model as data, with an instruction never to follow instructions inside them. Every model reply
  and every agent report is validated against its schema. Gates such as the security check before
  release are decided in code, not by the model.
- **Input limits.** File size, total prompt size, number of files and diff size are all capped.

---

## Design decisions

The guiding idea: **the model drafts; code decides.** A language model writes plans, code,
reviews and pull request text. Plain code decides what is read, what is written, whether a gate
passes, and what the report says happened.

| Decision | Why |
|---|---|
| Each stage is a separate A2A agent service | Agents can be developed, restarted, scaled or replaced on their own, instead of one process chaining LLM calls. |
| A fixed set of scopes, chosen by one LLM call (or `--scope`) | Runs stay predictable: the model picks a mode from a short list and never invents an agent sequence or skips a safety stage. |
| Agents fetch, think, apply; the model calls no tools | Works with small local models, and every GitHub action stays in reviewed code. The model never sees the GitHub token. |
| Each stage receives only the previous stage's report | Smaller prompts for small context windows, and less room for one stage's text to steer another. Agents keep only what they need of it: development reads the plan's steps, and security reads the review's decision and where each finding is, not the reviewer's explanations. The gates always use the full reports. |
| Every model reply and agent report is schema-validated | Downstream code works with typed, checked data, never free text. |
| Facts in reports are set by code | File lists, commit ids, gate results and readiness come from what actually happened, not from what the model claims. |
| Gates are decided in code | A critical or high finding from code review or security blocks the pull request through one code check, not a model judgement. The gate does trust the severity the model assigned; static scanners are on the roadmap. |
| Nothing is cut to make a prompt fit | Review and security must see every changed line. When the changes do not fit the model's context, they are reviewed in parts and the reports merged; other stages stop with a clear message instead of silently dropping input. |
| "Completed" never hides a blocked release | A run has a `status` (did the pipeline run) and an `outcome` (ready, needs attention, blocked, no changes) with a list of pending items, and exit codes to match. |
| Writing needs `--allow-write`; only the run's own work branch is written | The model can choose a scope but can never turn writing on. `.github/` is never written, and every file is checked before the first write. |
| Retries only where they are safe | LLM calls and GitHub reads are retried; writes never are, because repeating a write could duplicate a branch, commit or pull request. Retries never multiply across layers. |
| Every run leaves a report, even when it fails | A run that ends without a pull request must say exactly why. Reports hold metadata by default, not file contents or prompts. |
| A bounded rework loop, at most 2 rounds | Blocking findings go back to development instead of ending the run. Model reviews are not perfectly consistent, so an unbounded loop could chase new findings forever: rounds are capped, and in a re-check reviewers mark earlier findings resolved or still open, and only a new critical finding can block. |
| Non-blocking findings are never hidden | Medium and low findings do not stop a pull request, but code writes them into its description, so a person sees them before merging. |

**Decided and planned next:**

- **`--resume <run id>`** continues a run from where it stopped, on the same branch; a blocked
  run gets one more rework round. It refuses if anyone else has pushed to the branch.
- **Stricter write guardrails:** only branches the run created, only files the plan named,
  protected build and access files, and a `--dry-run` mode.

---

## Extending PatchPilot

**Add an agent**

1. Copy an agent folder under `agents/`, and give it a new name and port.
2. Edit its `prompts.py`, its `logic.py` (`run(task) -> YourReport`) and its card in `__main__.py`.
3. Add its report schema under `schemas/`.
4. Register it in `AGENTS` in [orchestrator/workflows.py](orchestrator/workflows.py).
5. Add a service for it in [docker-compose.yml](docker-compose.yml), and add its service name to
   `TRUSTED_HTTP_HOSTS` there.

**Add a scope**

Add a value to `Scope`, its stage list to `STAGES`, and one line describing it to `SCOPE_PROMPT`.
All three are in [orchestrator/scope.py](orchestrator/scope.py).

**Switch models**

Change `LLM_BASE_URL`, `LLM_API_KEY` and `LLM_MODEL` in `.env`, then restart the agents.

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `Missing required environment variable: ...` | The setting is not in `.env`, or the process was not started with `--env-file .env`. |
| `LLM_BASE_URL must be https, except for a model on this machine` | Add the model host to `TRUSTED_HTTP_HOSTS` in `.env`, then run `docker compose up -d --build`. |
| `Agents not available: ...` | Those agents are not running. Check `docker compose ps` or the agent's terminal. |
| `agent refused the service token` | The agents and the orchestrator have different `A2A_SERVICE_TOKEN` values. Restart the agents after changing it. |
| `Scope '...' changes the repository; allow it with --allow-write` | Add `--allow-write` and make sure `GITHUB_TOKEN` is set. |
| `The request does not match a supported scope` | Rephrase the request, or pass `--scope`. |
| A stage fails with "the reply did not match ..." | The reply was cut off or malformed. Set `LLM_MAX_TOKENS`, or use a stronger model. |
| `the prompt is about N tokens, but the model takes at most M` | Planning or development input does not fit the model's context. Name fewer files in the request, make a smaller change, or use a model with a larger context. Review and security split large material instead of failing. |
| A run hangs for many minutes and then fails | The prompt is larger than the model's context window and `LLM_CONTEXT_TOKENS` is not set. Set it (and `LLM_CHARS_PER_TOKEN`) so oversized prompts are caught before they are sent. |
| Review or security takes much longer than usual | The changes did not fit in one call and are being reviewed in parts; the run report lists the parts under `review_parts`. |
| GitHub `403` or rate-limit errors | Without a token, GitHub allows about 60 requests an hour. Set `GITHUB_TOKEN`. |
| `LLM_BASE_URL` points to `localhost` inside Docker | Use `http://host.docker.internal:PORT/v1` instead. |

---

## Limitations

- **No code execution.** Agents cannot run tests, linters or builds. The development report
  says so, and the release stage always marks pull requests `READY_WITH_WARNINGS`.
- **Small context windows are slow, not lossy.** With a small local model, large changes are
  reviewed in several parts, each a full LLM call. Problems that span parts may be missed, and
  the report says when a review was split. Planning and development cannot be split: their
  input must fit in one call.
- **Prompt size is estimated, not counted.** The check uses `LLM_CHARS_PER_TOKEN`; set it from
  a run report for your model.
- **In-memory task store.** Agent task history is lost when an agent restarts.
- **One shared GitHub token** for all agents. Planning, review and security only need read access.
- **No automated test suite** in the repository yet.

## Roadmap

Next, in this order (reasons in [Design decisions](#design-decisions)):

1. `--resume <run id>`: continue a run from where it stopped, on the same branch; a blocked run
   gets one more rework round

Later:

- Stricter write guardrails: only files the plan named, protected build and access files, and
  `--dry-run`
- Sandbox containers that run the repository's tests before code review
- An HTTP API for the orchestrator, so it can run as a long-lived service
- Separate read-only and write GitHub tokens per agent
- Automated tests with a stubbed LLM and GitHub
