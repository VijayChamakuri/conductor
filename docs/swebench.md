# SWE-bench Lite

The [pinned sample](../src/conductor/swebench/pinned.json) comes from the
`test` split of `princeton-nlp/SWE-bench_Lite` at the recorded revision.
The selection uses Python's `random.Random(1).sample(sorted(ids), 20)`.
The original ten instances are its prefix. The [generated table](benchmarks.md)
updates when all attempts are final and the grading reports for submitted
predictions are present.

## Plan without model calls

~~~zsh
uv sync --all-groups --extra swebench
uv run --extra swebench python -m conductor.swebench.subset
uv run conductor swebench estimate --provider gemini --model gemini-3.1-flash-lite
uv run conductor swebench estimate --provider anthropic --model claude-haiku-5-5 --eval-max-dollars 3.00
~~~

The benchmark uses 20 model steps, 150,000 tokens, a 4,096-token output cap
per call, and a 20-minute active-time budget for both models. The budget
excludes quota waits and retry backoff. The campaign's elapsed time in the results
still includes them. Gemini's request projection includes every allowed retry. Start with a
free-tier project and put its key in the gitignored `.env`. Generation reads
its provider keys from `.env`. Google applies quotas at the project level.
The local buckets are keyed by provider and model. The defaults are 15 RPM,
250,000 TPM, and 500 RPD. Configure them with `--rpm`, `--tpm`, and `--rpd`.
[Gemini rate limits](https://ai.google.dev/gemini-api/docs/rate-limits)

The Haiku ceiling is the per-attempt cap times the number of attempts.
Conductor reserves the maximum possible cost before each dispatch and retains
that reservation for requests whose usage is unknown. The full Haiku run
requires approval for the **$3.00** ceiling. The global eval default is unchanged.

## Generate on the Mac

Run these after review and the required spend approval. Use the same Postgres
database, workspace root, and generation options to resume a campaign.
Use a new output directory when switching the model or campaign limits.

~~~zsh
docker compose up -d --wait
docker build -t conductor-sandbox:local docker
uv run --extra swebench conductor swebench generate --provider gemini --model gemini-3.1-flash-lite --instances 20 --seeds 3 --eval-max-dollars 0 --wait --output-dir evals/swebench/gemini-3.1-flash-lite
uv run --extra swebench conductor swebench generate --provider anthropic --model claude-haiku-5-5 --instances 20 --seeds 3 --eval-max-dollars 3.00 --wait --output-dir evals/swebench/haiku
~~~

The results script reads exactly two campaign folders, `evals/swebench/gemini-3.1-flash-lite` and
`evals/swebench/haiku` (`CAMPAIGN_DIRS` in `src/conductor/swebench/estimate.py`). `generate` warns
when a full campaign under `evals/swebench` uses any other name.

Workspace preparation checks out each exact base commit. Tools run in a Docker
sandbox without network access. Each seed shuffles the same instances and
starts an independent attempt and cache namespace. Gemini also receives the
seed in its generation config. Haiku's adapter uses the seed for trial ordering
and isolation. API results can vary between repetitions.

Each seed writes a `generation.json` summary and `predictions.meta.json`
sidecar with the end reason and patch size per attempt. The official
predictions JSONL includes finished and budget-limited attempts, including
their empty patches. Provider failures and quota pauses appear in the
summary and sidecar. The grader receives only eligible predictions.
`token_budget` also covers the priced-token cap, with `max_dollars`
recorded in the reason detail.

Calls that fail before reaching the API are excluded from model-call counts. A crash during
dispatch leaves a conservative reservation and a request with unknown usage.
Gemini costs use the free tier and a separate standard paid-tier equivalent
from [Google's pricing table](https://ai.google.dev/gemini-api/docs/pricing).
The quota limiter uses the UTF-8 request size as a conservative input-token
bound. When the daily quota is exhausted, the job stays queued until the next
Pacific midnight. With `--wait` the live command resumes automatically.
Without it, the command exits with status 4 and can be rerun with the same
arguments after reset.

## Grade on x86

After the workflow is on the default branch, commit and push the generated
campaign files to the ref you will grade. Dispatch once for each seed and
model. The workflow receives only the predictions path and uses GitHub's x86
runner with the pinned official harness. Each upload includes the raw reports
and the hash of the predictions it graded.

~~~zsh
gh workflow run swebench-grade.yml --ref BRANCH_NAME -f predictions=evals/swebench/gemini-3.1-flash-lite/seed-1/predictions.jsonl
scripts/swebench-download.sh RUN_ID gemini-3.1-flash-lite/seed-1
uv run python scripts/swebench-results.py
~~~

Repeat the dispatch and download for seeds 2 and 3 and for `haiku`. Commit
the predictions, generation files, downloaded reports, and generated results.
The reporting script checks the dataset revision, predictions hash, and
instance IDs for every seed before producing a score. It bootstraps instances
together with all of their seed results. An unresolved or empty patch and an
unsubmitted provider failure count as unsolved. A paused campaign stays
pending. A harness infrastructure error needs a fresh grading report.

## Wiring smoke

The original Gemini 3.5 single-request smoke produced a patch and was graded by the official
harness. It is recorded separately from the full results. [Predictions](../evals/swebench/smoke/seed-1/predictions.jsonl) · [GitHub Actions run](https://github.com/VijayChamakuri/conductor/actions/runs/47512401820)
