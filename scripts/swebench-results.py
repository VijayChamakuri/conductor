"""Build the committed SWE-bench result JSON and render its benchmark table."""

from pathlib import Path

from conductor.swebench.generate import write_json
from conductor.swebench.results import collect, render

root = Path(__file__).resolve().parents[1]
payload = collect(root / "evals" / "swebench")
write_json(root / "evals" / "swebench-lite-20.json", payload)
(root / "docs" / "benchmarks.md").write_text(render(payload), encoding="utf-8")
