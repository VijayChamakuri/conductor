"""Grade one seed on x86 with the official SWE-bench harness."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from conductor.swebench.estimate import SUPPORTED_MODELS
from conductor.swebench.generate import write_json
from conductor.swebench.subset import DATASET, REVISION, SPLIT, load_dataset, load_pinned

HARNESS_VERSION = "4.1.0"
REPORT_NAME = "harness-report.json"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("predictions", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    root = Path.cwd().resolve()
    predictions = args.predictions.resolve()
    if not predictions.is_relative_to(root) or predictions.suffix != ".jsonl":
        parser.error("predictions must be a .jsonl file inside the repository")
    if not predictions.is_file():
        parser.error("predictions file is missing")
    raw = predictions.read_bytes()
    rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
    if not rows or any(
        not isinstance(row, dict)
        or set(row) != {"instance_id", "model_name_or_path", "model_patch"}
        or any(not isinstance(value, str) for value in row.values())
        for row in rows
    ):
        parser.error("expected official SWE-bench predictions JSONL")
    ids = {row["instance_id"] for row in rows}
    if len(ids) != len(rows) or not ids <= {item.instance_id for item in load_pinned()}:
        parser.error("predictions must contain distinct pinned instances")
    models = {row["model_name_or_path"] for row in rows}
    supported = {model for ids in SUPPORTED_MODELS.values() for model in ids}
    if len(models) != 1 or not models <= supported:
        parser.error("a predictions file must contain one Milestone 6 model")

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="conductor-grade-") as raw_dir:
        work = Path(raw_dir)
        data = work / "dataset.json"
        selected = [row for row in load_dataset() if row["instance_id"] in ids]
        if ids != {row["instance_id"] for row in selected}:
            parser.error("pinned dataset is missing requested instances")
        write_json(data, selected)
        (model,) = models
        run_id = hashlib.sha256(raw).hexdigest()[:16]
        subprocess.run(
            [
                sys.executable,
                "-m",
                "swebench.harness.run_evaluation",
                "--dataset_name",
                str(data),
                "--split",
                SPLIT,
                "--instance_ids",
                *sorted(ids),
                "--predictions_path",
                str(predictions),
                "--max_workers",
                "2",
                "--run_id",
                run_id,
                "--cache_level",
                "none",
            ],
            cwd=work,
            check=True,
        )
        report = work / f"{model}.{run_id}.json"
        summary = json.loads(report.read_text(encoding="utf-8"))
        if set(summary["submitted_ids"]) != ids or summary["total_instances"] != len(ids):
            raise ValueError("harness did not grade the requested subset")
        shutil.copyfile(report, output / REPORT_NAME)
        for path in (work / "logs" / "run_evaluation" / run_id).glob("*/*/report.json"):
            instance_dir = output / "instances" / path.parent.name
            instance_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, instance_dir / "report.json")
        write_json(
            output / "grading.json",
            {
                "harness_version": HARNESS_VERSION,
                "dataset": DATASET,
                "dataset_revision": REVISION,
                "split": SPLIT,
                "instance_ids": sorted(ids),
                "predictions_sha256": hashlib.sha256(raw).hexdigest(),
                "model": model,
            },
        )
        if summary["error_ids"] or summary["incomplete_ids"]:
            raise RuntimeError("the grader reported infrastructure errors or incomplete jobs")


if __name__ == "__main__":
    main()
