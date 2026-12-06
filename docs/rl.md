# RL gym

Milestone 7a: the pipeline from tasks to a trained LoRA adapter, proven at $0 on a Mac with a tiny random model. The paid GPU run is milestone 7b and has not happened, so there are no learning results yet. The design is in [ADR 0015](adr/0015-rl-gym.md).

```text
evals/rl/train.jsonl (200)  ──► conductor rl train ──► LoRA adapter ──► vLLM --enable-lora ──► openai_compat
evals/rl/heldout.jsonl (50) ──► conductor rl eval  (base vs base + adapter, paired bootstrap)
every rollout and sample   ──► runs + rl_rewards in Postgres ──► conductor rl export ──► trajectories/*.parquet
```

## Install

The RL dependencies are an optional extra. The core install never pulls them in.

```zsh
uv sync --all-groups --extra rl
```

## Smoke on a Mac ($0)

A tiny randomly initialized model is built on the fly; nothing is downloaded. It runs 2 GRPO steps, saves an adapter, evaluates base and base + adapter on 5 held-out tasks, and exports the episodes. It proves the pipeline runs. A random model shows no learning.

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

`src/conductor/rl/gym.py` generates single-file Python code-fix tasks from seed 7. Each task has a buggy function with a docstring, a prompt, and hidden tests (call arguments plus expected values). `uv run conductor rl gym --check` fails if `evals/rl/*.jsonl` differ from the seed. Training reads only `train.jsonl`, and evaluation reads only `heldout.jsonl`.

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
uv run conductor rl eval --model Qwen/Qwen2.5-Coder-1.5B-Instruct --adapter rl-runs/train/adapter --k 4
```

```zsh
uv run conductor rl export --output trajectories/episodes.parquet
```

- **Config:** `configs/rl/*.toml` sets `model_id`, `group_size`, `prompts_per_step`, `steps`, `learning_rate`, `lora_rank`, `lora_alpha`, `lora_dropout`, `max_new_tokens`, `temperature`, `beta`, and `seed`.
- **Device:** CUDA, then MPS, then CPU (`--device` overrides).
- **Train output:** `train.json` holds the measured `steps_per_minute`.
- **Eval output:** `results/rl-eval-STAMP.json` holds pass@1 per variant and, with an adapter, `adapter_minus_base` with a paired bootstrap 95% CI that resamples tasks.
- **Recording:** add `--no-record` to train or eval without Postgres.

The Parquet columns are:

| column | type | meaning |
| --- | --- | --- |
| run_id | string | the episode's run |
| task_id | string | gym task id |
| split | string | train or heldout |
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

On the GPU box, serve the base model with the adapter loaded under a name of its own:

```zsh
vllm serve Qwen/Qwen2.5-Coder-1.5B-Instruct --enable-lora --lora-modules conductor-rl=ADAPTER_DIR --port 8000
```

Evaluate both variants through `openai_compat` (ADR 0012), with no transformers on the client:

```zsh
uv run conductor rl eval --provider openai_compat --base-url http://127.0.0.1:8000/v1 --model Qwen/Qwen2.5-Coder-1.5B-Instruct --adapter conductor-rl --k 4
```

An ordinary run can use the served adapter too:

```zsh
uv run conductor run "Create hello.txt" --model openai_compat:conductor-rl --base-url http://127.0.0.1:8000/v1 --price-in 0 --price-out 0 --direct
```

CI tests this routing against a stub OpenAI-compatible server (`tests/test_rl_pipeline.py`), not against vLLM.

## The M7b GPU run (not run yet)

On a fresh Linux box with an NVIDIA GPU, Docker, git, and uv:

```zsh
scripts/rl-gpu-run.sh
```

It runs `uv sync --extra rl`, the baseline eval, training with `configs/rl/m7b.toml`, the post-train eval, and the export. It writes everything under `rl-runs/m7b-STAMP/` and prints the measured steps per minute. The GPU hours for a run of `steps` steps are `steps / steps_per_minute / 60`. The recommended base model is `Qwen/Qwen2.5-Coder-1.5B-Instruct`: Apache-2.0, 1.54B parameters, and it fits one 24 GB GPU (ADR 0015).
