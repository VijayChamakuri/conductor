"""The public leaderboard page (ADR 0018), built only from committed eval JSON.

    uv run python scripts/leaderboard.py           # write site/leaderboard/index.html
    uv run python scripts/leaderboard.py --check   # fail if the page is stale

Every result shows its mean, its 95% CI, and n. SWE-bench Lite rows come
from `evals/swebench-lite-20.json` (mean pass@1 over seeds, CI resampling
instances). RL rows come from `evals/rl/m7b/summary.json` and `eval.json`:
seen and unseen held-out sets are separate rows, never pooled, and the CI
is that of the adapter's gain over the base model. Caddy serves the page at
/leaderboard. `tests/test_leaderboard.py` checks every number on it against
the JSON.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SWEBENCH = ROOT / "evals" / "swebench-lite-20.json"
RL_SUMMARY = ROOT / "evals" / "rl" / "m7b" / "summary.json"
RL_EVAL = ROOT / "evals" / "rl" / "m7b" / "eval.json"
PAGE = ROOT / "site" / "leaderboard" / "index.html"
RL_SETS = {"heldout": "Seen families", "heldout_unseen": "Unseen families"}


def _load(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def points(value: float) -> str:
    return f"{value * 100:+.1f}"


def swebench_rows(data: dict[str, Any]) -> list[dict[str, str]]:
    n = f"{len(data['instance_ids'])} instances \N{MULTIPLICATION SIGN} {len(data['seeds'])} seeds"
    rows = []
    for result in sorted(data["models"].values(), key=lambda m: -m["mean_pass_at_1"]):
        low, high = result["ci_95"]
        rows.append(
            {
                "model": result["model"],
                "mean": pct(result["mean_pass_at_1"]),
                "ci": f"[{pct(low)}, {pct(high)}]",
                "n": n,
                "cost": f"${float(result['total_cost_usd']):.2f}",
            }
        )
    return rows


def rl_rows(summary: dict[str, Any], scores: dict[str, Any]) -> list[dict[str, str]]:
    rows = []
    for split, label in RL_SETS.items():
        result = summary["sets"][split]
        recorded = scores["sets"][split]
        gain = result["adapter_minus_base"]
        low, high = (f"{bound * 100:.1f}" for bound in gain["ci_95"])
        rows.append(
            {
                "set": f"{label} ({split})",
                "n": f"{recorded['tasks']} tasks \N{MULTIPLICATION SIGN} {recorded['k']} samples",
                "base": pct(result["base_pass_at_1"]),
                "adapter": pct(result["adapter_pass_at_1"]),
                "gain": points(gain["mean"]),
                "ci": f"[{low}, {high}]",
            }
        )
    return rows


def _table(headers: list[str], rows: list[list[str]]) -> str:
    head = "".join(f"<th>{cell}</th>" for cell in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


_STYLE = """
:root { --bg: #ffffff; --fg: #1d1d1f; --muted: #5f6368; --line: #e3e3e6; --accent: #2457c5; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #111214; --fg: #ececee; --muted: #a0a3a8; --line: #2c2e33; --accent: #8fb1ff; }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--fg);
  font: 16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 880px; margin: 0 auto; padding: 32px 16px 48px; }
h1 { font-size: 1.6rem; margin: 0 0 4px; }
h2 { font-size: 1.15rem; margin: 32px 0 8px; }
p { color: var(--muted); margin: 4px 0 12px; }
.scroll { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-variant-numeric: tabular-nums; }
th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--line);
  white-space: nowrap; }
th { font-weight: 600; font-size: 0.9rem; color: var(--muted); }
code { font: 0.9em ui-monospace, SFMono-Regular, Menlo, monospace; }
a { color: var(--accent); }
"""


def render(swebench: dict[str, Any], summary: dict[str, Any], scores: dict[str, Any]) -> str:
    swe = swebench_rows(swebench)
    rl = rl_rows(summary, scores)
    esc = html.escape
    swe_table = _table(
        ["Model", "Mean <code>pass@1</code>", "95% CI", "n", "Cost"],
        [
            [f"<code>{esc(r['model'])}</code>", r["mean"], r["ci"], esc(r["n"]), r["cost"]]
            for r in swe
        ],
    )
    rl_table = _table(
        [
            "Held-out set",
            "n",
            "Base <code>pass@1</code>",
            "Adapter <code>pass@1</code>",
            "Gain, points",
            "95% CI, points",
        ],
        [[esc(r["set"]), esc(r["n"]), r["base"], r["adapter"], r["gain"], r["ci"]] for r in rl],
    )
    swe_boot = swebench["bootstrap"]
    rl_boot = summary["sets"]["heldout"]["adapter_minus_base"]
    base_model = scores["sets"]["heldout"]["variants"]["base"]["model"]
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Conductor Leaderboard</title>
<style>{_STYLE}</style>
</head>
<body>
<main>
<h1>Conductor leaderboard</h1>
<p>Generated from committed eval JSON by <code>scripts/leaderboard.py</code>. Every result shows its mean, its 95% confidence interval, and n.</p>

<h2>SWE-bench Lite</h2>
<p>Pinned instances graded by the official harness. The CI resamples instances with all their seeds together ({swe_boot["resamples"]:,} resamples, seed {swe_boot["seed"]}). Source: <a href="https://github.com/VijayChamakuri/conductor/blob/main/evals/swebench-lite-20.json"><code>evals/swebench-lite-20.json</code></a>.</p>
<div class="scroll">{swe_table}</div>

<h2>RL gym: GRPO + LoRA</h2>
<p>Base model <code>{esc(base_model)}</code> against base + adapter on generated code-fix tasks. Seen and unseen task families are separate rows, never pooled. Gains are absolute differences in percentage points, with a paired bootstrap CI over tasks ({rl_boot["resamples"]:,} resamples, seed {rl_boot["seed"]}). Source: <a href="https://github.com/VijayChamakuri/conductor/tree/main/evals/rl/m7b"><code>evals/rl/m7b/</code></a>.</p>
<div class="scroll">{rl_table}</div>
</main>
</body>
</html>
"""


def build() -> str:
    return render(_load(SWEBENCH), _load(RL_SUMMARY), _load(RL_EVAL))
