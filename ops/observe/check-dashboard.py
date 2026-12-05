"""Check the provisioned dashboard and its Prometheus metric references."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# The dashboard uses this small subset of PromQL functions and operators.
PROMQL = {"sum", "rate", "increase", "histogram_quantile", "by", "max"}

if __name__ == "__main__":
    dashboard = json.loads((ROOT / "dashboards/conductor.json").read_text())
    metrics = json.loads((ROOT / "metrics.json").read_text())
    referenced = set()
    for panel in dashboard["panels"]:
        for target in panel["targets"]:
            if panel["datasource"]["type"] == "tempo":
                assert target["queryType"] == "traceql" and target["query"], panel["title"]
                continue
            expression = target["expr"]
            expression = re.sub(r'"[^"]*"|\[[^\]]*\]|\{[^}]*\}|\bby\s*\([^)]*\)', "", expression)
            names = set(re.findall(r"\b[A-Za-z_:][A-Za-z0-9_:]*\b", expression)) - PROMQL
            unknown = names - metrics.keys()
            assert names and not unknown, (panel["title"], sorted(unknown))
            referenced.update(names)
    assert referenced == metrics.keys(), sorted(metrics.keys() - referenced)
    print(f"Dashboard validated against {len(referenced)} metric series")
