# ADR 0015: RL gym: generated code-fix tasks, a verifiable reward, GRPO + LoRA

## Status

Accepted. Milestone 7a builds the pipeline and proves it with a tiny model at $0. Milestone 7b is the paid GPU run; it has not happened, so no learning result exists yet.

## Context

The blueprint's last stage is "learn": post-train a small open model on Conductor's own trajectories, measure it on held-out tasks, and serve the checkpoint through the router. Doing that on a rented GPU is only worth paying for once every piece is known to work: tasks, reward, recording, export, training, evaluation, and serving. Each piece must also be testable on a Mac M2 without CUDA, and in CI.

## Decision

**Single-turn episodes now, multi-turn later.** An episode is one prompt (a buggy function and an instruction) and one completion (the fixed function). That matches what GRPO in TRL optimizes directly: a group of completions for the same prompt, ranked by a scalar reward. A multi-turn agent episode (tool calls, observations, then an answer) needs credit assignment across turns, masking of tool output in the loss, and a rollout function that drives Conductor's loop. All of that is worth building only once single-turn training shows the reward is learnable and the pipeline is sound. Episodes are still recorded as ordinary Conductor runs, so the event-log format will not change when episodes grow turns.

**A generated task family.** `conductor.rl.gym` generates small single-file Python functions, each with a documented intent and one planted bug, from twelve families with seeded parameters (names, constants, thresholds).

- **Why generated:** every task's ground truth is computed, not labeled. Generation checks that the reference passes and the bug fails. The supply is unlimited, and nothing depends on a third-party dataset's license or on contamination of a model's pretraining data.
- **The split:** 200 train and 50 held-out, distinct by (family, parameters), from seed 7. It is committed under `evals/rl/` and checked in CI against the seed.
- **Held-out isolation:** held-out tasks reach training through no code path. `training_tasks()` refuses a split that contains one, `train` refuses non-train tasks, `evaluate` refuses non-held-out tasks, and tests enforce all three.
- **The cost:** families with larger parameter spaces (clamp) are over-represented, and the tasks are far easier than real repositories. This is a gym for proving the loop, not a benchmark. SWE-bench Lite (ADR 0010, `docs/benchmarks.md`) stays the quality measure.

**A verifiable reward, enforced on the host.** The reward is correctness plus format:

- correctness is 1.0 if every hidden test passes, else 0.0;
- format is 0.1 if the answer parses and defines the task's function, else 0.0;
- a timeout, a crash, or an unparseable answer scores 0.

The answer runs in the existing sandbox (ADR 0013): Docker by default, no network, the usual limits. Only the call arguments enter the sandbox. The expected values stay on the host and are compared there, so printing a fake pass line or exiting early cannot score. The only way to earn the 1.0 is to return the right values. pass@1 counts correctness only.

**Episodes in the log, rewards beside it.**

- Each rollout (training) and each sample (evaluation) is written as a finished run: RunStarted, ModelRequested, ModelResponded, RunCompleted. It uses provider `hf`, a local transformers model priced at zero, and the viewer, `conductor show`, and `conductor diff` read it like any other run.
- The reward is a verdict computed after the run, so it goes in `rl_rewards` keyed by run id (migration 006). The append-only log and the fold are unchanged. `hf` is in the run contracts but not in the CLI's or the API's provider lists: nothing can submit or resume an `hf` run.
- `conductor rl export` writes a sorted, atomic Parquet snapshot of every episode under `trajectories/` with the schema in `src/conductor/rl/export.py`. Running it twice writes the same rows. S3 is milestone 8.

**GRPO with a LoRA adapter.**

- GRPO needs no value model: the group of completions for a prompt is its own baseline. That halves the memory compared with PPO, and fits a verifiable 0/1 reward.
- LoRA trains a few million parameters instead of the full model. The policy and its optimizer state fit on one consumer GPU, an adapter is megabytes (cheap to store and compare), and vLLM can serve it on top of the unchanged base model (`--enable-lora`). That is how a trained checkpoint reaches the router through `openai_compat` (ADR 0012).
- Configuration lives in TOML under `configs/rl/`. The device is CUDA, then MPS, then CPU.

**Evaluation.**

- `conductor rl eval` samples k completions per held-out task for the base model and for base + adapter.
- A task's pass@1 is the fraction of its samples that pass.
- The comparison is the existing paired bootstrap (`conductor.eval.bootstrap`), resampling tasks with both variants' scores together.
- The same command evaluates a vLLM-served adapter through `openai_compat`.

**Recommended base model for M7b: `Qwen/Qwen2.5-Coder-1.5B-Instruct`.**

- **License:** Apache-2.0 and ungated, checked on the Hugging Face API on 2026-12-06.
- **Fit:** a code-specialized instruct model, which matches the task.
- **Size:** 1.54B parameters, about 3.1 GB of bf16 weights. The policy, LoRA optimizer state, and GRPO generation for a group of 8 fit on one 24 GB GPU.
- **Smaller fallback:** `Qwen/Qwen2.5-Coder-0.5B-Instruct` (Apache-2.0, 0.49B) for a Mac MPS trial.
- **Rejected:** a 3B-or-larger model is not worth the memory until the 1.5B run shows the reward moves.

## Measured in 7a

`evals/rl/smoke-m2.json`, from `conductor rl smoke --sandbox docker` on an Apple M2 (MPS) at commit `f56e725`. A 2-layer random model completed 2 GRPO steps (2 completions each, 24 new tokens) in 1.385 s, which is 86.662 steps/min. It evaluated 5 held-out tasks for base and adapter and exported 24 episodes.

The random model's answers never parse, so no answer reached the sandbox. That number is the pipeline's overhead floor and says nothing about a 1.5B model's speed on a GPU, or about learning. The M7b script measures the real steps/min, and the GPU time follows from it: hours = steps / (steps per minute) / 60.

## Consequences

- RL dependencies (torch, transformers, trl, peft, datasets) live in the optional `rl` extra. The core install is unchanged, and mypy treats them as untyped so it gives the same answer with or without the extra.
- CI's `rl-smoke` job installs the extra with CPU-only torch and runs the tiny-model smoke and the RL tests.
- Sandboxed rewards cost a container start per parseable completion, run one after another. The committed `evals/warm-start.json` puts a cold no-op container at 301.4 ms p50 on the Mac. At 32 completions per step (`configs/rl/m7b.toml`) that could add on the order of 10 s per step once answers parse. Running rewards in parallel is the first optimization to try if M7b shows it dominates.
- Multi-turn episodes, trajectories on S3, and the vLLM-served checkpoint behind the router are the next steps. The serving path is documented in `docs/rl.md` and tested only against a stub server.
