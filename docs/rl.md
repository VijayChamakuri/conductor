# RL gym

Milestone 7a verified the pipeline on a Mac with a tiny random model. Milestone 7b trained a LoRA adapter on a GPU and evaluated it on two held-out sets. [ADR 0015](adr/0015-rl-gym.md) describes the gym and [ADR 0016](adr/0016-m7b-results.md) records the results.

```text
evals/rl/train.jsonl (200)          ──► conductor rl train ──► LoRA adapter ──► vLLM --enable-lora ──► openai_compat
evals/rl/heldout.jsonl (50)         ──► conductor rl eval  (seen families: base vs base + adapter, own bootstrap CI)
evals/rl/heldout_unseen.jsonl (30)  ──► conductor rl eval  (unseen families: base vs base + adapter, own bootstrap CI)
every rollout and sample            ──► runs + rl_rewards in Postgres ──► conductor rl export ──► trajectories/*.parquet
```

## Install

The RL dependencies are an optional extra. The core install never pulls them in.

```zsh
uv sync --all-groups --extra rl
```

## Smoke on a Mac ($0)

A tiny randomly initialized model is built on the fly; nothing is downloaded. It runs 2 GRPO steps, saves an adapter, evaluates base and base + adapter on 5 `heldout` and 5 `heldout_unseen` tasks (each set separately), and exports the episodes. It proves the pipeline runs. A random model shows no learning.

```zsh
docker compose up -d --wait
```

```zsh
docker build -t conductor-sandbox:local docker
```

```zsh
uv run conductor rl smoke --sandbox docker
```

Expected: `smoke: ok`. The outputs are `rl-runs/smoke/smoke.json` (throughput and machine), `rl-runs/smoke/eval.json`, the adapter in `rl-runs/smoke/run/adapter`, and `rl-runs/smoke/episodes.parquet`.

## Tasks

`src/conductor/rl/gym.py` generates single-file Python code-fix tasks from seed 7. Each task has a buggy function with a docstring, a prompt, and hidden tests (call arguments plus expected values). There are 12 families, each with 2-3 bug variants; a task id is `FAMILY-BUG-DIGEST`.

| split | file | tasks | families |
| --- | --- | --- | --- |
| `train` | `evals/rl/train.jsonl` | 200 | 9 seen families |
| `heldout` | `evals/rl/heldout.jsonl` | 50 | the same 9, stratified by family and bug variant |
| `heldout_unseen` | `evals/rl/heldout_unseen.jsonl` | 30 | `palindrome`, `index_of_max`, `long_words` (10 each), never trained on |

No task is in two splits. Training reads only `train.jsonl` and refuses any held-out task or unseen family. ADR 0015 says why these three families are the unseen ones. This fails if any of the three files differs from the seed:

```zsh
uv run conductor rl gym --check
```

## Reward

The reward is correctness + format:

- **correctness:** 1.0 if every hidden test passes, else 0.0;
- **format:** 0.1 if the answer parses and defines the function, else 0.0;
- a timeout or crash scores 0.

The answer runs in the Docker sandbox (`--sandbox docker`, the default; `--sandbox local` is for tests only). Expected values never enter the sandbox. pass@1 counts correctness only.

## Train, evaluate, export

```zsh
uv run conductor rl train --config configs/rl/m7b.toml --output-dir rl-runs/train
```

```zsh
uv run conductor rl eval --model Qwen/Qwen2.5-Coder-1.5B-Instruct --adapter rl-runs/train/adapter --k 4 --split both
```

```zsh
uv run conductor rl export --output trajectories/episodes.parquet
```

- **Config:** `configs/rl/*.toml` sets `model_id`, `group_size`, `prompts_per_step`, `steps`, `learning_rate`, `lora_rank`, `lora_alpha`, `lora_dropout`, `max_new_tokens`, `temperature`, `beta`, and `seed`.
- **Device:** CUDA, then MPS, then CPU (`--device` overrides).
- **Train output:** `train.json` holds the measured `steps_per_minute`, and `model_seconds` and `scoring_seconds` (sandbox reward time) separately.
- **Eval sets:** `--split heldout`, `--split heldout_unseen`, or `--split both` (the default). `--limit N` caps tasks per set.
- **Eval output:** `results/rl-eval-STAMP.json` (schema `conductor.rl.eval/v2`) has one entry per set under `sets`. Each holds pass@1 per variant and, with an adapter, `adapter_minus_base` with its own paired bootstrap 95% CI that resamples tasks (10,000 resamples, seed 1). Sets are never pooled.
- **Recording:** add `--no-record` to train or eval without Postgres.
- **S3:** `--dest s3://BUCKET/PREFIX` uploads the snapshot as `PREFIX/episodes-SHA256.parquet` (needs `--extra deploy` and AWS credentials). The same episodes give the same key, so a rerun uploads nothing ([ADR 0018](adr/0018-single-node-ec2-deploy.md)).

The Parquet columns are:

