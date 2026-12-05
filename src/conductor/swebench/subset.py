"""SWE-bench Lite test subset, sampled once from the pinned Parquet revision."""

from __future__ import annotations

import json
import random
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx

DATASET = "princeton-nlp/SWE-bench_Lite"
REVISION = "6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2"
SPLIT = "test"
SEED = 1
SUBSET_SIZE = 20
PINNED = Path(__file__).with_name("pinned.json")
PARQUET_URL = (
    f"https://huggingface.co/datasets/{DATASET}/resolve/{REVISION}/data/test-00000-of-00001.parquet"
)


@dataclass(frozen=True)
class PinnedInstance:
    instance_id: str
    repo: str
    base_commit: str
    problem_chars: int
    fail_to_pass_count: int
    pass_to_pass_count: int


def load_pinned() -> list[PinnedInstance]:
    raw = json.loads(PINNED.read_text(encoding="utf-8"))
    return [PinnedInstance(**item) for item in raw["instances"]]


def load_dataset() -> list[dict[str, Any]]:
    """Load the authoritative revision for local generation or x86 grading."""
    from io import BytesIO

    import pyarrow.parquet as parquet

    response = httpx.get(PARQUET_URL, follow_redirects=True, timeout=60)
    response.raise_for_status()
    return list(parquet.read_table(BytesIO(response.content)).to_pylist())


def sample_ids(ids: list[str], size: int = SUBSET_SIZE) -> list[str]:
    if len(ids) != len(set(ids)):
        raise ValueError("dataset contains duplicate instance IDs")
    return random.Random(SEED).sample(sorted(ids), size)


def pin(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_id = {item["instance_id"]: item for item in rows}
    selected = sample_ids([row["instance_id"] for row in rows])
    instances = [
        PinnedInstance(
            instance_id=row["instance_id"],
            repo=row["repo"],
            base_commit=row["base_commit"],
            problem_chars=len(row["problem_statement"]),
            fail_to_pass_count=len(json.loads(row["FAIL_TO_PASS"])),
            pass_to_pass_count=len(json.loads(row["PASS_TO_PASS"])),
        )
        for row in (by_id[instance_id] for instance_id in selected)
    ]
    return {
        "dataset": DATASET,
        "revision": REVISION,
        "split": SPLIT,
        "seed": SEED,
        "size": len(instances),
        "selection": f"random.Random({SEED}).sample(sorted(instance_id), {SUBSET_SIZE})",
        "instances": [asdict(instance) for instance in instances],
    }


if __name__ == "__main__":
    print(json.dumps(pin(load_dataset()), indent=2))
