"""RL episodes in the event log, Parquet export, held-out eval, and serving through the router.

Nothing here needs torch: completions come from scripted policies or a stub
OpenAI-compatible server standing in for vLLM.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from dataclasses import replace
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from conductor import contracts
from conductor.config import Settings
from conductor.events import EventType
from conductor.fold import fold
from conductor.rl.evaluate import evaluate
from conductor.rl.gym import load_split
from conductor.rl.policy import Completion, RouterPolicy
from conductor.rl.record import Episode, record
from conductor.rl.reward import score
from conductor.rl.train import load_config
from conductor.store import Store
from conductor.tools.executor import LocalExecutor

HELDOUT = load_split("heldout")[:4]
UNSEEN = load_split("heldout_unseen")[:3]
LOCAL = LocalExecutor()


def fenced(code: str) -> str:
    return f"```python\n{code}```\n"


class Scripted:
    provider = "hf"

    def __init__(self, model: str, answer: str, adapter: str | None = None) -> None:
        self.model = model
        self.adapter = adapter
        self.answer = answer

    def generate(self, prompt: str, samples: int, seed: int) -> list[Completion]:
        task = next(t for t in HELDOUT + UNSEEN if t.prompt == prompt)
        code = task.reference_source if self.answer == "fix" else task.buggy_source
        return [Completion(fenced(code), 40, 20) for _ in range(samples)]


def test_episodes_are_runs_and_export_is_an_idempotent_snapshot(
    store: Store, settings: Settings, tmp_path: Path
) -> None:
    pa = pytest.importorskip("pyarrow.parquet")
    from conductor.rl.export import COLUMNS, export

    task = HELDOUT[0]
    run_ids = []
    for label, code in (("base", task.buggy_source), ("adapter", task.reference_source)):
        reward = score(task, fenced(code), LOCAL)
        episode = Episode(task, fenced(code), 40, 20, "hf", "tiny", None, "eval", label)
        run_ids.append(record(store, settings, episode, reward, "abc123"))
    events = store.load_events(run_ids[1])
    assert [event.type for event in events] == [
        EventType.RUN_STARTED,
        EventType.MODEL_REQUESTED,
        EventType.MODEL_RESPONDED,
        EventType.RUN_COMPLETED,
    ]
    assert fold(events).status == "completed"
    jsonschema.validate(events[0].payload, contracts.load("run_started.json"))
    jsonschema.validate(events[2].payload, contracts.load("events/model_responded.json"))

    first = export(store, tmp_path / "a.parquet")
    second = export(store, tmp_path / "b.parquet")
    again = export(store, tmp_path / "a.parquet")
    assert first[1] == second[1] == again[1] == 2
    table_a = pa.read_table(tmp_path / "a.parquet")
    assert table_a.equals(pa.read_table(tmp_path / "b.parquet"))
    assert table_a.column_names == [name for name, _ in COLUMNS]
    rows = sorted(table_a.to_pylist(), key=lambda row: row["label"])
    assert [row["reward"] for row in rows] == [pytest.approx(1.1), pytest.approx(0.1)]
    assert rows[0]["prompt"] == task.prompt
    assert rows[0]["completion_tokens"] == 20 and rows[0]["git_sha"] == "abc123"
    assert {row["run_id"] for row in rows} == {str(run_id) for run_id in run_ids}


def test_a_completion_with_a_nul_byte_is_recorded(store: Store, settings: Settings) -> None:
    task = HELDOUT[0]
    completion = "\ufffd 6\x00 et"
    reward = score(task, completion, LOCAL)
    episode = Episode(task, completion, 40, 3, "hf", "tiny", None, "train", "step-1")
    events = store.load_events(record(store, settings, episode, reward, "abc123"))
    assert events[2].payload["content"] == "\ufffd 6\ufffd et"
    assert events[3].payload["answer"] == "\ufffd 6\ufffd et"


def test_heldout_eval_and_paired_bootstrap(store: Store, settings: Settings) -> None:
    document = evaluate(
        HELDOUT,
        {"base": Scripted("tiny", "bug"), "adapter": Scripted("tiny", "fix", adapter="a")},  # type: ignore[dict-item]
        LOCAL,
        k=2,
        seed=1,
        git_sha="abc123",
        store=store,
        settings=settings,
    )
    base, adapter = document["variants"]["base"], document["variants"]["adapter"]
    assert (base["pass_at_1"], adapter["pass_at_1"]) == (0.0, 1.0)
    assert adapter["solved_samples"] == adapter["samples"] == 8
    delta = document["adapter_minus_base"]
    assert delta["mean"] == 1.0 and delta["ci_95"] == [1.0, 1.0] and delta["unit"] == "task"
    assert (delta["resamples"], delta["seed"]) == (10_000, 1)
    with store._connection() as conn:
        counted = conn.execute(
            "SELECT count(*) AS n FROM rl_rewards WHERE phase = 'eval'"
        ).fetchone()
    assert counted is not None and counted["n"] == 16


def test_eval_refuses_training_tasks_and_mixed_sets() -> None:
    policy = {"base": Scripted("x", "fix")}
    with pytest.raises(ValueError, match="held-out tasks only"):
        evaluate(load_split("train")[:1], policy, LOCAL, k=1, seed=1, git_sha="x")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="one held-out set at a time"):
        evaluate(HELDOUT[:1] + UNSEEN[:1], policy, LOCAL, k=1, seed=1, git_sha="x")  # type: ignore[arg-type]


def test_seen_and_unseen_sets_are_scored_and_reported_separately() -> None:
    from conductor.rl.evaluate import evaluate_splits

    document = evaluate_splits(
        {"heldout": HELDOUT, "heldout_unseen": UNSEEN},
        {"base": Scripted("tiny", "bug"), "adapter": Scripted("tiny", "fix", adapter="a")},  # type: ignore[dict-item]
        LOCAL,
        k=1,
        seed=1,
        git_sha="abc123",
    )
    assert set(document["sets"]) == {"heldout", "heldout_unseen"}
    assert "variants" not in document and "adapter_minus_base" not in document
    seen, unseen = document["sets"]["heldout"], document["sets"]["heldout_unseen"]
    assert (seen["split"], seen["tasks"]) == ("heldout", 4)
    assert (unseen["split"], unseen["tasks"]) == ("heldout_unseen", 3)
    assert set(unseen["variants"]["adapter"]["per_task"]) == {t.id for t in UNSEEN}
    assert "adapter_minus_base" in seen and "adapter_minus_base" in unseen


@pytest.fixture
def vllm_stub() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """Speaks the OpenAI chat API like `vllm serve --enable-lora` would."""

    seen: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            seen.append(body)
            prompt = body["messages"][-1]["content"]
            # Several tasks share a function name; the buggy source is unique.
            task = next(t for t in HELDOUT if t.buggy_source in prompt)
            code = task.reference_source if body["model"] == "conductor-rl" else task.buggy_source
            payload = {
                "model": body["model"],
                "choices": [
                    {
                        "message": {"role": "assistant", "content": fenced(code)},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 30, "completion_tokens": 12},
            }
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", seen
    finally:
        server.shutdown()
        server.server_close()


def test_base_and_adapter_route_through_openai_compat(
    settings: Settings, vllm_stub: tuple[str, list[dict[str, Any]]]
) -> None:
    url, seen = vllm_stub
    served = replace(
        settings,
        provider="openai_compat",
        base_url=url,
        price_in=Decimal(0),
        price_out=Decimal(0),
    )
    variants = {
        "base": RouterPolicy(replace(served, model="Qwen/Qwen2.5-Coder-1.5B-Instruct")),
        "adapter": RouterPolicy(replace(served, model="conductor-rl"), adapter="conductor-rl"),
    }
    document = evaluate(HELDOUT, variants, LOCAL, k=1, seed=1, git_sha="abc123")  # type: ignore[arg-type]
    assert document["variants"]["base"]["pass_at_1"] == 0.0
    assert document["variants"]["adapter"]["pass_at_1"] == 1.0
    assert {body["model"] for body in seen} == {"Qwen/Qwen2.5-Coder-1.5B-Instruct", "conductor-rl"}
    assert all("tools" not in body for body in seen)


def test_configs_load_and_validate(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    m7b = load_config(root / "configs" / "rl" / "m7b.toml")
    assert m7b.model_id == "Qwen/Qwen2.5-Coder-1.5B-Instruct" and m7b.group_size >= 2
    smoke = load_config(root / "configs" / "rl" / "smoke.toml", steps=3)
    assert smoke.steps == 3
    bad = tmp_path / "bad.toml"
    bad.write_text((root / "configs" / "rl" / "smoke.toml").read_text() + "extra = 1\n")
    with pytest.raises(ValueError, match="unknown keys"):
        load_config(bad)


def test_training_refuses_heldout_tasks(tmp_path: Path) -> None:
    pytest.importorskip("trl")
    from conductor.rl.train import train

    config = load_config(Path(__file__).resolve().parents[1] / "configs" / "rl" / "smoke.toml")
    with pytest.raises(ValueError, match="train-split tasks only"):
        train(config, LOCAL, tmp_path, git_sha="x", tasks=load_split("heldout")[:1])


def test_the_gpu_script_pilots_by_default_and_evaluates_once() -> None:
    import subprocess

    script = Path(__file__).resolve().parents[1] / "scripts" / "rl-gpu-run.sh"
    assert subprocess.run(["bash", "-n", str(script)], check=False).returncode == 0
    text = script.read_text()
    assert 'RL_PILOT_STEPS="${RL_PILOT_STEPS:-10}"' in text
    assert "steps/min" in text and "s/completion" in text and "projected wall time" in text
    assert "uv sync --all-groups --extra rl" in text and "rl export" in text
    # One eval call, with the adapter, over both sets: no separate base-only eval.
    evals = [line for line in text.splitlines() if "conductor rl eval" in line]
    assert len(evals) == 1 and "--adapter" in evals[0]
    assert "--split both" in text
    # The pilot exits before the full run.
    assert text.index("exit 0") < text.index('--output-dir "$RL_OUT/train"')
