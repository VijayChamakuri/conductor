# Conductor

Conductor runs an LLM agent the way you would run a job: every step is an event in Postgres, a killed process resumes from the last committed step instead of repeating work it already paid for, tool calls sit behind an executor a sandbox can replace, and a response cache plus per-run budget caps keep a small API balance from disappearing into a loop.

The 2-minute demo, recorded at 1:51:

https://github.com/user-attachments/assets/f2425e95-93c4-47a7-a371-5d8ec8a27b55

Day 1 is the Python runtime. `conductor show` prints the event log. A read-only list and timeline of the same log is in `viewer/`.

## Architecture

```mermaid
flowchart TD
  CLI["CLI: run / resume / show"] --> Loop[Agent loop]
  Loop --> Fold[Fold the event log]
  Fold --> DB[(Postgres events)]
  Loop --> Budget[Budget check]
  Loop --> Router[Model router]
  Router --> Cache[Response cache]
  Cache --> DB
  Router --> Anthropic[Anthropic Messages API]
  Router --> Compat["OpenAI-compatible: OpenAI, Groq, Ollama, Gemini"]
  Router --> Fake[Fake provider]
  Loop --> Exec[Tool executor]
  Exec --> Local[Local executor]
  Exec --> Docker[Docker sandbox]
  Local --> Shell[shell]
  Local --> Files[file read / write / patch]
  Local --> HTTP[HTTP GET / POST]
```

A run is the `events` table. The loop does not keep the conversation in memory. Each iteration folds the log into a `RunState`, then does one thing: execute the next pending tool, stop because a budget cap is already exceeded, ask the model, or record the model's final answer. `conductor resume` is the same function in a new process.

Model responses are stored in full, including provider blocks such as Anthropic thinking signatures, so a later replay mode can answer from the log. The response cache is separate and shared across runs: the same normalized request does not call the provider again.

Tools implement one executor interface. The default is local: shell, file, and HTTP run on the machine, inside a per-run workspace directory, with a timeout on the shell and with API keys stripped from the shell environment. `--sandbox docker` runs the same tools in a container. The event types do not change.

The choices and the reasons are in `docs/adr/`:

1. [Event sourcing on Postgres](docs/adr/0001-event-sourcing-on-postgres.md)
2. [Python first](docs/adr/0002-python-first.md)
3. [Idempotency keys](docs/adr/0003-idempotency-keys.md)
4. [Response cache and budget defaults](docs/adr/0004-response-cache-and-budgets.md)
5. [Pluggable providers](docs/adr/0005-pluggable-providers.md)
6. [Docker sandbox](docs/adr/0006-docker-sandbox.md)
7. [Eval methodology](docs/adr/0007-eval-methodology.md)
8. [MCP client](docs/adr/0008-mcp-client.md)
9. [OpenTelemetry](docs/adr/0009-opentelemetry.md)
10. [Eval suites and jobs](docs/adr/0010-eval-suites-and-jobs.md)

## What a run guarantees

- An observation that was committed is not applied again. The tool's idempotency key is unique per run.
- A model response that was received is not paid for again. The cache row is written before the event, so a crash in between is still a cache hit.
- The tool that was running at the moment of the crash can run once more. Its result was not committed, and a shell command cannot be rolled back. Completed steps are not part of that window.
- Two `conductor resume` processes for the same run take a Postgres advisory lock. The process that dies drops the lock with its connection.

## Budget defaults

Sized for an Anthropic balance of about $5. All four caps are on unless you change them.

| Cap | Default | Stops the run when |
| --- | --- | --- |
| Dollars | `$0.05` per run | Estimated cost reaches the cap. One hundred capped runs are $5. |
| Tokens | `50000` billed tokens | Input plus output tokens reach the cap. Cache hits bill zero. |
| Wall time | `120` seconds | Active model and tool time reaches the cap. Time spent dead does not count. |
| Steps | `8` model calls | The next model call would be the 9th. Tools from the 8th call still run. |

The default model is Claude Haiku 5.5 (`claude-haiku-5-5`), the cheapest current Claude model. Thinking is disabled and effort is `low`. A single reply is also capped at 1024 output tokens. Dollar figures in `conductor show` are estimates from `src/conductor/pricing.py` (Anthropic list prices as of 2026-12-03). The provider invoice is the bill. Unknown model ids are priced at a high fallback so a typo cannot sneak past the cap.

Crossing a cap appends `BudgetExceeded` and stops. The process exits `2`. A finished run exits `0`. A failed run exits `1`.

