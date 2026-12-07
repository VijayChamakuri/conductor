"""Build the committed SWE-bench result JSON and render its benchmark table."""

from pathlib import Path

from conductor.swebench.generate import write_json
from conductor.swebench.results import collect, render

root = Path(__file__).resolve().parents[1]
payload = collect(root / "evals" / "swebench")
write_json(root / "evals" / "swebench-lite-20.json", payload)
benchmark_doc = root / "docs" / "benchmarks.md"
existing = benchmark_doc.read_text(encoding="utf-8") if benchmark_doc.exists() else ""
# Preserve the RL results, which come from a separate run archive.
_, heading, appendix = existing.partition("\n## M7b RL results\n")
benchmark_doc.write_text(render(payload) + heading + appendix, encoding="utf-8")
