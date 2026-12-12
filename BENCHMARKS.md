# Benchmarks

Every number below is copied directly from a committed result file under `evals/`. For full SWE-bench per-model breakdowns and end reasons, see [docs/benchmarks.md](docs/benchmarks.md).

## SWE-bench Lite

- **Source:** [`evals/swebench-lite-20.json`](evals/swebench-lite-20.json), [`evals/swebench/haiku/campaign.json`](evals/swebench/haiku/campaign.json)
- **Baseline:** single-model evaluation on the pinned subset (no external baseline beaten). Both committed campaigns (`claude-haiku-5-5` and `gemini-3.1-flash-lite`) are in [`evals/swebench-lite-20.json`](evals/swebench-lite-20.json) and [docs/benchmarks.md](docs/benchmarks.md).
- **Conditions:** `princeton-nlp/SWE-bench_Lite` (`test` split, revision `6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2`), 20 pinned instances (`sampling_seed: 1`) × 3 seeds (`n = 60` attempts); sequential patch generation in a Docker sandbox without repository test dependencies; per-attempt limits `max_steps: 20`, `max_tokens: 150000`, `max_output_tokens: 4096`, `max_wall_seconds: 120`; graded by the official SWE-bench harness on GitHub Actions x86; 10,000 instance-level bootstrap resamples (`seed: 1`).

| Model | Per-seed pass@1 | Mean pass@1 (95% CI) | Solved | Total cost | Cost / solved | Mean / p95 calls | Elapsed campaign time |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `claude-haiku-5-5` | seed 1: 55.0% (11/20), seed 2: 50.0% (10/20), seed 3: 55.0% (11/20) | 53.3% [33.3%, 71.7%] | 32/60 | $0.30956090 | $0.009673778125 | 8.25 / 14 | 2007.590204 s |

Reproduction steps are in [docs/swebench.md](docs/swebench.md).

## RL post-training (GRPO + LoRA)

- **Source:** [`evals/rl/m7b/summary.json`](evals/rl/m7b/summary.json), [`evals/rl/m7b/eval.json`](evals/rl/m7b/eval.json), [`evals/rl/m7b/run.json`](evals/rl/m7b/run.json)
- **Baseline:** unadapted `Qwen/Qwen2.5-Coder-1.5B-Instruct` evaluated on the same tasks and seed.
- **Conditions:** `Lambda Cloud 1x NVIDIA RTX A6000 48 GB`, 200 training steps (`train_seconds: 9056.022`, `total_wall_seconds: 10227`, `compute_usd_script_wall: 3.1`), `sequential in Docker` scoring (`scoring_seconds_per_completion: 1.1117`), `k = 4` samples per task (`seed: 1`), paired task bootstrap (`10000` resamples, `seed: 1`). Seen and unseen held-out splits are reported separately and never pooled.

| Held-out split | Sample size | Base pass@1 | Adapter pass@1 | Gain, points (95% CI) |
| --- | --- | --- | --- | --- |
| Seen families (`heldout`) | 50 tasks × 4 samples (200 per model) | 67.5% (135/200) | 93.0% (186/200) | +25.5 [15.5, 36.5] |
| Unseen families (`heldout_unseen`) | 30 tasks × 4 samples (120 per model) | 70.8% (85/120) | 68.3% (82/120) | -2.5 [-12.5, 6.7] |

The seen-family gain does not transfer to unseen families: the unseen-family 95% CI spans zero, so the adapter does not beat the base model on unseen families.

## Load tests (fake provider)

- **Sources:** [`evals/deploy/m8b-load.json`](evals/deploy/m8b-load.json), [`evals/load.json`](evals/load.json)
- **Baseline:** single-node throughput and latency measurements (no external baseline).
- **Conditions:** `conductor bench load --runs 100 --workers 4`, `fake` provider, `local` sandbox, 4 workers × 1 worker concurrency, `n = 100` runs; latency measured from `runs.created_at` to `RunCompleted` on the database clock.

| Hardware | Completed | Failed | Lost / duplicated steps | Wall time | Throughput | p50 latency | p95 latency | Source |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Linux x86_64 (`Intel(R) Xeon(R) Platinum 8259CL CPU @ 2.50GHz`, 2 cores, 8195866624 B RAM) | 100/100 | 0 | 0 / 0 | 7.483 s | 13.36 runs/s | 5006.6 ms | 6180.9 ms | [`evals/deploy/m8b-load.json`](evals/deploy/m8b-load.json) |
| macOS arm64 (`Apple M2`, 8 cores, 8589934592 B RAM) | 100/100 | 0 | 0 / 0 | 1.467 s | 68.16 runs/s | 616.7 ms | 972.1 ms | [`evals/load.json`](evals/load.json) |

## Sandbox warm start

- **Source:** [`evals/warm-start.json`](evals/warm-start.json)
- **Baseline:** cold Docker container start (`n = 50`, p50 `301.4 ms`, p95 `315.6 ms`, min `285.7 ms`, max `329.2 ms`).
- **Conditions:** `conductor bench warm-start --n 50 --runtime docker`, `macOS-27.3-arm64-arm-64bit` (`Apple M2`, 8 cores, Docker `29.10.1 linux/arm64`), `conductor-sandbox:local`, sequential round trip of a no-op shell command, `n = 50` cold vs `n = 50` warm (`served_from_pool: 50`).

| Mode | n | p50 | p95 | min | max | p50 speedup |
| --- | --- | --- | --- | --- | --- | --- |
| Cold | 50 | 301.4 ms | 315.6 ms | 285.7 ms | 329.2 ms | baseline |
| Warm pool | 50 | 229.6 ms | 242.3 ms | 221.1 ms | 269.9 ms | 1.31× |

## Durable recovery and replay determinism

- **Sources:** [`evals/chaos-worker.json`](evals/chaos-worker.json), [`evals/replay-determinism.json`](evals/replay-determinism.json)
- **Baseline:** exact-once, zero-loss recovery invariant (no external baseline).
- **Conditions:** scripted fake provider; worker-kill chaos runs `n = 20` runs (`seed: 1`, `lease_seconds: 2.0`, 2 workers through the API, killing a worker mid-run across `model`, `model-responded`, `tool`, and `observation` points); replay determinism folds `n = 20` recorded runs.

| Check | Sample size | Result | Source |
| --- | --- | --- | --- |
| Worker-kill chaos | 20 runs (`seed: 1`, `lease_seconds: 2.0`) | 20/20 resumed (`attempts: 2` each), 0 lost steps, 0 duplicated steps | [`evals/chaos-worker.json`](evals/chaos-worker.json) |
| Replay determinism | 20 recorded runs | 20/20 fold to identical state hash (0 split mismatches, 0 problems) | [`evals/replay-determinism.json`](evals/replay-determinism.json) |