## Setup in VS Code

You need Python 3.12, [uv](https://docs.astral.sh/uv/), and Docker (Docker Desktop on macOS and Windows, Docker Engine on Linux). The editor steps are the same on each platform. Open this folder in VS Code, install the recommended extensions when prompted (Python, Ruff, Mypy), and use the interpreter at `.venv/bin/python` after `uv sync` (on Windows, `.venv\Scripts\python.exe`).

### 1. Install uv

macOS and Linux:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Windows (PowerShell):

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Open a new terminal so `uv` is on `PATH`.

### 2. Clone and install

```bash
git clone https://github.com/VijayChamakuri/conductor.git
cd conductor
uv sync --all-groups
```

`uv sync` creates `.venv` and installs the `conductor` command into it.

### 3. Configure Anthropic

```bash
cp .env.example .env
```

On Windows PowerShell, `Copy-Item .env.example .env`.

Edit `.env` and set `ANTHROPIC_API_KEY`. Leave `CONDUCTOR_PROVIDER=anthropic` and `CONDUCTOR_MODEL=claude-haiku-5-5`. `.env` is gitignored. Do not commit it.

### 4. Start Postgres and migrate

```bash
docker compose up -d --wait
uv run conductor db init
```

This starts Postgres 16 with pgvector, publishes `localhost:5432`, and applies `src/conductor/migrations/001_init.sql`. The database password in `.env.example` is for this local container only.

### 5. Run a task and read the log

```bash
uv run conductor run "Create a file named hello.txt whose contents are exactly: hello from conductor"
uv run conductor show <run_id printed above>
```

`show` prints the status, the estimated cost, and every event in order. If a run is still `running` (the process was killed, the laptop slept), continue it:

```bash
uv run conductor resume <run_id>
```

The workspace for that run is `workspaces/<run_id>/`. Those directories are gitignored.

## Run without spending the Anthropic balance

The loop does not change. Point the router at another provider and set `CONDUCTOR_MODEL` to a model that provider actually serves. A Haiku model id sent to Ollama or Groq will just be rejected by that endpoint.

**Ollama, local, no key.** Install [Ollama](https://ollama.com/), pull a model, then in `.env`:

```bash
CONDUCTOR_PROVIDER=ollama
CONDUCTOR_MODEL=llama3.2
OLLAMA_BASE_URL=http://localhost:11434/v1
```

`llama3.2` is an example of the shape. Use the name you pulled. Dollar estimates for Ollama are `$0`. Step, token, and wall caps still apply. The model has to support tool calling or it will not drive the file and shell tools.

**Groq free tier.** Create a key in the Groq console, then:

```bash
CONDUCTOR_PROVIDER=groq
GROQ_API_KEY=your-key
CONDUCTOR_MODEL=the-model-id-your-account-serves
```

**Gemini free tier.** Gemini is reached through its OpenAI-compatible endpoint:

```bash
CONDUCTOR_PROVIDER=gemini
GEMINI_API_KEY=your-key
CONDUCTOR_MODEL=the-gemini-model-id
```

**No key at all.** `CONDUCTOR_PROVIDER=fake` runs a built-in script that writes `hello.txt` and finishes. Tests and CI use this path. It is the right way to confirm Postgres, the event log, and the CLI before a key is involved:

```bash
uv run conductor run "Create hello.txt" --provider fake
```

Groq, Gemini, and Ollama are priced at `$0` in `pricing.py` because those are the free paths. Add a price row before using a paid tier of either, or the dollar cap will not see the spend.

## CLI

```text
conductor run "<task>" [--provider NAME] [--model ID]
                       [--max-steps N] [--max-dollars N]
                       [--max-tokens N] [--max-wall-seconds N]
conductor show <run_id>
conductor resume <run_id>
conductor db init
conductor db migrate
```

`db init` and `db migrate` both apply pending SQL files. They are safe to run more than once.

```text
conductor eval run [--provider NAME] [--model ID] [--sandbox local|docker]
                   [--tasks IDS] [--k N] [--concurrency N] [--no-cache]
conductor eval report EVAL_JSON
conductor eval compare BASELINE CURRENT
conductor eval baseline EVAL_JSON --output evals/baseline.json
conductor run TASK --crash-after model|model-responded|tool|observation
conductor run TASK --fallback PROVIDER --mcp MCP_COMMAND
conductor replay RUN_ID
conductor chaos --n N --seed SEED --cover
```

`eval compare` prints a diff and exits 1 when a previously passing task regresses, the solved count drops, or a recorded cost or token ceiling is exceeded. `--significance` uses a paired bootstrap interval instead of that per-task rule. `--suite tau` and `--suite triage` are extra suites; the default is `core`. `swebench estimate` prints a Haiku dollar ceiling and does not call a model. `retrieval eval` prints recall@k for the local search tool. `run --crash-after` exits 3 at a commit boundary. `replay` re-folds the log and does not call a model or a tool. `chaos` SIGKILLs fake-provider runs at those boundaries and resumes them. `--fallback` is used only when the primary provider errors. `--mcp` adds tools from one stdio MCP server. Traces are off unless `OTEL_TRACES_EXPORTER` is set. A collector that is down logs one warning and does not slow the run. See [docs/otel.md](docs/otel.md).

Flags override the environment for that process. They are copied onto `RunStarted`. A later `resume` keeps the provider, model, and caps the run started with, and reads the API key from the current environment.

## Development

```bash
docker compose up -d --wait
uv sync --all-groups
git config core.hooksPath .githooks
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

`.githooks/pre-push` runs the same `uv run ruff check .` (and `ruff format --check`) as CI, so a test import that Ruff would reject on GitHub is rejected before the push.

Pytest needs the database from `docker compose` (or any Postgres 16 with pgvector at `DATABASE_URL`). The suite does not call Anthropic, OpenAI, Groq, or Gemini. CI runs the same checks against a `pgvector/pgvector:pg16` service container.

What the tests cover:

- A Hypothesis property test: folding any prefix of a generated run equals replaying that prefix, and the counters match a walk of the events that does not use `apply_event`.
- The same prefix property on a real run loaded back out of Postgres.
- Idempotency: a second apply of a recorded tool does not execute it, and a second observation row with the same key is rejected.
- Crash and resume: kill after a model response (no second provider call), kill after an observation (the tool is not run again), kill before the observation commits (that one tool runs again).
- Two threads resuming one run execute the tool once.
- Dollar, token, wall, and step caps append `BudgetExceeded` and stop.
- A second run of the same task does not call the provider.
- Tool JSON Schemas, path escape, shell timeout, shell environment scrubbing, and HTTP GET/POST.
- Anthropic and OpenAI-compatible request and response shapes, including redaction of an API key in an error body.

## Layout

```text
src/conductor/
  cli.py            Typer commands
  loop.py           Fold, act, append
  fold.py           Pure event fold
  store.py          Append-only log, run lock, cache
  pricing.py        Token price table
  migrations/       Plain SQL
  models/           Anthropic, OpenAI-compatible, fake, cache
  tools/            shell, file, http, local executor
  sandbox/          Docker executor and the in-container tool runner
  evaldata/tasks/   the 20-task eval set
docs/adr/           Why the runtime is shaped this way
tests/              pytest + Hypothesis
```

## Sandbox

`conductor run` still executes tools on this machine. That is the default, named `local`, because it is the path a laptop already uses and because Docker is optional. For a task you have not read, select the Docker sandbox:

```bash
docker build -t conductor-sandbox:local docker
uv run conductor run "Create hello.txt containing hello from conductor" --sandbox docker
```

The container has no network unless `CONDUCTOR_SANDBOX_ALLOW` lists hosts or CIDRs, a read-only root, a pid and memory limit, and an environment that is not a copy of yours. The workspace is mounted at `/workspace`. An eval task that declares a fixture server is the exception: the fixture is on an internal Docker network at `http://fixture:8080`, and tool containers join only that network. Details are in [ADR 0006](docs/adr/0006-docker-sandbox.md).

## Eval

Twenty tasks live in `src/conductor/evaldata/tasks`. A checker reads the workspace or runs the fixture unit test. Nothing in the score is a model's opinion. Methodology is [ADR 0007](docs/adr/0007-eval-methodology.md).

Smoke, no key, tools on this machine:

```bash
uv run conductor eval run --provider fake --sandbox local --tasks write-hello --k 1 --concurrency 1
uv run conductor eval report results/EVAL_JSON
```

`EVAL_JSON` is the `json:` path the run printed. A full run with Anthropic, still on the local sandbox:

```bash
uv run conductor eval run --provider anthropic --model claude-haiku-5-5 --sandbox local --k 1 --concurrency 1
```

The same command with `--sandbox docker` uses the image built above. Add `--no-cache` when the run is a measurement; without it, a repeated attempt replays the cached model response and bills nothing. `--k 3` is three attempts per task. Each attempt has its own cache key, so attempt 2 is not a free copy of attempt 1. Running the same command again, with the same attempt indexes and without `--no-cache`, is a cache hit. The report then shows that billed cost beside the model cost of the cached calls.

The eval stops when estimated spend reaches `CONDUCTOR_EVAL_MAX_DOLLARS` (default `$2`), which is separate from the per-run cap. `--provider fake` replays each task's `gold.json` instead of the hello.txt demo script, so the 20 tasks can run with no API key. That pass count is the checker accepting a known script. It is not a model score.

Every pull request and every push to `main` runs those 20 tasks in the Docker sandbox and fails if a previously passing task regresses. The comparison is `conductor eval compare`. How to update [evals/baseline.json](evals/baseline.json) on purpose is in [evals/README.md](evals/README.md). A separate workflow runs the Anthropic eval only when someone starts it by hand, and only if the `ANTHROPIC_API_KEY` repository secret exists, under the same `$2` cap.

## Benchmarks

One measured Anthropic run is recorded in [BENCHMARKS.md](BENCHMARKS.md). Commit `5561a89`, model `claude-haiku-5-5`, Docker sandbox, k=1, `--no-cache`: **20/20 solved**, mean pass@1 **1.000**, billed **$0.01015880**, **81164** model tokens. k=1 is a single attempt on small deterministic tasks. The score is this harness scoring itself, not an external benchmark. A k=3 run is planned and has no numbers yet.

## Status and roadmap

The orchestrator stays Python. [ADR 0002](docs/adr/0002-python-first.md) is unchanged on that point. TypeScript is the UI over the same log, not a second runtime.

Done:

- Event-sourced Python loop, resume, response cache, and budget caps.
- Docker sandbox and the 20-task checker eval.
- Bootstrap CI: ruff, mypy, pytest, and the fake eval smoke, in `.github/workflows/ci.yml`.
- Eval regression gate: every pull request runs the 20 tasks with the fake provider in Docker and fails if a passing task regresses.
- A minimal read-only Next.js trace viewer in `viewer/`: a runs list and one run's events. It queries Postgres. It is not a TypeScript API.
- `conductor replay` checks that a log folds to one final state, without calling a model or a tool.
- Crash boundaries `model`, `model-responded`, `tool`, and `observation`, and `scripts/chaos.sh` which SIGKILLs a fake run at one of them and resumes. See [ADR 0003](docs/adr/0003-idempotency-keys.md).
- An MCP client for one stdio server. Tools share the executor, the budgets, and the event log. See [ADR 0008](docs/adr/0008-mcp-client.md). Conductor is not an MCP server.
- One fallback provider, recorded on `ModelResponded` as `fallback_from`. See [ADR 0005](docs/adr/0005-pluggable-providers.md).
- OpenTelemetry spans for the run, each model call, and each tool call, off unless `OTEL_TRACES_EXPORTER` is set. See [ADR 0009](docs/adr/0009-opentelemetry.md) and [docs/otel.md](docs/otel.md).
- Eval suites beyond the original 20: `tau` (tool tasks checked by JSON database state) and `triage` (label, relevant file, minimal repro). They are not in the default gate. See [ADR 0010](docs/adr/0010-eval-suites-and-jobs.md).
- A SWE-bench Lite harness for 10 pinned instances, a local fixture grader, and `conductor swebench estimate` (a dollar ceiling, not a measured score). Upstream images are linux/amd64.
- A `search` tool: BM25 plus a local hash embedding in pgvector. recall@5 on the labeled set is in [BENCHMARKS.md](BENCHMARKS.md).
- `eval_jobs` rows a future orchestrator can insert. A Python claim uses `FOR UPDATE SKIP LOCKED`. No TypeScript orchestrator yet.

Next:

- A TypeScript API and orchestrator that inserts `eval_jobs`. Python workers already know how to claim a row. The viewer is not that API.
- A paid SWE-bench Lite run, only after the estimate is approved. Not measured.
- A Grafana dashboard. Jaeger is the local trace UI. Grafana is not wired up.
- Hosting Conductor itself as an MCP server.

Later:

- gVisor or Firecracker, and a warm sandbox pool.
- A GitHub App.
- A GRPO and LoRA training gym.

k=3 has not been run. Nothing in Next, Later, or the list above is implied by the k=1 Anthropic table.

## License

Apache-2.0. Copyright 2026 Vijay Chamakuri.
