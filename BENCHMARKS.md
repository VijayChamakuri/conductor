# Benchmarks

No published results yet.

A published table comes from a fresh run. `--no-cache` calls the model even when this request was cached before, and the report's model-cost column is the cost of those calls:

```bash
uv run conductor eval run --provider anthropic --model claude-haiku-5-5 --sandbox docker --no-cache --k 1 --concurrency 1
uv run conductor eval report RESULTS_JSON
```

`RESULTS_JSON` is the `json:` path that command prints. A rerun without `--no-cache` replays cached responses, bills `$0` for those calls, and still prints the original model cost next to the billed cost. Paste the table from a `--no-cache` run. Do not add estimated, borrowed, or illustrative scores. `results/` is gitignored on purpose; the JSON you generated is the source, and this file is the place a chosen result is recorded.
