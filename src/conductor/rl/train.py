"""GRPO with a LoRA adapter, on the gym's training split only (ADR 0015).

Every rollout's completion is scored by the verifiable reward in the
sandbox and, when a store is given, recorded as an episode (phase "train",
label "step-N") for `conductor rl export`. The run writes the adapter and a
train-result JSON with measured throughput (steps per minute), which is
what M7b's GPU cost estimate is computed from.
"""

from __future__ import annotations

import json
import time
import tomllib
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from conductor.config import Settings
from conductor.rl.gym import Task, training_tasks
from conductor.rl.policy import detect_device, format_prompt
from conductor.rl.record import Episode, record
from conductor.rl.reward import score
from conductor.store import Store
from conductor.tools.executor import ToolExecutor

SCHEMA = "conductor.rl.train/v1"


@dataclass(frozen=True)
class RLConfig:
    model_id: str
    group_size: int
    prompts_per_step: int
    steps: int
    learning_rate: float
    lora_rank: int
    lora_alpha: int
    lora_dropout: float
    max_new_tokens: int
    temperature: float
    beta: float
    seed: int


def load_config(path: Path, **overrides: Any) -> RLConfig:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    raw.update({key: value for key, value in overrides.items() if value is not None})
    known = {field.name for field in fields(RLConfig)}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"{path}: unknown keys {sorted(unknown)}")
    missing = known - set(raw)
    if missing:
        raise ValueError(f"{path}: missing keys {sorted(missing)}")
    config = RLConfig(**raw)
    if config.group_size < 2:
        raise ValueError("group_size must be >= 2: GRPO compares completions within a group")
    return config


def train(
    config: RLConfig,
    executor: ToolExecutor,
    output_dir: Path,
    *,
    git_sha: str,
    store: Store | None = None,
    settings: Settings | None = None,
    tasks: list[Task] | None = None,
    device: str | None = None,
) -> dict[str, Any]:
    from datasets import Dataset
    from peft import LoraConfig
    from transformers import AutoModelForCausalLM, AutoTokenizer, TrainerCallback
    from trl import GRPOConfig, GRPOTrainer

    device = device or detect_device()
    tasks = training_tasks() if tasks is None else tasks
    if any(task.split != "train" for task in tasks):
        raise ValueError("training takes train-split tasks only")
    by_id = {task.id: task for task in tasks}
    tokenizer = AutoTokenizer.from_pretrained(config.model_id)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token
    model = AutoModelForCausalLM.from_pretrained(config.model_id)
    dataset = Dataset.from_list(
        [{"prompt": format_prompt(tokenizer, task.prompt), "task_id": task.id} for task in tasks]
    )
    step = {"n": 0}
    # Sandbox scoring, timed apart from model work so a pilot can project both.
    scoring = {"seconds": 0.0, "completions": 0}

    def reward_fn(
        prompts: list[str], completions: list[str], task_id: list[str], **_: Any
    ) -> list[float]:
        totals = []
        for completion, ident in zip(completions, task_id, strict=True):
            task = by_id[ident]
            began = time.perf_counter()
            reward = score(task, completion, executor)
            scoring["seconds"] += time.perf_counter() - began
            scoring["completions"] += 1
            totals.append(reward.total)
            if store is not None and settings is not None:
                record(
                    store,
                    settings,
                    Episode(
                        task=task,
                        completion=completion,
                        prompt_tokens=len(
                            tokenizer(format_prompt(tokenizer, task.prompt))["input_ids"]
                        ),
                        completion_tokens=len(tokenizer(completion)["input_ids"]),
                        provider="hf",
                        model=config.model_id,
                        adapter=None,
                        phase="train",
                        label=f"step-{step['n'] + 1}",
                    ),
                    reward,
                    git_sha,
                )
        return totals

    class StepCounter(TrainerCallback):  # type: ignore[misc]
        def on_step_end(self, args: Any, state: Any, control: Any, **kwargs: Any) -> None:
            step["n"] = int(state.global_step)

    adapter_dir = output_dir / "adapter"
    args = GRPOConfig(
        output_dir=str(output_dir / "trainer"),
        per_device_train_batch_size=config.prompts_per_step * config.group_size,
        num_generations=config.group_size,
        max_completion_length=config.max_new_tokens,
        temperature=config.temperature,
        learning_rate=config.learning_rate,
        max_steps=config.steps,
        beta=config.beta,
        seed=config.seed,
        logging_steps=1,
        save_strategy="no",
        report_to="none",
        use_cpu=device == "cpu",
        bf16=device == "cuda",
        dataloader_num_workers=0,
    )
    trainer = GRPOTrainer(
        model=model,
        reward_funcs=reward_fn,
        args=args,
        train_dataset=dataset,
        processing_class=tokenizer,
        peft_config=LoraConfig(
            r=config.lora_rank,
            lora_alpha=config.lora_alpha,
            lora_dropout=config.lora_dropout,
            target_modules="all-linear",
            task_type="CAUSAL_LM",
        ),
        callbacks=[StepCounter()],
    )
    started = time.perf_counter()
    trainer.train()
    seconds = time.perf_counter() - started
    trainer.save_model(str(adapter_dir))
    history = [
        {"step": entry["step"], "reward": entry.get("reward")}
        for entry in trainer.state.log_history
        if "reward" in entry
    ]
    steps_done = int(trainer.state.global_step)
    result = {
        "schema": SCHEMA,
        "created_at": datetime.now(UTC).isoformat(),
        "git_sha": git_sha,
        "device": device,
        "config": asdict(config),
        "train_tasks": len(tasks),
        "steps": steps_done,
        "train_seconds": round(seconds, 3),
        "steps_per_minute": round(steps_done / (seconds / 60), 3) if seconds > 0 else None,
        "completions_per_step": config.prompts_per_step * config.group_size,
        # train_seconds = model_seconds (generation, loss, optimizer) + scoring_seconds.
        "scoring_seconds": round(scoring["seconds"], 3),
        "model_seconds": round(seconds - scoring["seconds"], 3),
        "scored_completions": scoring["completions"],
        "scoring_seconds_per_completion": (
            round(scoring["seconds"] / scoring["completions"], 4)
            if scoring["completions"]
            else None
        ),
        "reward_by_step": history,
        "adapter_dir": str(adapter_dir),
    }
    (output_dir / "train.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result
