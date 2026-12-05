"""Pinned SWE-bench Lite subset.

N is 10. The public test split has 300 instances. Ten is enough for a paired
bootstrap to be defined and small enough that the dry-run dollar ceiling is
something a person can approve before any model is called. The ids are
`random.Random(1).sample(sorted(all_ids), 10)` at the pinned dataset
revision. Problem text is not copied into the repo. `problem_chars` is the
character count measured from that revision, used only by the estimate.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

DATASET = "princeton-nlp/SWE-bench_Lite"
REVISION = "6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2"
SEED = 1
SUBSET_SIZE = 10


@dataclass(frozen=True)
class PinnedInstance:
    instance_id: str
    repo: str
    base_commit: str
    problem_chars: int
    fail_to_pass_count: int
    pass_to_pass_count: int


def load_pinned() -> list[PinnedInstance]:
    raw = json.loads(Path(__file__).with_name("pinned.json").read_text(encoding="utf-8"))
    return [
        PinnedInstance(
            instance_id=str(item["instance_id"]),
            repo=str(item["repo"]),
            base_commit=str(item["base_commit"]),
            problem_chars=int(item["problem_chars"]),
            fail_to_pass_count=int(item["fail_to_pass_count"]),
            pass_to_pass_count=int(item["pass_to_pass_count"]),
        )
        for item in raw["instances"]
    ]
