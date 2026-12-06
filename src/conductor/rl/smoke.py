"""The $0 smoke: the whole RL loop with a tiny randomly initialized model.

`build_tiny_model` writes a 2-layer Llama with random weights and a
byte-level BPE tokenizer trained on the gym's own text, so nothing is
downloaded. `run_smoke` then trains with GRPO + LoRA for `configs/rl/smoke.toml`
steps, saves the adapter, evaluates base and base + adapter on 5 tasks
from each held-out set (seen and unseen families), and exports the recorded episodes to Parquet.

A random model's answers are noise. This proves the pipeline runs end to
end; it says nothing about learning.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from conductor.config import Settings
from conductor.rl import export as export_mod
from conductor.rl.evaluate import evaluate_splits
from conductor.rl.evaluate import write as write_eval
from conductor.rl.gym import HELDOUT_SPLITS, load_split, training_tasks
from conductor.rl.policy import HFPolicy
from conductor.rl.train import load_config, train
from conductor.store import Store
from conductor.tools.executor import ToolExecutor

SMOKE_CONFIG = Path(__file__).resolve().parents[3] / "configs" / "rl" / "smoke.toml"
SMOKE_HELDOUT = 5


def build_tiny_model(directory: Path, seed: int = 0) -> Path:
    import torch
    from tokenizers import ByteLevelBPETokenizer
    from transformers import LlamaConfig, LlamaForCausalLM, PreTrainedTokenizerFast

    torch.manual_seed(seed)
    directory.mkdir(parents=True, exist_ok=True)
    corpus = [task.prompt + task.reference_source for task in training_tasks()]
    bpe = ByteLevelBPETokenizer()
    bpe.train_from_iterator(corpus, vocab_size=512, special_tokens=["<pad>", "<s>", "</s>"])
    tokenizer = PreTrainedTokenizerFast(
        tokenizer_object=bpe, bos_token="<s>", eos_token="</s>", pad_token="<pad>"
    )
    config = LlamaConfig(
        vocab_size=len(tokenizer),
        hidden_size=64,
        intermediate_size=128,
        num_hidden_layers=2,
        num_attention_heads=4,
        num_key_value_heads=4,
        max_position_embeddings=1024,
        bos_token_id=tokenizer.bos_token_id,
        eos_token_id=tokenizer.eos_token_id,
        pad_token_id=tokenizer.pad_token_id,
    )
    LlamaForCausalLM(config).save_pretrained(directory)
    tokenizer.save_pretrained(directory)
    return directory


def run_smoke(
    workdir: Path,
    executor: ToolExecutor,
    *,
    git_sha: str,
    store: Store | None,
    settings: Settings | None,
    device: str | None = None,
    say: Any = None,
) -> dict[str, Any]:
    model_dir = build_tiny_model(workdir / "tiny-model")
    config = replace(load_config(SMOKE_CONFIG), model_id=str(model_dir))
    trained = train(
        config,
        executor,
        workdir / "run",
        git_sha=git_sha,
        store=store,
        settings=settings,
        device=device,
    )
    if say:
        say(
            f"trained {trained['steps']} steps on {trained['device']} in "
            f"{trained['train_seconds']} s ({trained['steps_per_minute']} steps/min)"
        )
    sets = {split: load_split(split)[:SMOKE_HELDOUT] for split in HELDOUT_SPLITS}
    variants = {
        "base": HFPolicy(str(model_dir), device=device, max_new_tokens=config.max_new_tokens),
        "adapter": HFPolicy(
            str(model_dir),
            adapter=trained["adapter_dir"],
            device=device,
            max_new_tokens=config.max_new_tokens,
        ),
    }
    evaluated = evaluate_splits(
        sets,
        variants,  # type: ignore[arg-type]
        executor,
        k=2,
        seed=config.seed,
        git_sha=git_sha,
        store=store,
        settings=settings,
    )
    eval_path = write_eval(evaluated, workdir / "eval.json")
    exported: tuple[Path, int] | None = None
    if store is not None:
        exported = export_mod.export(store, workdir / "episodes.parquet")
    summary = {
        "schema": "conductor.rl.smoke/v1",
        "note": "Tiny random model: proves the pipeline runs; shows no learning.",
        "train": trained,
        "eval_json": str(eval_path),
        "heldout_tasks": {split: len(tasks) for split, tasks in sets.items()},
        "parquet": str(exported[0]) if exported else None,
        "episodes_exported": exported[1] if exported else 0,
    }
    (workdir / "smoke.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary
