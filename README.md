# Conductor

Conductor runs an LLM agent the way you would run a job: every step is an event in Postgres, a killed process resumes from the last committed step instead of repeating work it already paid for, tool calls sit behind an executor a sandbox can replace, and a response cache plus per-run budget caps keep a small API balance from disappearing into a loop.

The 2-minute demo, recorded at 1:51:

https://github.com/user-attachments/assets/f2425e95-93c4-47a7-a371-5d8ec8a27b55

A TypeScript API in `api/` accepts runs and owns their job state. Python workers claim jobs from a Postgres queue and drive the agent loop. `conductor show` prints the event log. A read-only list and timeline of the same log is in `viewer/`.

## Architecture

```mermaid
flowchart TD
  CLI["CLI: run / resume / show / cancel"] --> API["API + orchestrator (TypeScript, api/)"]
  API --> DB
  API --> Jobs[(Postgres run_jobs queue)]
  Worker["conductor worker (Python)"] -->|claim: FOR UPDATE SKIP LOCKED| Jobs
  Worker --> Loop[Agent loop]
  Loop --> Fold[Fold the event log]
  Fold --> DB[(Postgres events)]
  Loop --> Budget[Budget check]
  Loop --> Router["Model router: retries, structured output, fallback chain"]
  Router --> Cache[Response cache]
  Cache --> DB
  Router --> Anthropic[Anthropic Messages API]
  Router --> OpenAI[OpenAI chat completions]
  Router --> Gemini[Gemini generateContent]
  Router --> Compat["openai_compat: any base URL (vLLM, Ollama, Groq)"]
  Router --> Fake[Fake provider]
  MCP["conductor mcp serve"] --> API
  Loop --> Exec[Tool executor]
  Exec --> Local[Local executor]
  Exec --> Docker[Docker sandbox]
  Local --> Shell[shell]
  Local --> Files[file read / write / patch]
  Local --> HTTP[HTTP GET / POST]
```

A run is the `events` table. The loop does not keep the conversation in memory. Each iteration folds the log into a `RunState`, then does one thing: execute the next pending tool, stop because a budget cap is already exceeded, ask the model, or record the model's final answer. `conductor resume` is the same function in a new process.

`POST /runs` writes the run, its `RunStarted` event, and a queued `run_jobs` row in one transaction. A worker claims the row, holds a lease it renews while it works, and drives the loop. If the worker dies, the lease runs out, the API's orchestrator requeues the job, and another worker folds the log and continues. A job whose leases keep expiring fails after `max_attempts` (default 3). See [ADR 0011](docs/adr/0011-typescript-api-python-workers.md).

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
11. [TypeScript API, Python workers, Postgres as the queue](docs/adr/0011-typescript-api-python-workers.md) (supersedes 2)
12. [Model router](docs/adr/0012-model-router.md)
13. [Sandbox: runtime, limits, egress allowlist, warm pool, browser](docs/adr/0013-sandbox.md)

## What a run guarantees

- An observation that was committed is not applied again. The tool's idempotency key is unique per run.
- A model response that was received is not paid for again. The cache row is written before the event, so a crash in between is still a cache hit.
- The tool that was running at the moment of the crash can run once more. Its result was not committed, and a shell command cannot be rolled back. Completed steps are not part of that window.
- Two `conductor resume` processes for the same run take a Postgres advisory lock. The process that dies drops the lock with its connection.
- Two workers never claim the same job. A worker that lost its lease (requeued, or canceled) cannot record an outcome for it.
- A canceled run takes no more events. The worker inside a step finds the run closed at its next append and stops.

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

