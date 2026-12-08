# ADR 0007: Eval methodology

## Status

Accepted. Extended by [ADR 0010](0010-eval-suites-and-jobs.md).

## Context

A pass rate that a model writes about itself is not a measurement. The number we want later is: of these fixed tasks, how many did the agent finish, at what cost, and did a second attempt sometimes succeed when the first failed. That number has to be computed from the workspace and the event log, and a rerun of the same attempt must not spend the API balance again.

Caching every identical request is how Day 1 makes reruns free. If attempt 2 of a task is the same request as attempt 1, the cache returns attempt 1's answer and pass@k counts one sample k times.

## Decision

Tasks are data under `src/conductor/evaldata/tasks/<id>/`. Each directory has `task.json` (id, prompt, checker, fixture list, optional fixture server) and, for the harness test only, `gold.json`. Fixture files are copied into the run workspace. `gold.json` is not.

A task with a fixture server gets a URL written to `fixture_url.txt` before the model runs. On the local executor that URL is `127.0.0.1` on a port the host picked. On the Docker executor the fixture is a container on an internal network and the URL is `http://fixture:8080` (ADR 0006). Tool containers join that network. Tasks without a fixture server stay on `--network none`. The attempt does not start until a peer container has fetched the fixture. If that probe fails, the attempt is failed, the detail is the probe output, and `conductor eval show` prints it with the run id, the checker reason, and each tool observation. A failed checker also appends tool observations that returned errors.

A checker is a small deterministic program: file contents, substrings, or `python -m unittest` on a fixture test. The eval never asks a model whether a task passed.

`pass@k` is the unbiased estimator `1 - comb(n - c, k) / comb(n, k)` with `n` attempts and `c` successes. It is reported only when a task actually recorded at least `k` attempts. pass@1 is that estimator at k=1, which is `c / n`. A task is flaky when `n > 1` and some attempts passed and some failed. Cost per solved task is the model cost divided by the number of tasks with at least one success. If none were solved, that field is null rather than a made-up rate.

Each attempt sets `cache_salt` to `<task id>:<attempt index>` and the salt is part of the response-cache key. The rest of the key is the provider, the model id, the full system prompt, the messages (the task prompt is the first user message), the tool schemas, and the sampling parameters (`temperature`, `max_output_tokens`, `thinking`, `effort`). Changing the task prompt or a tool schema is a different key, so the next call is a cache miss. Attempt 1 does not reuse attempt 0. Running the eval again with the same salts is a cache hit: the model is not called, and the billed tokens and billed dollars for those calls are zero. The cached response still carries the input and output token counts from the call that filled the cache. The report calls that the model cost. It prints billed cost and model cost separately, and it counts how many attempts were entirely cache hits. Cost per solved task uses model cost. Dollars are fixed-point with eight fractional digits, because `str` of a `Decimal` can render a zero quotient as `0E-8`.

`conductor eval run --no-cache` does not read or write the response cache. That is the run to paste into `BENCHMARKS.md`. A rerun without the flag replays the cached samples, which is the right way to redisplay a result without spending the balance, and the wrong way to measure the model again. The eval dollar cap watches billed spend, so a replay does not consume it.

The per-run budget caps still apply. A separate eval cap (`CONDUCTOR_EVAL_MAX_DOLLARS`, default `$2`) is checked before an attempt starts. The default sits under a `$5` balance even if every run also hits its own `$0.05` cap at k=3 (20 × 3 × $0.05 = $3, and the eval cap stops at $2). Concurrency defaults to 1 so the cap is exact. Higher concurrency can finish attempts that were already started.

`conductor eval report` prints a markdown table from a result JSON file. `BENCHMARKS.md` stays empty of scores until someone pastes a table from a run they actually executed.

## Consequences

- CI runs the harness with the fake provider on `write-hello`, and pytest runs every task against its gold script. Neither needs an API key.
- A published score is a file under `results/` plus a human paste into `BENCHMARKS.md`. The repository does not invent a score.
- Gold scripts are a test of the checkers. They are not a baseline model.

## Amendment (2026-12-05)

`BENCHMARKS.md` now records one Anthropic run that was executed on commit `5561a89` (k=1, Docker, `--no-cache`, 20/20). That page is the paste. It is not a promise that the next run will match, and k=3 has not been run.

The fake-provider eval is also a regression gate. `conductor eval run --provider fake` replays `gold.json` per task through the same loop and sandbox a model uses. `evals/baseline.json` stores the per-task successes and a billed-dollar and model-token ceiling from one of those runs. `conductor eval compare` exits non-zero when a previously passing task gets fewer successes, the solved count drops, or a ceiling is exceeded. GitHub Actions runs that on every pull request and every push to `main`. Wall time is not part of the gate.

Gold scripts are still not a model. The gate checks that the oracle still fits through the sandbox. The Anthropic workflow is `workflow_dispatch` only, still capped at `CONDUCTOR_EVAL_MAX_DOLLARS` (default `$2`), and it does not start when the repository secret is missing.