| column | type | meaning |
| --- | --- | --- |
| run_id | string | the episode's run |
| task_id | string | gym task id |
| split | string | train, heldout, or heldout_unseen |
| phase | string | train or eval |
| label | string | base, adapter, or step-N |
| prompt | string | what the model saw |
| completion | string | what it answered |
| reward | float64 | correctness + format |
| correct | bool | every hidden test passed |
| prompt_tokens | int64 | prompt tokens |
| completion_tokens | int64 | completion tokens |
| model | string | base model id |
| adapter | string | adapter path, or null |
| git_sha | string | commit that produced it |
| created_at | timestamp | when the reward was recorded |

## Serve the adapter through the router

On the GPU box, install vLLM in its own virtual environment, not the conductor venv. Serve the base model with the adapter loaded under a name of its own:

```zsh
vllm serve Qwen/Qwen2.5-Coder-1.5B-Instruct --enable-lora --lora-modules conductor-rl=ADAPTER_DIR --max-lora-rank 16 --max-model-len 4096 --enable-auto-tool-choice --tool-call-parser hermes --port 8000
```

`--max-lora-rank` must cover the adapter's LoRA rank, and `--enable-auto-tool-choice` with `--tool-call-parser hermes` are needed for structured tool calls.

Evaluate both variants through `openai_compat` (ADR 0012), with no transformers on the client:

```zsh
uv run conductor rl eval --provider openai_compat --base-url http://127.0.0.1:8000/v1 --model Qwen/Qwen2.5-Coder-1.5B-Instruct --adapter conductor-rl --k 4 --split both
```

An ordinary run can use the served adapter too:

```zsh
uv run conductor run "Create hello.txt" --model openai_compat:conductor-rl --base-url http://127.0.0.1:8000/v1 --price-in 0 --price-out 0 --direct
```

CI tests this routing against a stub OpenAI-compatible server (`tests/test_rl_pipeline.py`). On a GPU, serving and routing are verified: the M7b adapter loaded in vLLM 0.34.0 and its held-out results through `openai_compat` agree with the HF run within sampling noise. Agentic tool use with this adapter is not verified: in the one agent run it wrote its tool call as JSON text, not a structured tool call. See [the vLLM serving check](../evals/rl/m7b/README.md#vllm-serving-check) and [ADR 0017](adr/0017-vllm-serving-check.md).

## The M7b GPU run

### Results

| Held-out set | Per model | Base pass@1 | Adapter pass@1 | Gain, points (95% CI) |
| --- | --- | --- | --- | --- |
| Seen families (`heldout`) | 50 tasks × 4 samples | 67.5% | 93.0% | +25.5 [15.5, 36.5] |
| Unseen families (`heldout_unseen`) | 30 tasks × 4 samples | 70.8% | 68.3% | -2.5 [-12.5, 6.7] |

Each task's pass@1 is the fraction of its samples that pass.
Gains are absolute differences in percentage points.
Each set has its own paired bootstrap interval (10,000 resamples, seed 1, unit task).
Pass@1 improved on new tasks from training families. The unseen-family interval
spans zero, so the run found no measurable transfer to `palindrome`,
`index_of_max`, and `long_words`. These families share bug kinds with training.

The run started on 2026-12-06 (UTC) at commit `0764309` on Lambda Cloud 1x NVIDIA RTX A6000 48 GB.
It used [`configs/rl/m7b.toml`](../configs/rl/m7b.toml), `Qwen/Qwen2.5-Coder-1.5B-Instruct`,
and `k=4` per task per model. Scoring ran sequentially in Docker.
The on-demand rate was $1.09/hour.

The pilot projected **2.89 hours** for training and evaluation.
The full script measured **10,227 seconds** (2.84 hours)
from training through Parquet export, equivalent to $3.10 at that rate.
The actual bill also includes setup and the pilot. Sequential Docker scoring
accounted for 78.6% of training time.
[Summary](../evals/rl/m7b/summary.json) · [Per-task scores](../evals/rl/m7b/eval.json) ·
[Run facts](../evals/rl/m7b/run.json) · [Pilot projection](../evals/rl/m7b/pilot-projection.json) ·
[Training record](../evals/rl/m7b/train.json)

### Reproduce

Use a fresh database if you need an export containing only the reproduction's
episodes. Check out the run commit in a dedicated checkout before starting:

```zsh
git checkout --detach 0764309
```

On a fresh Linux box with an NVIDIA GPU, Docker, git, and uv, first the pilot (the default). It trains 10 steps with `configs/rl/m7b.toml`, times model work and sandbox scoring separately, prints steps per minute, scoring seconds per completion, and the projected wall hours for the full config's steps plus both held-out eval sets, writes `rl-runs/m7b-STAMP/pilot/projection.json`, and stops:

```zsh
scripts/rl-gpu-run.sh
```

A longer pilot:

```zsh
RL_PILOT_STEPS=PILOT_STEPS scripts/rl-gpu-run.sh
```

Multiply the projected hours by the GPU's hourly price for the cost estimate, and check it before starting the full run. The full run trains with the config's steps, runs one `rl eval --adapter --split both` (base and base + adapter, each held-out set separately), and exports the episodes:

```zsh
RL_PILOT_STEPS=0 scripts/rl-gpu-run.sh
```

It writes everything under `rl-runs/m7b-STAMP/`, including `summary.json` with per-set results. The recommended base model is `Qwen/Qwen2.5-Coder-1.5B-Instruct`: Apache-2.0, 1.54B parameters, and it fits one 24 GB GPU (ADR 0015).
