# PatchPilot

**PatchPilot turns a plain-language request into a reviewed pull request.** You point it at a
GitHub repository and say what you want, for example *"add input validation to the login
handler"* or *"review the changes on this branch"*. A team of five AI agents then plans the
change, writes it, reviews it, checks it for security problems and opens a pull request.

- **Five specialised agents**, each a small service, talking over the open
  [A2A (Agent2Agent) protocol](https://a2a-protocol.org).
- **Claude, OpenAI, Hugging Face's open models, Ollama, or any OpenAI-compatible server**
  (LM Studio, vLLM, MLX, ...), and **a different model for each stage** if you like. Small
  local models (7k-token context) are supported.
- **Watch the agents work:** while a run goes on, each hand-off between the orchestrator and an
  agent is shown on screen as it happens.
- **Safe by design:** the model drafts; plain code decides what is written and whether a pull
  request may open. Writing needs your explicit permission.
- **Reviewed before it ships:** blocking review or security findings go back to development to
  be fixed, for up to two rounds, before any pull request is opened.
- **A report for every run** that shows what each stage received, did and produced.
- **Resume instead of restart:** a run that failed, was stopped or ended blocked continues from
  where it left off with `--resume <run id>`.

> **Status: early prototype.** Tested end to end against real GitHub with a small
> (4-billion-parameter) local model, including the rework loop. The hosted providers are tested
> against recorded answers in each provider's own format; `--check` tests yours in a minute.
> Agents do not yet run tests; see [Limitations](#limitations).

---

## Contents

1. [Quick start](#quick-start)
2. [Model providers](#model-providers)
3. [How it works](#how-it-works)
4. [What you get back](#what-you-get-back)
5. [Choosing what to run](#choosing-what-to-run)
6. [Configuration](#configuration)
7. [Running without Docker](#running-without-docker)
8. [Command-line reference](#command-line-reference)
9. [Troubleshooting](#troubleshooting)
10. [Security](#security)
11. [Design decisions](#design-decisions)
12. [Project layout](#project-layout)
13. [Extending PatchPilot](#extending-patchpilot)
14. [Limitations](#limitations)
15. [Roadmap](#roadmap)

---

## Quick start

About ten minutes. The commands work in a terminal on macOS, Linux and Windows (PowerShell).

### 1. Check what you need

| You need | Why |
|---|---|
| [Docker Desktop](https://www.docker.com/products/docker-desktop/), or Docker with Compose 2.24 or newer | Runs the five agents and the orchestrator |
| A model: a **Claude** or **OpenAI** key, a **Hugging Face** token with credits, or **Ollama** on your machine (free) | Does the thinking. See [Model providers](#model-providers) |
| Python 3.9 or newer *(optional)* | For the setup questions in step 3. Without it, edit `.env` by hand |
| A GitHub token *(optional at first)* | Reading a public repository needs none, but GitHub then allows only 60 calls an hour. Writing needs one: see [Create a GitHub token](#create-a-github-token) |

### 2. Get the code

```bash
git clone https://github.com/Sanjay0110/PatchPilot.git
cd PatchPilot
```

**The short way:** `./start` (on Windows: `.\start.ps1`) does steps 3 and 4 for you: it asks the
setup questions the first time, starts the agents, and runs the check. Run it again any time.
If Windows says running scripts is disabled, use `powershell -ExecutionPolicy Bypass -File .\start.ps1`.
In Git Bash or WSL on Windows, `./start` works too.

### 3. Answer a few questions

```bash
python3 configure.py
```

(On Windows, use `python`, or `py` if that is what you have.) It asks which provider and model
you want, checks your key with the provider's free model list, creates the agents' shared secret,
and writes `.env`. On macOS and Linux only you can read it; Windows cannot restrict a file this
way, so keep it private yourself (it is never committed). You can set up more than one provider
and give each stage its own model.

**By hand instead:** copy `.env.example` to `.env` and set three lines, for example:

```dotenv
MODEL=anthropic:claude-sonnet-5-5           # provider:model, for every stage
ANTHROPIC_API_KEY=your-key                  # the key for that provider
A2A_SERVICE_TOKEN=paste-a-random-secret     # make one with the command below
```

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

**On Linux, by hand:** also add `PATCHPILOT_UID` and `PATCHPILOT_GID` to `.env` (the output of
`id -u` and `id -g`) and create the reports folder with `mkdir -p runs`. Docker then writes run
reports as you. `configure.py` and `./start` do both for you; macOS and Windows need neither.

### 4. Start the agents and check the setup

```bash
docker compose up -d --build
docker compose run --rm orchestrator --check
```

`--check` shows which providers are ready and which model each stage uses, sends one tiny
request to each model, and checks that the five agents are running with these settings. It
ends with `All good`, or with a list of exactly what to fix.

**Started before setting up?** That is fine: the agents start anyway, wait, and say they are
not set up yet (no restart loop). `--check`, and every run, then says: *PatchPilot is not set up
yet. Run python3 configure.py*. After that, `docker compose up -d` picks up the new settings.

### 5. Run your first request

This one only reads, so it needs no GitHub token. Replace the repository with any public one:

```bash
docker compose run --rm orchestrator --repo https://github.com/OWNER/REPO --scope review_and_security "Review the login code"
```

While it runs, you see the agents hand work to each other:

```
PatchPilot                     run 3f9a1c2e   repo owner/repo
Providers                      anthropic          ready   https://api.anthropic.com
Stages                         scope, planning, development, review, security, release   anthropic:claude-sonnet-5-5
Scope                          review_and_security (set with --scope)

orchestrator → code review     Review the login code
  code review                  asking anthropic:claude-sonnet-5-5 which files matter (5,210 characters)
  code review                  picked 4 of 63 files
  code review                  read 4 files (18,422 characters)
  code review                  asking anthropic:claude-sonnet-5-5 for the report (26,031 characters)
  code review                  answer from anthropic:claude-sonnet-5-5 in 21.4s, 6,910 tokens in, 1,204 out
code review → orchestrator     COMPLETED, decision: APPROVED_WITH_COMMENTS, 2 findings (1 medium, 1 low)

orchestrator → security        Review the login code, with the code review report
  ...
Done                           outcome: needs_attention   report: runs/20261211-103149-3f9a1c2e
```

When it finishes, PatchPilot prints a JSON summary, and a readable report appears in the
`runs/` folder. Open the newest `runs/<date>-<run id>/report.md` to see what every stage did.

**Ready to make a change?** Add a GitHub token to `.env`, restart the agents with
`docker compose up -d --build`, and run the full pipeline:

```bash
docker compose run --rm orchestrator --repo https://github.com/OWNER/REPO --scope full --allow-write "Add input validation and clear error messages to the login handler"
```

PatchPilot creates a work branch named `patchpilot/<run id>`, commits the change there, reviews
it, and opens a pull request if nothing blocks it. It never writes to your default branch.

---

## Model providers

Choose a model with `MODEL=provider:model`. Each provider has its own key (and, where needed,
address) in `.env`, so several can sit side by side; set up only the ones you want.

| Provider | `MODEL=` | Settings | Good to know |
|---|---|---|---|
| **Claude** (Anthropic) | `anthropic:claude-sonnet-5-5` | `ANTHROPIC_API_KEY` | Uses Claude's own API. Others: `claude-opus-5-5` (strongest), `claude-haiku-5-5` (fastest, cheapest). |
| **OpenAI** | `openai:gpt-6.2-sol` | `OPENAI_API_KEY` | Others: `gpt-6.2-astra` (strongest), `gpt-6-luna` (cheapest). |
| **Hugging Face** (open models) | `huggingface:openai/gpt-oss-120b` | `HF_TOKEN` | Qwen, DeepSeek, Llama, gpt-oss and more, behind one token with the "Make calls to Inference Providers" permission. **Free accounts have no monthly credits**: PRO or bought credits are needed. Add `:fastest` or `:cheapest` to the model to choose the host. |
| **Ollama** (your machine, free) | `ollama:<model you pulled>` | none | Start Ollama with `OLLAMA_CONTEXT_LENGTH=16384` (its default context is small) and set `OLLAMA_CONTEXT_TOKENS=16384`. PatchPilot notices when Ollama silently cuts a prompt that is too long. |
| **Any OpenAI-compatible server** | `openai_compatible:<model>` | `LLM_BASE_URL`, `LLM_API_KEY` | LM Studio, vLLM, llama.cpp, MLX, or a hosted service. See [Using a local model](#using-a-local-model). |
| **More such servers, by a name you choose** | `lmstudio:<model>` | `LMSTUDIO_BASE_URL`, `LMSTUDIO_API_KEY` (optional) | Any name of lowercase letters, digits and `_`, with its own settings `<NAME>_...`. |

The suggested model names were checked on the providers' own pages on 11 December 2026; any
model a provider offers works. `docker compose run --rm orchestrator --check` tells you if a
name is wrong, with the closest names it knows.

- **Hosted providers need only the key.** Their address is built in; `ANTHROPIC_BASE_URL`,
  `OPENAI_BASE_URL` or `HF_BASE_URL` change it, for example for a company proxy.
- **Reply length:** the longest reply defaults to 16,000 tokens for Claude and OpenAI, 8,000 for
  Hugging Face and 2,000 for local servers. Change it with `<PROVIDER>_MAX_TOKENS`, for example
  `ANTHROPIC_MAX_TOKENS`, `OPENAI_MAX_TOKENS`, `HF_MAX_TOKENS`, `OLLAMA_MAX_TOKENS` or
  `LLM_MAX_TOKENS`. When a reply hits the limit, PatchPilot stops and names the setting to raise.
- **Before any work, every run checks every stage's model:** that its provider is set up, that
  the model name exists, and that the agents run with the settings `.env` holds now. A problem
  stops the run at once with the exact line to fix. Providers no stage uses are never checked,
  so they cannot get in the way.
- **A different model per stage:** see [A different model per stage](#a-different-model-per-stage).

---

## How it works

### The five agents

| # | Agent | What it does | Writes to GitHub |
|---|---|---|---|
| 1 | **Analysis & planning** | Reads the repository (and the whole issue, if given) and writes an implementation plan that names every file to change | nothing |
| 2 | **Development** | Creates the work branch and writes the code the plan describes, as complete files, to the files the plan named only | the work branch and its commits |
| 3 | **Code review** | Reviews the changes for bugs and quality problems | nothing |
| 4 | **Security** | Checks the changes for security problems | nothing |
| 5 | **Integration & release** | Checks the gates and opens the pull request | the pull request |

A sixth program, the **orchestrator**, runs once per request. It decides which agents the
request needs and passes the work from one to the next.

### A run, step by step

```
 your request
      │
      ▼
 orchestrator ── 1. pick a scope (which stages are needed)
      │          2. check that those agents are running
      ▼
 planning ─► development ─► code review ─► security ─► gates pass? ─► release ─► pull request
                  ▲                                         │
                  └──────── fix the findings ◄──────────────┘ blocking findings
                            (at most 2 rounds)                and rounds left
      │
      ▼
 run report: runs/<date>-<run id>/report.md
```

1. **Pick a scope.** One short model call matches your request to a fixed scope, such as
   `plan`, `code_review` or `full` (see [Choosing what to run](#choosing-what-to-run)).
   `--scope` skips this.
2. **Check the agents.** If an agent the scope needs is down, the run stops before any model
   tokens are spent.
3. **Run the stages in order.** Each stage gets your request, the repository, the work branch
   and the report of the stage before it. With `--issue`, every stage also reads that issue and
   keeps the work to it.
4. **Check the gates.** After code review and security, plain code checks their findings. A
   critical or high finding blocks the pull request.
5. **Rework if needed.** Blocking findings go back to development to be fixed, and review and
   security check again, for at most two rounds (see [The rework loop](#the-rework-loop)).
6. **Release.** If nothing blocks, the pull request opens. Findings that did not block are
   listed in its description.
7. **Report.** Every run, even one that fails, writes a report.

### Inside an agent: fetch, think, apply

The model never calls tools and never sees your GitHub token. Each agent's own code does the
work around one model call:

1. **Fetch:** read what the model needs from GitHub: a diff, or files picked for the request.
   Only the file-choosing call sees the whole file list (grouped by folder, and shortened to fit
   a small model); the later calls get the chosen files and the files next to them. Security
   reads the files the code review just read, instead of choosing again.
2. **Think:** send that material to the model as data. Values go as compact JSON; code goes as
   plain text between markers that carry a random id for each message, so a file cannot end its
   block early and pose as instructions. Every stage after planning also gets a short **task
   brief** from the plan (goal, requirements with acceptance criteria, approach, files), so
   review and security check the change against what it was meant to do. The reply must match a
   fixed schema and is checked; an invalid reply is retried, told which fields were wrong.
3. **Apply** (development and release only): write the result to GitHub as commits or a pull
   request. Development answers with **edits** ("replace this exact excerpt with that") for
   existing files and whole files only for new ones; code applies the edits, and an edit that
   does not match exactly once goes back to the model once. Code checks every write first (see
   [What PatchPilot will never do](#what-patchpilot-will-never-do)).

The prompts say what each agent is given, what it cannot do (run code or tests, open other
files, use tools), and who uses its answer next. No agent is asked to claim it ran anything.

### The rework loop

In the `full` scope, a blocking finding does not end the run straight away.

1. **Development fixes.** It receives *every* open finding from review and security, most severe
   first: critical, high, then medium and low. Critical and high ones must be fixed. It works on
   the files in the work branch, so its earlier changes are kept.
2. **Review and security re-check.** Each gets its earlier findings back and marks every one
   *resolved* or *still open*. New problems are listed separately.
3. **The gates are checked again.** An earlier blocking finding that is still open keeps
   blocking. A new finding blocks only if it is critical, so the rounds settle instead of chasing
   fresh findings forever.
4. **After at most two rounds** (`REWORK_MAX_ROUNDS` or `--max-rework`):
   - nothing blocks: the pull request opens, and its description lists the open findings and the
     ones fixed during rework;
   - something still blocks: no pull request, and the blocking findings are listed for you.

A round starts only when something blocks. Medium and low findings alone never hold up a pull
request; they are listed on it. Each round adds three model-heavy stages (about 6–7 minutes on a
small local model).

### Resuming a run

A run that failed, was stopped, or ended `blocked` can be continued with its run id, which is
in the printed summary and in the report folder's name:

```bash
docker compose run --rm orchestrator --resume 3f9a1c2e --allow-write
```

- **Failed or stopped:** it restarts at the stage that did not complete, in the same rework
  round, with everything the earlier stages produced. Finished stages are not run again.
- **Blocked:** it runs **one more rework round** (development fixes, review and security
  re-check), then opens the pull request if nothing blocks any more. Each `--resume` gives one
  round, so you can go one round at a time.
- **Finished** (`ready`, `needs_attention`, `no_changes`): refused; there is nothing to resume.

The request, repository, scope, branch and issue come from the saved run, so leave them out.
Writing still needs `--allow-write`. The run keeps its id, branch and report folder; the report
gains an **Attempts** table, and stages run again are marked "attempt 2" and so on. A resume
that cannot start (a setting is missing, the agents are down) is listed there with its error,
but changes nothing else: fix the cause and resume again from the same point.

For safety, a resume is refused when:

- someone else has pushed to the work branch since PatchPilot last wrote to it (this check also
  runs before every write in a normal run);
- the run's branch is not the one PatchPilot created for it;
- the same run is already being resumed (a `resume.lock` file is in its report folder);
- the saved report comes from a version of PatchPilot it cannot read.

---

## What you get back

### The outcome and exit code

Every run ends with a **status** (did the pipeline run?) and, when it completed, an **outcome**
(what does the result mean?):

| Outcome | Meaning | Exit code |
|---|---|---|
| `ready` | Done, nothing left to do. For `full`: the pull request is open and every gate passed. | `0` |
| `needs_attention` | Done, but `pending` lists findings or open items a person should look at. For `full`, the pull request is open with them listed. | `2` |
| `blocked` | A gate stopped the run on purpose, for example a critical finding still open after rework. No pull request. [Resume](#resuming-a-run) it for one more rework round. | `2` |
| `no_changes` | The work branch has no changes, so there was nothing to release. | `2` |
| *(status `failed`)* | Something broke: a stage failed, an agent was down, or a setting is missing. Fix the cause, then [resume](#resuming-a-run) it. | `1` |

Check the exit code with `echo $?` (macOS, Linux) or `echo $LASTEXITCODE` (PowerShell).

### The printed summary

```json
{
  "status": "completed",
  "outcome": "needs_attention",
  "pending": ["[code_review] medium: Missing input validation (src/login.py:42)"],
  "run_id": "3f9a1c2e",
  "scope": "full",
  "repo": "owner/repo",
  "branch": "patchpilot/3f9a1c2e",
  "rework_rounds": 1,
  "results": { "code_review": { "decision": "APPROVED_WITH_COMMENTS", "findings": [ ... ] } },
  "failed_stage": null,
  "blocked_stage": null,
  "error": null,
  "report": "runs/20261205-103149-3f9a1c2e"
}
```

| Field | What it tells you |
|---|---|
| `pending` | What a person should look at or do, blocking items first |
| `results` | Each stage's full report (schemas in [schemas/](schemas/)) |
| `rework_rounds` | How many times findings were sent back to development |
| `failed_stage`, `blocked_stage`, `error` | Where and why a run stopped |
| `report` | The folder with the full run report |

### The run report

Every run writes `runs/<date>-<run id>/`, even when it fails or is refused before it starts.

- **`report.md`**, to read. At the top: the outcome, what is pending, and the gates. Then a table
  of stages (with rework rounds marked) and, for each stage, what it received, the steps it took
  and the report it produced.
- **`report.json`**, the same in full, for tools.

The steps include every GitHub call, every model call (duration, prompt size, tokens, retries)
and which files were read. The run id also appears on every log line and in the work branch
name, so a branch, its logs and its report are easy to match. Reports hold no file contents or
prompts unless you set `RUN_REPORT_DETAIL=full`.

### The pull request

The release stage writes the title and description. Code adds:

- **`Refs #N`** at the top, when the run was about an issue;
- **Open findings (not blocking):** what reviewers found that did not stop the pull request;
- **Fixed during review rounds:** what the rework loop fixed.

A PatchPilot pull request never closes an issue by itself: if the model writes "Fixes #42", code
turns it into "Refs #42". Whoever merges decides whether the issue is done.

---

## Choosing what to run

A **scope** is a fixed list of stages. Pass `--scope`, or leave it out and PatchPilot picks the
smallest scope that fits your request.

| Scope | Stages | Changes the repository? |
|---|---|---|
| `plan` | planning | no |
| `code_review` | code review | no |
| `security` | security | no |
| `review_and_security` | code review → security | no |
| `plan_develop` | planning → development | yes: commits to a work branch (`--allow-write`) |
| `full` | planning → development → review → security → release, with rework | yes: commits and a pull request (`--allow-write`) |

**What review and security look at:**

- With `--branch` pointing at a branch that has changes: **the diff** of that branch against the
  default branch.
- Without `--branch`: the agent picks up to 12 files that matter for your request and reviews
  those. Name files in the request to steer it ("review `src/auth.py`").

### Examples

**"I want a plan, nothing changed."**

```bash
docker compose run --rm orchestrator --repo https://github.com/OWNER/REPO --scope plan "Plan adding rate limiting to the login endpoint"
```

**"Plan a fix for an issue."**

```bash
docker compose run --rm orchestrator --repo https://github.com/OWNER/REPO --issue 42 --scope plan "Plan a fix for this issue"
```

The issue must be open, and must be an issue, not a pull request. Every stage reads it, so the
whole run stays on that issue.

**"Review my branch."**

```bash
docker compose run --rm orchestrator --repo https://github.com/OWNER/REPO --branch feature/login --scope code_review "Review the changes on this branch"
```

**"Check my branch for security problems."**

```bash
docker compose run --rm orchestrator --repo https://github.com/OWNER/REPO --branch feature/login --scope security "Assess the changes on this branch for security issues"
```

**"Review and security-check my branch."**

```bash
docker compose run --rm orchestrator --repo https://github.com/OWNER/REPO --branch feature/login --scope review_and_security "Review and security-check this branch"
```

**"Make the change and open a pull request."** *(needs a GitHub token)*

```bash
docker compose run --rm orchestrator --repo https://github.com/OWNER/REPO --scope full --allow-write "Add a rate limit to the login endpoint"
```

**"Let PatchPilot choose."**

```bash
docker compose run --rm orchestrator --repo https://github.com/OWNER/REPO "Is there anything insecure in how passwords are stored?"
```

---

## Configuration

All settings live in `.env` in the project folder. It is ignored by git and never copied into
the Docker image. **After changing `.env`, restart the agents:** `docker compose up -d --build`.

### Required

| Setting | What to put there |
|---|---|
| `LLM_BASE_URL` | Your provider's URL, ending at `/v1`, for example `https://api.openai.com/v1`. Do not add `/chat/completions`. |
| `LLM_API_KEY` | Your provider's key. A local server that needs none accepts any text. |
| `LLM_MODEL` | The model name exactly as the provider lists it at `/v1/models`. |
| `A2A_SERVICE_TOKEN` | A random secret shared by the orchestrator and the agents (see [Quick start](#3-answer-a-few-questions); `configure.py` creates it). |

### Create a GitHub token

Needed for `plan_develop` and `full`, and for any private repository. A fine-grained token can be
limited to the repositories you choose:

1. On GitHub, open **Settings → Developer settings → Personal access tokens → Fine-grained
   tokens → Generate new token**.
2. **Repository access:** *Only select repositories*, and pick the repositories PatchPilot may
   work on.
3. **Permissions:** *Contents* → Read and write, and *Pull requests* → Read and write.
   *Metadata* (read) is added automatically.
4. **Expiration:** keep it short, for example 30 days.
5. Put it in `.env` as `GITHUB_TOKEN=github_pat_...`, then run `docker compose up -d --build`.

Before letting PatchPilot write to a repository you care about, protect its default branch on
GitHub (required reviews, no force pushes). See [Security](#security).

### Using a local model

Running the model on your own machine or network works well, with a few settings:

```dotenv
LLM_BASE_URL=http://192.168.1.50:8080/v1    # the model server
LLM_API_KEY=not-needed
LLM_MODEL=mlx-community/Qwen3-4B-Instruct-2507-4bit
TRUSTED_HTTP_HOSTS=192.168.1.50             # allow plain http to this host
LLM_CONTEXT_TOKENS=7000                     # the server's context window (prompt and reply together)
LLM_MAX_TOKENS=2500                         # longest reply; the same room is kept free in the context
LLM_CHARS_PER_TOKEN=4                       # see below
LLM_TIMEOUT_S=300                           # local models are slower
```

- **Model on the same machine as Docker:** use `http://host.docker.internal:PORT/v1`. Inside a
  container, `localhost` is the container itself.
- **On Linux, the model server must listen on all addresses,** not only `127.0.0.1`, or the
  containers cannot reach it: `OLLAMA_HOST=0.0.0.0 ollama serve`, `--host 0.0.0.0` for MLX,
  vLLM and llama.cpp, "Serve on Local Network" in LM Studio. Keep it behind your firewall.
  Docker Desktop on macOS and Windows does not need this.
- **`LLM_CONTEXT_TOKENS`** makes PatchPilot check every prompt before sending it. Without it, an
  oversized prompt can hang until the timeout. Large changes are then reviewed in parts, and
  nothing is ever cut.
- **`LLM_CHARS_PER_TOKEN`:** after a run, divide `prompt_chars` by `prompt_tokens` in any model
  step of `report.json` to get your model's real ratio. Round down a little.

### A different model per stage

`MODEL=provider:model` sets the model for every stage. A stage with its own line uses that
instead:

```dotenv
MODEL=openai_compatible:<model>          # every stage, unless named below (uses the LLM_* settings)
MODEL_REVIEW=lmstudio:<model>            # code review, on a second server
LMSTUDIO_BASE_URL=http://host.docker.internal:1234/v1
```

- **The stages:** `MODEL_SCOPE` (the orchestrator choosing what to run), `MODEL_PLANNING`,
  `MODEL_DEVELOPMENT`, `MODEL_REVIEW`, `MODEL_SECURITY`, `MODEL_RELEASE`.
- **The providers:** the built-in ones in [Model providers](#model-providers). **Any other name
  you choose** (lowercase letters, digits and `_`) is an OpenAI-compatible server with its own
  settings: `<NAME>_BASE_URL` (required), `<NAME>_API_KEY` (optional), and the size settings
  `<NAME>_CONTEXT_TOKENS`, `<NAME>_MAX_TOKENS`, `<NAME>_CHARS_PER_TOKEN`, `<NAME>_JSON_MODE`. So
  several servers can be used side by side, each with its own address, key and limits.
- **The value is split at the first colon,** so model names with colons work: `lmstudio:qwen3:4b`.
- **Without any `MODEL` line,** `LLM_MODEL` is used for every stage, exactly as before.
- **Each agent checks its own stage's settings when it starts.** If something is missing it
  keeps running but takes no work, and `--check` and its log say what: `docker compose logs code-review`. Settings of a provider
  that no stage uses are never checked, so they cannot get in the way.

### All settings

**Model**

| Setting | Default | Purpose |
|---|---|---|
| `MODEL` | not set | `provider:model` for every stage; without it, `LLM_MODEL` is used. See [A different model per stage](#a-different-model-per-stage). |
| `MODEL_<STAGE>` | not set | The model for one stage: `MODEL_SCOPE`, `MODEL_PLANNING`, `MODEL_DEVELOPMENT`, `MODEL_REVIEW`, `MODEL_SECURITY`, `MODEL_RELEASE`. |
| `LLM_MAX_TOKENS` | `2000` | Longest reply, in tokens. Sent to the provider as the reply cap, and the same room is kept free when prompt size is checked. Raise it if long replies are cut off. |
| `LLM_TIMEOUT_S` | `300` | Seconds allowed for one model call, for every provider. |
| `LLM_JSON_MODE` | `none` | `json_object` asks the provider to force JSON. Leave unset if the provider rejects it. |

The `LLM_*` size and JSON settings belong to the `openai_compatible` provider. Every other
provider has the same settings with its own prefix: `ANTHROPIC_`, `OPENAI_`, `HF_`, `OLLAMA_`, or
your own name's, for example `LMSTUDIO_MAX_TOKENS`.

**Provider keys and addresses**

| Setting | Default | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY`, `ANTHROPIC_BASE_URL` | empty, `https://api.anthropic.com` | Claude |
| `OPENAI_API_KEY`, `OPENAI_BASE_URL` | empty, `https://api.openai.com/v1` | OpenAI |
| `HF_TOKEN`, `HF_BASE_URL` | empty, `https://router.huggingface.co/v1` | Hugging Face |
| `OLLAMA_BASE_URL`, `OLLAMA_API_KEY` | `http://host.docker.internal:11434/v1` in Docker, `http://localhost:11434/v1` outside; empty | Ollama |
| `<NAME>_BASE_URL`, `<NAME>_API_KEY` | none | An OpenAI-compatible server under a name you choose |
| `TRUSTED_HTTP_HOSTS` | empty | Hosts that may be reached over plain `http`, comma-separated. Everything else needs `https`, except `localhost`. |

**Prompt size**

| Setting | Default | Purpose |
|---|---|---|
| `LLM_CONTEXT_TOKENS` | not set | The model's context window. When set, every prompt is checked before it is sent, leaving `LLM_MAX_TOKENS` free for the reply. |
| `LLM_CHARS_PER_TOKEN` | `3.5` | Characters per token, for the size estimate. |
| `MAX_PROMPT_CHARS` | `120000` | A hard cap on any prompt, also without a context window. |

**GitHub**

| Setting | Default | Purpose |
|---|---|---|
| `GITHUB_TOKEN` | empty | See [Create a GitHub token](#create-a-github-token). Without it: public repositories, read-only. |
| `GITHUB_BRANCH_PREFIX` | `patchpilot/` | Agents write only to branches that start with this. |
| `GITHUB_API_URL` | `https://api.github.com` | The GitHub API address. |
| `EXTRA_PROTECTED_PATHS` | empty | More files agents may never write, comma-separated, added to the [built-in list](#what-patchpilot-will-never-do). `infra/` is a folder at the root, `scripts/*.sh` the `.sh` files directly in `scripts/`, `*.tf` a file name in any folder. |
| `ISSUE_EXCERPT_CHARS` | `1500` | With `--issue`: how much of the issue the stages after planning get. Planning reads all of it, and the plan carries its requirements on. |

**Rework and reports**

| Setting | Default | Purpose |
|---|---|---|
| `REWORK_MAX_ROUNDS` | `2` | Most rework rounds in the `full` scope. `0` turns the loop off. |
| `RUN_REPORT_DETAIL` | `summary` | `full` also stores every prompt and reply. They contain repository content: keep it off for private code. |
| `PATCHPILOT_RUNS_DIR` | `runs` | Where reports are written when running without Docker. |

---

## Running without Docker

You can run everything as local processes with [uv](https://docs.astral.sh/uv/) and Python
3.11 or later.

```bash
uv sync
```

Start each agent in its own terminal. You only need the agents your scope uses; `code_review`,
for example, needs only the code review agent.

```bash
uv run --env-file .env python -m agents.analysis_planning_agent      # port 9101
uv run --env-file .env python -m agents.development_testing_agent    # port 9102
uv run --env-file .env python -m agents.code_review_agent            # port 9103
uv run --env-file .env python -m agents.security_agent               # port 9104
uv run --env-file .env python -m agents.integration_release_agent    # port 9105
```

Then run a request from another terminal:

```bash
uv run --env-file .env python -m orchestrator --repo https://github.com/OWNER/REPO --scope plan "Plan adding input validation"
```

Check everything with `uv run --env-file .env python -m orchestrator --check`. Outside Docker,
Ollama is found at `http://localhost:11434/v1`, and other servers on your machine at
`localhost`. To check one agent, read its card:
`curl http://127.0.0.1:9103/.well-known/agent-card.json` (it also names the agent's model).
Agent addresses can be changed with `ANALYSIS_PLANNING_AGENT_URL`, `DEVELOPMENT_TESTING_AGENT_URL`,
`CODE_REVIEW_AGENT_URL`, `SECURITY_AGENT_URL` and `INTEGRATION_RELEASE_AGENT_URL`.

Do not mix the two ways: an orchestrator outside Docker cannot reach agents inside it, because
no agent port is published.

---

## Command-line reference

```
orchestrator --repo REPO [--scope SCOPE] [--branch BRANCH] [--issue N] [--allow-write] [--max-rework N] REQUEST...
orchestrator --resume RUN_ID [--allow-write] [--max-rework N]
orchestrator --check
```

With Docker, start it as `docker compose run --rm orchestrator ...`; without Docker, as
`uv run --env-file .env python -m orchestrator ...`.

| Option | Required | Meaning |
|---|---|---|
| `REQUEST` | yes | What you want, in plain language |
| `--repo` | yes | `https://github.com/owner/repo` or `owner/repo`. Other hosts are refused. |
| `--scope` | no | `plan`, `code_review`, `security`, `review_and_security`, `plan_develop` or `full`. Without it, PatchPilot chooses. |
| `--branch` | no | An existing branch to review, with the read-only scopes. Not accepted with `plan_develop` or `full`: a run that writes always creates its own branch, `patchpilot/<run id>`. |
| `--issue` | no | An open issue the run is about. Every stage reads it; the pull request refers to it. |
| `--allow-write` | no | Allow commits and a pull request. Writing is never decided by the model alone. |
| `--max-rework` | no | Most rework rounds for this run (default 2). `0` turns the loop off. |
| `--resume` | no | Continue a saved run by its run id (see [Resuming a run](#resuming-a-run)). Use it instead of `REQUEST`, `--repo`, `--scope`, `--branch` and `--issue`. |
| `--check` | no | Check every stage's model settings, send one tiny request to each model, check the agents run with today's `.env`, then stop. Exit code `0` when all is good. |
| `--quiet` | no | No live lines while the run goes on; only the JSON summary at the end. |
| `--verbose` | no | Also print the orchestrator's own log lines. |

The live lines go to standard error and the JSON summary to standard output, so
`... > result.json` keeps the summary clean while you still watch the run.

### Everyday Docker commands

| Command | What it does |
|---|---|
| `docker compose ps` | Show which agents are running |
| `docker compose logs -f security` | Follow one agent's log |
| `docker compose up -d --build` | Rebuild and restart, after a code or `.env` change |
| `docker compose down` | Stop and remove the containers |

---

## Troubleshooting

| You see | What to do |
|---|---|
| `Missing required environment variable: ...` | The setting is missing from `.env`. Add it and run `docker compose up -d --build`. |
| `Agents not available: ...` | Those agents are not running. Check `docker compose ps` and `docker compose logs`. |
| `agent refused the service token` | The agents started with a different `A2A_SERVICE_TOKEN`. Run `docker compose up -d --build`. |
| `LLM_BASE_URL must be https, except for a model on this machine or in TRUSTED_HTTP_HOSTS` (or `<NAME>_BASE_URL ...`) | Add the model's host to `TRUSTED_HTTP_HOSTS`, then rebuild. |
| `PatchPilot is not set up yet` | Run `python3 configure.py` (or `./start`), or fill in `.env` by hand. Then `docker compose up -d`. |
| `the ... agent is not set up: ...` (in `--check`, a run, or the agent's log) | That agent's settings are incomplete; the message lists every problem. Fix `.env`, then `docker compose up -d`. |
| `cannot reach ollama at ...: is it running` | Start Ollama (or the model server named), or correct its address in `.env`. On Linux, the server must listen on `0.0.0.0` (see [Using a local model](#using-a-local-model)). |
| `Permission denied: 'runs/...'` (Linux) | Docker cannot write reports into `runs/`. Add `PATCHPILOT_UID` and `PATCHPILOT_GID` to `.env` (the output of `id -u` and `id -g`). If Docker created `runs/` itself, fix it with `sudo chown -R "$(id -u):$(id -g)" runs`. |
| `env file .../.env not found` | Your Docker Compose is older than 2.24. Update Docker, or create `.env` first with `python3 configure.py`. |
| `Stopped before any work: ... use a model that is not set up` | A stage's provider is missing its key or address; each line names the stage and the setting. Fill it in, or point that stage at a provider that is ready. Then `docker compose up -d`. |
| `... has no model named '...'; did you mean ...?` | The model name is misspelled or retired. Use one of the names offered. |
| `the ... agent runs with ..., but .env now says ...` | `.env` changed after the agents started. Run `docker compose up -d`. |
| `... refused the key` | The key is wrong, expired, or lacks a permission (Hugging Face: "Make calls to Inference Providers"). |
| `... the account has no credit left or reached a spending limit` | Add credit with that provider (Hugging Face free accounts have none), or choose another model. PatchPilot does not retry this. |
| `the reply was cut off at the reply limit ...; raise ..._MAX_TOKENS` | The answer was longer than allowed. Raise the setting it names. |
| `Ollama cut the prompt` | Ollama's context is too small for the prompt. Start Ollama with a larger `OLLAMA_CONTEXT_LENGTH` and set `OLLAMA_CONTEXT_TOKENS` to the same number. |
| `Scope '...' changes the repository; allow it with --allow-write` | Add `--allow-write`, and make sure `GITHUB_TOKEN` is set. |
| `writing to GitHub needs GITHUB_TOKEN` | Writing always needs a token, even on a public repository. See [Create a GitHub token](#create-a-github-token). |
| `The request does not match a supported scope` | Rephrase the request, or pass `--scope`. |
| `the reply did not match ...` | The model kept answering in the wrong shape, even after being told what was wrong. Use a stronger model for that stage. |
| `the prompt is about N tokens, but the model takes at most M` | Planning or development input is too large for the model. Name fewer files, make a smaller change, or use a model with a larger context. |
| A run hangs for many minutes, then fails | The prompt is too large and `LLM_CONTEXT_TOKENS` is not set. Set it (see [Using a local model](#using-a-local-model)). |
| Review or security takes much longer than usual | The change is being reviewed in parts. The run report lists them under `review_parts`. |
| `could not reach GitHub (ConnectError)` | A network or DNS hiccup. Reads are retried automatically; if it keeps happening, check your network or Docker's DNS. |
| `GitHub denied the call: without a token it allows only 60 calls an hour` | Set `GITHUB_TOKEN`; a read-only token for public repositories is enough, and raises the limit to 5,000. |
| Outcome `blocked`, no pull request | Working as designed: a critical or high finding is still open. The pending list and `report.md` show which. `--resume RUN_ID --allow-write` gives it one more rework round. |
| `branch ... has changed since PatchPilot last wrote to it` | Someone pushed to the work branch. PatchPilot will not write to a branch it no longer controls; start a new run. |
| `Scope '...' writes to a new branch of its own ...; leave out --branch` | Writing scopes always create their own branch. Use `--branch` only to review an existing branch. |
| `branch ... already exists; PatchPilot writes only to a branch it creates` | A branch with the run's name is already there. Start a new run, which gets a new id and branch. |
| `pull request #N is already open for branch ...` | Someone opened a pull request from PatchPilot's branch. Look at it on GitHub, close it, or start a new run. |
| `agents may not write ...: it matches the protected pattern ...` | The change needs a protected file (CI, Docker, build, dependencies, access). A person must make that change. |
| `#N is a pull request, not an issue` / `issue #N is closed` | `--issue` takes an open issue only. |
| Development `FAILED`: "the plan names no file PatchPilot may change" or "changed files it may not change" | The plan pointed only at protected files, or the model kept changing files the plan did not name. The error names the files; nothing was written. Name the files in your request, or make that change yourself. |
| `has finished (outcome ...); there is nothing to resume` | Only failed, stopped or blocked runs can be resumed. |
| `this run is already being resumed ...` | Another resume of the run is going on. If none is, delete the `resume.lock` file named in the message. |
| `the saved report of run ... could not be read` | The run was saved by a version of PatchPilot this one cannot read. Start a new run. |

---

## Security

**Before you let PatchPilot write to a repository:**

- [ ] Protect the default branch on GitHub: required reviews, no force pushes.
- [ ] Use a fine-grained token limited to that repository, with a short expiry.
- [ ] Use a strong, private `A2A_SERVICE_TOKEN`.
- [ ] Read every pull request in full before merging. Never merge automatically.

### What PatchPilot will never do

These rules are enforced in code ([common/github.py](common/github.py)), not asked of the model.
Whatever the model writes, the only things a run can leave in your repository are **one new
branch, its commits, and one pull request.**

- **Only three kinds of write exist.** Create a branch, write a file on it, open a pull request
  from it. Every other call that changes something is refused before it leaves, so PatchPilot
  cannot merge, force-push, delete a branch, create tags, or close or comment on any issue or
  pull request.
- **Only its own branch.** A run that writes creates a new branch named after the run
  (`patchpilot/<run id>`) and refuses one that already exists. Before each later write it checks
  the branch is still at the commit it last wrote. It never writes to your default branch.
- **Only its own pull request.** If a pull request is already open from its branch, PatchPilot
  stops instead of reusing it.
- **Only the files the plan named.** Development may change only the files the plan lists. If the
  model changes any other file, it is asked once more; if it still does, nothing is written.
- **Never protected files.** Files that run code in builds or CI, decide what gets installed, or
  control access are never written:
  - CI: `.github/`, `.circleci/`, `.gitlab/`, `.husky/`, `.devcontainer/`, `.gitlab-ci.yml`,
    `Jenkinsfile`, `azure-pipelines.yml`, `.travis.yml`, `.pre-commit-config.yaml`
  - Containers and builds: `Dockerfile*`, `*.dockerfile`, `Containerfile`, `docker-compose*`,
    `compose.yml`, `Makefile`, `*.mk`
  - Dependencies: `package.json`, `pyproject.toml`, `setup.py`, `setup.cfg`, `requirements*.txt`,
    `Pipfile`, `go.mod`, `Cargo.toml`, `Gemfile`, `pom.xml`, `build.gradle*`, `settings.gradle*`,
    `.npmrc`, `.gitmodules`, and every lock file
  - Access and secrets: `CODEOWNERS`, `.env*`

  Add your own with `EXTRA_PROTECTED_PATHS`; the built-in ones cannot be removed. A request that
  needs one of these files is left to you, and the plan says so.
- **Never closes an issue.** Pull requests say `Refs #N`, never `Fixes #N`.

### What else keeps you safe

- **Writing needs your permission.** Scopes that change code need `--allow-write`, and every file
  is checked before the first write.
- **The model never holds your token.** Only agent code reads `GITHUB_TOKEN`; it never goes into
  a prompt, a message between agents, or the orchestrator.
- **Untrusted text stays data.** Repository files, diffs, issues and earlier reports go to the
  model as data, with an instruction never to follow instructions inside them. Every reply is
  checked against a schema.
- **Gates are code.** Whether a pull request may open is decided by code from the findings, not
  by the model.
- **Agents are locked down.** Every message between services carries the shared token, compared
  in constant time. Agent addresses come only from configuration. Containers run as a non-root
  user, with a read-only filesystem, all capabilities dropped and no published ports.
- **Encrypted connections.** The model and the agents must use `https`, except `localhost` and
  hosts you list in `TRUSTED_HTTP_HOSTS`. With a plain-http model server, prompts and code travel
  unencrypted on that network.
- **Limits.** File size, prompt size, number of files and diff size are all capped.

---

## Design decisions

The guiding idea: **the model drafts; code decides.** A language model writes plans, code,
reviews and pull request text. Plain code decides what is read, what is written, whether a gate
passes, and what the report says happened.

| Decision | Why |
|---|---|
| Each stage is a separate A2A agent service | Agents can be developed, restarted, scaled or replaced on their own, instead of one process chaining model calls. |
| A fixed set of scopes, chosen by one model call (or `--scope`) | Runs stay predictable: the model picks a mode from a short list and never invents an agent sequence or skips a safety stage. |
| Agents fetch, think, apply; the model calls no tools | Works with small local models, and every GitHub action stays in reviewed code. The model never sees the GitHub token. |
| Each stage receives only the previous stage's report | Smaller prompts, and less room for one stage's text to steer another. Agents keep only what they need of it; the gates always use the full reports. |
| Every model reply and agent report is schema-checked | Downstream code works with typed, checked data, never free text. |
| Facts in reports are set by code | File lists, commit ids, gate results and readiness come from what actually happened, not from what the model claims. |
| Gates are decided in code | A critical or high finding from review or security blocks the pull request through one code check, not a model judgement. |
| Nothing is cut to make a prompt fit | Review and security must see every changed line. Changes too large for one call are reviewed in parts and the reports merged; other stages stop with a clear message instead of silently dropping input. |
| A bounded rework loop, at most two rounds | Blocking findings go back to development instead of ending the run. Rounds are capped and re-checks mark earlier findings resolved or still open, because model reviews are not perfectly consistent and could otherwise chase new findings forever. |
| Non-blocking findings are never hidden | Medium and low findings do not stop a pull request, but code writes them into its description. |
| "Completed" never hides a blocked release | A run has a status and an outcome, with a pending list and exit codes to match. |
| Retries only where they are safe | Model calls and GitHub reads are retried; writes never are, because repeating a write could duplicate a branch, commit or pull request. |
| Every run leaves a report | A run that ends without a pull request must say exactly why. |
| Runs can be resumed, but only on PatchPilot's own branch | A failed or blocked run continues from its saved report instead of starting over. Before every write, PatchPilot checks the branch is still at the commit it last wrote, so it never builds on changes it did not make. |
| A run leaves only a new branch, its commits and one pull request | The repository must stay clean: everything else a person owns. The three allowed writes are a list in code, so merging, force-pushing, deleting or commenting cannot happen through any code path, whatever the model writes. |
| A writing run always creates its own branch | Writing to an existing branch, even one with PatchPilot's prefix, could mix PatchPilot's commits into someone's work. `--branch` is for reviewing only. |
| Development changes only the files the plan named | The plan is reviewed before code is written; a change that drifts beyond it is refused rather than trusted. The model is asked once more, since small models sometimes touch an extra file by mistake. |
| Build, CI, dependency and access files are never written | They run code or decide what is installed, so a wrong change there does harm before anyone reviews it. These changes are left to a person. |
| An issue focuses the whole run | Every stage reads it, so planning, coding and review all judge the work against the same issue. Pull requests refer to it but never close it: a person decides when it is done. |

---

## Project layout

```
PatchPilot/
├── agents/                     one package per agent; each runs as its own server
│   ├── analysis_planning_agent/    port 9101
│   │   ├── __main__.py             the Agent Card, and starting the server
│   │   ├── logic.py                run(): fetch → model → result
│   │   └── prompts.py              the agent's instructions
│   ├── development_testing_agent/  port 9102 (same files)
│   ├── code_review_agent/          port 9103
│   ├── security_agent/             port 9104
│   └── integration_release_agent/  port 9105
├── orchestrator/               runs once per request
│   ├── __main__.py                 the command line
│   ├── scope.py                    scopes, their stages and the rework rule
│   ├── workflows.py                runs the stages, including the rework loop
│   ├── resume.py                   --resume: load a saved run and find where to restart
│   ├── state.py                    where the stage loop stands
│   ├── client.py                   talks to the agents over A2A
│   ├── outcome.py                  the run's outcome and pending list
│   ├── report.py                   writes report.md and report.json
│   ├── preflight.py                the checks before any work, and --check
│   └── live.py                     the live lines showing each hand-off
├── common/                     shared code
│   ├── llm.py                      the one function agents call to ask a model (retries, prompt budget)
│   ├── github.py                   the only code that calls GitHub (reads, branch, commits, PR)
│   ├── gates.py                    the gate rules and the findings record across rounds
│   ├── stage.py                    shared agent steps: pick and read files, review in parts
│   ├── a2a_server.py               turns a run() function into an A2A agent
│   ├── trace.py                    records each step for the run report
│   └── config.py                   required settings, trusted hosts
├── providers/                  one file per model provider, chosen per stage
│   ├── base.py                     the contract every provider follows, and the failure kinds
│   ├── registry.py                 which provider and model each stage uses (MODEL, MODEL_<STAGE>)
│   ├── catalog.py                  suggested models and key pages (used by configure.py)
│   ├── anthropic.py                Claude, in its own format
│   ├── openai_style.py             shared code for servers that speak the OpenAI way, used by:
│   ├── openai.py                   OpenAI
│   ├── huggingface.py              Hugging Face's router (open models)
│   ├── ollama.py                   Ollama, with the silent-cut check
│   └── openai_compatible.py        any other server, with the LLM_* settings
├── schemas/                    the data exchanged between services (Pydantic models)
├── tests/                      tests, including a whole run against a fake model and GitHub:
│                                   uv run python -m unittest discover -s tests -t .
├── configure.py                the setup questions; writes .env
├── start, start.ps1            one command: setup (first time), start the agents, check
├── runs/                       run reports (created on first run; not committed)
├── Dockerfile                  one image for all six services
├── docker-compose.yml          the five agents and the orchestrator on a private network
├── .env.example                the settings template
├── pyproject.toml, uv.lock     dependencies, with exact versions
```

Every agent is built the same way, in [common/a2a_server.py](common/a2a_server.py): `make_card()`
describes it, `LogicExecutor` runs its `logic.run()` for each message and returns the result,
`build_app()` adds the routes and the token check, and `serve()` starts it.

---

## Extending PatchPilot

**Add an agent**

1. Copy an agent folder under `agents/` and give it a new name and port.
2. Edit its `prompts.py`, its `logic.py` (`run(task) -> YourReport`) and its card in `__main__.py`.
3. Add its report schema under `schemas/`.
4. Register it in `AGENTS` in [orchestrator/workflows.py](orchestrator/workflows.py).
5. Add a service for it in [docker-compose.yml](docker-compose.yml), and add its name to
   `TRUSTED_HTTP_HOSTS` there.

**Add a scope:** add a value to `Scope`, its stage list to `STAGES`, and one line describing it
to `SCOPE_PROMPT`, all in [orchestrator/scope.py](orchestrator/scope.py). To give it a rework
loop, add a rule to `REWORK` in the same file.

**Switch models:** change `MODEL` (or `LLM_BASE_URL`, `LLM_API_KEY` and `LLM_MODEL`) in `.env`,
or give one stage its own `MODEL_<STAGE>` line, then run `docker compose up -d --build`.

**Add a provider:** a server that speaks the OpenAI way needs no code: give it a name of your
own (see [A different model per stage](#a-different-model-per-stage)). A provider with its own
way of talking gets a file in `providers/` with `build(model, model_setting, env)`, following
the contract in [providers/base.py](providers/base.py), and one line in `BUILT_IN` in
[providers/registry.py](providers/registry.py). Run the tests with
`uv run python -m unittest discover -s tests -t .`.

---

## Limitations

- **No code execution.** Agents cannot run tests, linters or builds yet; reports say so, and pull
  requests are marked `READY_WITH_WARNINGS`.
- **Review quality depends on the model.** A small local model may miss problems or report
  findings that are not real. The gates trust the severities the model assigns.
- **Small context windows are slow, not lossy.** Large changes are reviewed in parts, one model
  call each; problems that span parts may be missed. Planning and development cannot be split,
  so their input must fit in one call.
- **Prompt size is estimated, not counted** (`LLM_CHARS_PER_TOKEN`).
- **Agent task history is kept in memory** and lost when an agent restarts.
- **One GitHub token for all agents.** Planning, review and security only need read access.
- **Hosted providers are tested against recorded answers**, not live keys, in the test suite.
  Run `--check` with your key: it sends one real request to each model.
- **JSON is asked for in the prompt** with every provider; providers' own "force JSON" features
  are not used yet.

## Roadmap

Next:

- A `--dry-run` mode: every stage runs, nothing is written to GitHub, and the would-be branch,
  commits and pull request go into the run report
- A full scan of the repository, in batches, when there is no issue

Later:
- Sandbox containers that run the repository's tests before code review
- An HTTP API for the orchestrator, so it can run as a long-lived service
- Separate read-only and write GitHub tokens per agent
- Each provider's own "force JSON" feature, tool calls, and automatic context sizes for local servers
