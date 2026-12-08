# Contributing

Conductor runs LLM agents like production jobs: every step is an event in Postgres, a crashed run resumes from the last committed step, tools run in sandboxed containers, runs are scored on benchmarks, and the same runs feed RL post-training. The [README](README.md) has results and the architecture; the [docs](docs/usage.md) cover usage.

## Layout

| Path | What |
| --- | --- |
| `src/conductor/` | Python package: loop, store, router (`models/`), sandbox, eval, retrieval, RL, worker, CLI |
| `src/conductor/migrations/` | SQL migrations, applied by both Python and the API |
| `api/` | TypeScript API and orchestrator (Fastify, pg, zod) |
| `viewer/` | Next.js trace viewer and playground |
| `schemas/` | Contracts shared by Python and TypeScript |
| `docker/` | Sandbox and browser images |
| `infra/terraform/`, `ops/deploy/` | Single-node AWS deploy |
| `evals/` | Committed result JSON behind every published number |
| `docs/`, `docs/adr/` | Docs site sources and architecture decision records |

## Build, test, lint

```zsh
docker compose up -d --wait
uv sync --all-groups
docker build -t conductor-sandbox:local docker
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest -m "not live"
uv run --only-group docs mkdocs build --strict
```

```zsh
cd api
npm ci
npm run typecheck
npm run lint
npm test
```

The CI eval gate, run locally (`EVAL_JSON` is the path the first command prints):

```zsh
uv run conductor eval run --provider fake --model fake-model --sandbox docker --k 1 --concurrency 1 --results-dir results
uv run conductor eval compare evals/baseline.json EVAL_JSON
```

On macOS, `tests/test_docker.py::test_disk_fill_is_contained` skips; it needs Linux. gVisor tests run only in CI.

## Conventions

- **Code style:** small diffs, no comments that restate code, no one-off helpers, no defensive checks for impossible cases. Ruff, mypy strict, and the TypeScript lint must pass.
- **ADRs:** a design decision gets an ADR in `docs/adr/` with a `## Status` section; update `docs/adr/README.md`. When a later ADR extends or replaces one, link both ways.
- **Numbers:** every number in the README or docs comes from a committed JSON under `evals/`, cited by path. `results/` is gitignored; copy a result into `evals/` to publish it. Unmeasured values say "not measured".
- **Pull requests:** the body lists the exact commands to verify the change on a Mac. Use ALL_CAPS placeholders (`RUN_ID`), one command per line.
- **Cost:** use `--provider fake` by default. CI makes no paid model, GPU, or cloud calls; `pytest -m live` and `eval-anthropic.yml` are manual. A paid run starts only after checking its estimate (`conductor swebench estimate`, `scripts/deploy_cost.py`).
- **Secrets:** read from environment variables only; never in the repository, logs, prompts, or traces. `.env` is gitignored; `.env.example` is the template.
- **Workflows:** pin every third-party action to a full commit SHA (resolved with `git ls-remote`) with the version in a trailing comment, and declare least-privilege `permissions`.
- **Commits:** no AI author and no `Co-authored-by` trailers.
