# Eval regression gate

CI runs all 20 tasks with `--provider fake` in the Docker sandbox and compares the result to `baseline.json`. The fake provider replays each task's `gold.json` through the real loop and the real sandbox. That is free and deterministic. It is a check that a known-good solution still passes the checker. It is not a model score. The Anthropic numbers live in [BENCHMARKS.md](../BENCHMARKS.md).

The job fails when any of these is true:

- A task that had successes in the baseline has fewer now, or is missing.
- The solved count drops.
- Billed USD or model tokens go above the ceilings in the baseline.

A task that newly passes does not fail the job. Wall time is not compared.

`conductor eval compare --significance` is a different check for a suite that has variance. It fails when a paired bootstrap 95% interval shows a lower pass rate or a higher per-task model cost. CI does not pass that flag. The core baseline stays the strict check above. `eval run --suite` defaults to `core`, so `tau` and `triage` are not in this job.

## Update the baseline on purpose

Do this when you mean to keep a new pass/fail result or a higher ceiling. A drive-by edit of `baseline.json` hides a regression.

```zsh
docker build -t conductor-sandbox:local docker
uv run conductor eval run --provider fake --model fake-model --sandbox docker --k 1 --concurrency 1 --results-dir results
uv run conductor eval baseline EVAL_JSON --output evals/baseline.json
uv run conductor eval compare evals/baseline.json EVAL_JSON
```

`EVAL_JSON` is the `json:` path the run prints. The compare command prints a table and exits 0 when the new file meets the baseline you just wrote. Read the git diff. Commit it in the same change as the checker, script, or sandbox edit that caused it, and say why in the commit message.

Lower token counts do not fail the gate. Regenerate the baseline anyway when a script gets shorter, so the ceiling stays tight.

## Paid run

`.github/workflows/eval-anthropic.yml` starts only from the Actions tab (`workflow_dispatch`). It exits before any model call when the `ANTHROPIC_API_KEY` repository secret is unset. The cap is `--max-eval-dollars 2`, the same default as `CONDUCTOR_EVAL_MAX_DOLLARS`. It does not update this baseline.
