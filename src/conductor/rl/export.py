"""Export RL episodes from the event log to Parquet (ADR 0015).

One row per episode, joined from `runs`, the episode's ModelResponded
event, and `rl_rewards`:

| column            | type      | meaning                                             |
| ----------------- | --------- | --------------------------------------------------- |
| run_id            | string    | the episode's run (`conductor show RUN_ID`)         |
| task_id           | string    | gym task id (evals/rl/*.jsonl)                      |
| split             | string    | train or heldout                                    |
| phase             | string    | train (a GRPO rollout) or eval                      |
| label             | string    | base, adapter, or the training step                 |
| prompt            | string    | the task prompt the model saw                       |
| completion        | string    | the model's answer                                  |
| reward            | float64   | correctness (1.0 or 0.0) + format (0.1 or 0.0)      |
| correct           | bool      | every hidden test passed                            |
| prompt_tokens     | int64     | tokens in the prompt                                |
| completion_tokens | int64     | tokens in the completion                            |
| model             | string    | base model id                                       |
| adapter           | string    | LoRA adapter path, or null for the base model       |
| git_sha           | string    | commit that produced the episode                    |
| created_at        | timestamp | when the reward was recorded (UTC)                  |

The export is a snapshot of every recorded episode, sorted by run id and
written atomically. Running it twice writes the same rows: it is
idempotent. Local disk only; uploading to S3 is milestone 8.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from conductor.store import Store

DEFAULT_PATH = Path("trajectories") / "episodes.parquet"
COLUMNS = (
    ("run_id", "string"),
    ("task_id", "string"),
    ("split", "string"),
    ("phase", "string"),
    ("label", "string"),
    ("prompt", "string"),
    ("completion", "string"),
    ("reward", "float64"),
    ("correct", "bool"),
    ("prompt_tokens", "int64"),
    ("completion_tokens", "int64"),
    ("model", "string"),
    ("adapter", "string"),
    ("git_sha", "string"),
    ("created_at", "timestamp"),
)

_QUERY = """
SELECT r.id::text AS run_id, w.task_id, w.split, w.phase, w.label, r.task AS prompt,
       e.payload->>'content' AS completion, w.reward, w.correct,
       COALESCE((e.payload->'usage'->>'input_tokens')::bigint, 0) AS prompt_tokens,
       COALESCE((e.payload->'usage'->>'output_tokens')::bigint, 0) AS completion_tokens,
       w.model, w.adapter, w.git_sha, w.created_at
FROM rl_rewards w
JOIN runs r ON r.id = w.run_id
JOIN events e ON e.run_id = w.run_id AND e.type = 'ModelResponded'
ORDER BY r.id
"""


def episodes(store: Store) -> list[dict[str, Any]]:
    with store._connection() as conn:
        return [dict(row) for row in conn.execute(_QUERY).fetchall()]


def schema() -> Any:
    import pyarrow as pa

    kinds = {
        "string": pa.string(),
        "float64": pa.float64(),
        "bool": pa.bool_(),
        "int64": pa.int64(),
        "timestamp": pa.timestamp("us", tz="UTC"),
    }
    return pa.schema([(name, kinds[kind]) for name, kind in COLUMNS])


def export(store: Store, path: Path = DEFAULT_PATH) -> tuple[Path, int]:
    import pyarrow as pa
    import pyarrow.parquet as pq

    rows = episodes(store)
    table = pa.Table.from_pylist(rows, schema=schema())
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(path.suffix + ".partial")
    pq.write_table(table, partial)
    os.replace(partial, path)
    return path, len(rows)