You need Python 3.12, [uv](https://docs.astral.sh/uv/), Node 22 for `api/` and `viewer/` (only when you build them outside Docker), and Docker (Docker Desktop on macOS and Windows, Docker Engine on Linux). The editor steps are the same on each platform. Open this folder in VS Code, install the recommended extensions when prompted (Python, Ruff, Mypy), and use the interpreter at `.venv/bin/python` after `uv sync` (on Windows, `.venv\Scripts\python.exe`).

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

### 5. Start the API and a worker

```bash
docker compose --profile api up -d --wait
uv run conductor worker --id w1 --concurrency 2
```

The API listens on `127.0.0.1:8787` and has no authentication, so the compose file publishes it on localhost only. The worker runs in the foreground. Ctrl-C finishes the current step, hands the job back, and exits.

### 6. Run a task and read the log

In a second terminal:

```bash
uv run conductor run "Create a file named hello.txt whose contents are exactly: hello from conductor"
uv run conductor show RUN_ID
```

`run` submits the task, waits for a worker to finish it, and prints the log. `RUN_ID` is the `run_id:` line it printed. `show` prints the status, the estimated cost, every event in order, and the job. If a run is still `running` (its job ran out of attempts, or nothing was working the queue), queue it again:

```bash
uv run conductor resume RUN_ID
uv run conductor cancel RUN_ID
```

`cancel` appends `RunFailed` and cancels the job. The workspace for a run is `workspaces/RUN_ID/` under the directory you ran `conductor run` from. Those directories are gitignored.

Without the API, `--direct` drives the run in the CLI process, as before: `uv run conductor run "Create hello.txt" --provider fake --direct`.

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

**Any OpenAI-compatible server.** A local vLLM, an Ollama, or a hosted endpoint. Name it `openai_compat` and give its base URL. A local server is free, so say so with a zero price:

```bash
uv run conductor run "Create hello.txt" --model openai_compat:MODEL_NAME --base-url http://127.0.0.1:8000/v1 --price-in 0 --price-out 0
```

`CONDUCTOR_OPENAI_COMPAT_BASE_URL` and `CONDUCTOR_OPENAI_COMPAT_API_KEY` (optional) set the same thing in `.env`. This is the path a model we train and serve ourselves will take (ADR 0012).

**No key at all.** `CONDUCTOR_PROVIDER=fake` runs a built-in script that writes `hello.txt` and finishes. Tests and CI use this path. It is the right way to confirm Postgres, the event log, and the CLI before a key is involved:

```bash
uv run conductor run "Create hello.txt" --provider fake
```

The worker reads API keys from its own environment. They are not sent to the API and are not stored on the run.

Groq and Ollama are priced at `$0` in `pricing.py`.

## Providers

A model is named `PROVIDER:MODEL`. Keys come only from the environment.

| Provider | Model spec | Key | Price |
| --- | --- | --- | --- |
| Anthropic | `anthropic:MODEL` | `ANTHROPIC_API_KEY` | from the table in `pricing.py` |
| OpenAI | `openai:MODEL` | `OPENAI_API_KEY` | `--price-in` / `--price-out` |
| Gemini | `gemini:MODEL` | `GEMINI_API_KEY` | `--price-in` / `--price-out` |
| Any OpenAI-style server | `openai_compat:MODEL` plus `--base-url` | `CONDUCTOR_OPENAI_COMPAT_API_KEY` (optional) | `--price-in` / `--price-out` |
| Groq, Ollama | `groq:MODEL`, `ollama:MODEL` | `GROQ_API_KEY`, none | free |
| Fake | `fake:fake-model` | none | free |

```bash
uv run conductor run "Create hello.txt" --model anthropic:claude-haiku-5-5
uv run conductor run "Create hello.txt" --model openai:MODEL_NAME --price-in PRICE_IN --price-out PRICE_OUT
uv run conductor run "Create hello.txt" --model gemini:MODEL_NAME --price-in PRICE_IN --price-out PRICE_OUT
```

The price table has rows for Anthropic models only. Nothing else is guessed. A model without a row needs `--price-in` and `--price-out` (USD per million input and output tokens, `CONDUCTOR_PRICE_IN` and `CONDUCTOR_PRICE_OUT` in `.env`), or the run refuses to start. That includes a Gemini free tier: pass 0 and 0.

- **Retries.** 429, 5xx, timeouts, and dropped connections are retried with exponential backoff and full jitter, honoring `Retry-After`. Other 4xx errors fail at once. `--retries N` (default 3) is the number of calls per step. `ModelResponded.attempts` records how many a step took.
- **Structured output.** `--response-schema FILE` makes the final answer match a JSON Schema. Each provider's native mechanism is used where it has one. The answer is validated either way, with one repair call before the step fails.
- **Budgets.** Before each call the loop takes the worst case (request bytes as input tokens, plus `max_output_tokens`, at the priciest model the run may fall back to). It refuses with `BudgetExceeded` instead of making a call that could cross a cap.
- **Fallback.** `--fallback anthropic:MODEL_A,openai:MODEL_B` tries each entry in order. `fallback_from` on `ModelResponded` names the primary.
- **Cache.** The key covers provider, model, request, tools, and, when set, the response schema and the base URL. Two providers or two servers never share an entry.

See [ADR 0012](docs/adr/0012-model-router.md).

## CLI

```text
conductor run TASK [--provider NAME] [--model PROVIDER:MODEL]
                   [--max-steps N] [--max-dollars N]
                   [--max-tokens N] [--max-wall-seconds N]
                   [--base-url URL] [--retries N]
                   [--price-in USD --price-out USD]
                   [--response-schema FILE] [--fallback SPECS]
                   [--wait SECONDS] [--direct]
conductor show RUN_ID [--direct]
conductor resume RUN_ID [--wait SECONDS] [--direct]
conductor cancel RUN_ID
conductor worker --id WORKER_ID [--concurrency N] [--lease-seconds S]
conductor mcp serve
conductor db init
conductor db migrate
```

`run`, `resume`, `show`, and `cancel` call the API at `CONDUCTOR_API_URL` (default `http://127.0.0.1:8787`). `run` and `resume` wait up to `--wait` seconds (default 600; 0 returns right away) and exit 4 if the run is still going. `--direct` skips the API and drives the loop in this process against Postgres; tests, the eval runner, chaos, and the demo use it. `--crash-after` needs `--direct`.

`db init` and `db migrate` both apply pending SQL files. They are safe to run more than once.

```text
conductor eval run [--provider NAME] [--model ID] [--sandbox local|docker]
                   [--tasks IDS] [--k N] [--concurrency N] [--no-cache]
conductor eval report EVAL_JSON
conductor eval compare BASELINE CURRENT
conductor eval baseline EVAL_JSON --output evals/baseline.json
conductor run TASK --crash-after model|model-responded|tool|observation
conductor run TASK --fallback PROVIDER:MODEL,PROVIDER:MODEL --mcp MCP_COMMAND
conductor replay RUN_ID
conductor replay-suite --n N
conductor chaos --n N --seed SEED --cover [--mode process|worker]
```

`eval compare` prints a diff and exits 1 when a previously passing task regresses, the solved count drops, or a recorded cost or token ceiling is exceeded. `--significance` uses a paired bootstrap interval instead of that per-task rule. `--suite tau` and `--suite triage` are extra suites; the default is `core`. `swebench estimate` prints a Haiku dollar ceiling and does not call a model. `retrieval eval` prints recall@k for the local search tool. `run --crash-after` exits 3 at a commit boundary. `replay` re-folds the log and does not call a model or a tool. `replay-suite` records N fake-provider runs and requires the live state, a fresh fold, a left fold, and a fold split at every point to hash the same. `chaos` SIGKILLs fake-provider runs at those boundaries and resumes them. `--mode worker` instead SIGKILLs a worker through the API and checks that a second worker finishes the run after the lease expires. `--fallback` is used only when the primary provider errors. `--mcp` adds tools from one stdio MCP server. `mcp serve` is the other direction: Conductor as an MCP server for Claude Desktop or Cursor ([docs/mcp-server.md](docs/mcp-server.md)). Set `OTEL_EXPORTER_OTLP_ENDPOINT` to enable traces and metrics. See [docs/otel.md](docs/otel.md).

Flags override the environment for that process. They are copied onto `RunStarted`. A later `resume` keeps the provider, model, and caps the run started with, and reads the API key from the current environment.

## Development

```bash
docker compose up -d --wait
uv sync --all-groups
git config core.hooksPath .githooks
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest -m "not live"
```

`-m "not live"` leaves out the tests marked `live`, which make one real call each (a fraction of a cent) when that provider's key is in your shell or `.env`. They skip without a key, and CI never runs them. `uv run pytest -m live` runs only those.

The API:

```bash
cd api
npm ci
npm run typecheck
npm run lint
npm test
npm run build
```

`npm test` needs the same Postgres. Stop any running worker before `uv run pytest`: the queue tests claim jobs and a live worker would take them. `tests/test_api_e2e.py` runs only when an API answers at `CONDUCTOR_API_URL`. `uv run python -m conductor.contracts` and `cd api && npm run schemas` rewrite the generated files in `schemas/`.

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
- Hypothesis on recorded runs: folding any prefix and then the rest equals folding the whole log, and a left fold of any prefix equals the split fold.
- The queue: concurrent claimers never share a job, an expired lease is requeued, `max_attempts` ends in `failed`, and only the lease owner can renew or finish.
- The worker: a dead worker's job is finished by another with one observation per tool call, SIGTERM releases at a step boundary, and a cancel mid-tool leaves the job canceled.
- Contracts: tool schemas, `RunStarted`, the run config, and every API request and response against the files in `schemas/`, from both languages.
- In `api/`: fast-check on the job state machine (only legal edges, terminal states stay terminal, attempts never exceed the max), the routes against Postgres, and the orchestrator's sweep.

## Layout

```text
api/src/
  app.ts            HTTP routes
  machine.ts        Job state machine, no I/O
  orchestrator.ts   Lease sweep
  runs.ts           Runs, events, and jobs in Postgres
  migrate.ts        Applies src/conductor/migrations
schemas/            JSON Schema contracts shared by Python and TypeScript
src/conductor/
  cli.py            Typer commands
  api_client.py     HTTP client for the API
  worker.py         `conductor worker`
  runqueue.py       Claim, heartbeat, finish
  session.py        Drive an existing run (worker and resume --direct)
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

Each tool call gets a fresh container. It has no network, a read-only root, and no capabilities. It runs as you, not root, under process, memory (no swap), CPU, file-size, and time limits, with an environment that is not a copy of yours. The workspace is mounted at `/workspace`.

- `--allow-host HOST` (repeatable) lets the sandbox reach those hostnames through an egress proxy, its only route out. Each decision is recorded on the tool's `Observation`.
- `--sandbox-runtime gvisor` runs the containers under gVisor (Linux).
- A warm pool keeps containers started ahead of time, so a call skips container startup but still gets a fresh container.
- `--browser` adds a Playwright `browser` tool.
- An eval task that declares a fixture server is the exception to the network rule: the fixture is on an internal Docker network at `http://fixture:8080`, and tool containers join only that network.

Measured on an Apple M2 with Docker Desktop, the warm pool takes a no-op tool call from p50 301.4 ms to 229.6 ms (`evals/warm-start.json`). 100 fake runs through the API with 4 workers all completed, with no lost or duplicated steps, at 68.16 runs/s (`evals/load.json`). See [docs/sandbox.md](docs/sandbox.md) and [ADR 0013](docs/adr/0013-sandbox.md).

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

## Observability

![Conductor Grafana dashboard showing fake-provider demo data](docs/img/grafana-dashboard.png)

*Fake-provider demo data.*

~~~zsh
docker compose --profile observe up -d --wait
open http://127.0.0.1:3001/d/conductor/conductor-observability
scripts/grafana-screenshot.sh
~~~

See the [local setup](docs/otel.md) for live runs and trace navigation. Compare
two event logs in the viewer or with `uv run conductor diff RUN_A RUN_B`.

## Benchmarks

One measured Anthropic run is recorded in [BENCHMARKS.md](BENCHMARKS.md). Commit `5561a89`, model `claude-haiku-5-5`, Docker sandbox, k=1, `--no-cache`: **20/20 solved**, mean pass@1 **1.000**, billed **$0.01015880**, **81164** model tokens. k=1 is a single attempt on small deterministic tasks. The score is this harness scoring itself, not an external benchmark. A k=3 run is planned and has no numbers yet.

## Status and roadmap

The API and the run state machine are TypeScript; agent steps run in Python workers. [ADR 0011](docs/adr/0011-typescript-api-python-workers.md) supersedes [ADR 0002](docs/adr/0002-python-first.md).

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
- Optional distributed tracing and metrics with Tempo, Prometheus, and a provisioned Grafana dashboard. Run diffs in the viewer and CLI. See [ADR 0014](docs/adr/0014-observability.md).
- Eval suites beyond the original 20: `tau` (tool tasks checked by JSON database state) and `triage` (label, relevant file, minimal repro). They are not in the default gate. See [ADR 0010](docs/adr/0010-eval-suites-and-jobs.md).
- Local SWE-bench Lite prediction generation on 20 seeded instances and official x86 grading in GitHub Actions. Full-model results are pending. See the [run guide](docs/swebench.md) and [generated benchmark](docs/benchmarks.md).
- A `search` tool: BM25 plus a local hash embedding in pgvector. recall@5 on the labeled set is in [BENCHMARKS.md](BENCHMARKS.md).
- `eval_jobs` rows a Python claim takes with `FOR UPDATE SKIP LOCKED`. Not yet moved onto the run queue (ADR 0011).
- A TypeScript API and orchestrator in `api/`: runs, cancel, resume, and a lease sweep over a `run_jobs` queue in Postgres. `conductor worker` claims jobs with `FOR UPDATE SKIP LOCKED`. The CLI goes through the API; `--direct` keeps the in-process path.
- A replay-determinism suite and a worker-kill chaos mode in CI.
- A model router (ADR 0012): Anthropic, OpenAI, Gemini, and any OpenAI-compatible server; tool calls normalized to `schemas/tools/`; structured output with one repair; retries with full jitter; a worst-case budget check before every call; no guessed prices; a fallback chain across providers.
- `conductor mcp serve`: runs as MCP tools for Claude Desktop or Cursor, through the API.
- Sandbox (ADR 0013): gVisor runtime, limits, an egress allowlist through a proxy, a warm pool, and a Playwright browser tool, with security tests on every runtime and `conductor bench warm-start` / `bench load`.

Next:

- Eval attempts as `kind = 'eval'` jobs on the run queue, replacing `eval_jobs`.
- Authentication on the API before anything is exposed beyond localhost.
- A paid SWE-bench Lite run, only after the estimate is approved. Not measured.

Later:

- A GitHub App.
- A GRPO and LoRA training gym.

k=3 has not been run. Nothing in Next, Later, or the list above is implied by the k=1 Anthropic table.

## License

Apache-2.0. Copyright 2026 Vijay Chamakuri.
