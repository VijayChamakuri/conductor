"""The verifiable reward (ADR 0015).

    reward = correctness + format
    correctness = 1.0 if every hidden test passes, else 0.0
    format      = 0.1 if the answer parses and defines the task's function, else 0.0

A timeout, a crash, or an answer that cannot be run scores 0.0 in total,
format included. pass@1 counts correctness only.

The answer runs in a sandbox through the same `ToolExecutor` every tool
uses: Docker in real use, the local executor only in tests. Only the call
arguments enter the sandbox. The expected values stay in this process and
are compared here, so code that prints a fake "all passed" line or exits
early gains nothing: the only way to score is to return the right values.
"""

from __future__ import annotations

import ast
import json
import math
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from conductor.rl.gym import Task
from conductor.tools.base import ToolContext
from conductor.tools.executor import ToolExecutor

FORMAT_REWARD = 0.1
CORRECT_REWARD = 1.0
TIMEOUT_SECONDS = 10.0
_MARKER = "CONDUCTOR_RL_RESULT "
_FENCE = re.compile(r"```(?:python|py)?[ \t]*\n(.*?)```", re.DOTALL)

_RUNNER = """\
import json
import os
import sys

# `python -I` leaves the script's directory off sys.path. Add only that.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.setrecursionlimit(2000)
cases = json.loads(open("cases.json", encoding="utf-8").read())
results = []
try:
    import solution
    fn = getattr(solution, ENTRY)
except BaseException as exc:
    print(MARKER + json.dumps({"error": type(exc).__name__}))
    raise SystemExit(0)
for args in cases:
    try:
        value = fn(*args)
        json.dumps(value)
        results.append({"ok": True, "value": value})
    except BaseException as exc:
        results.append({"ok": False, "error": type(exc).__name__})
print(MARKER + json.dumps({"results": results}))
"""


@dataclass(frozen=True)
class Reward:
    total: float
    correct: bool
    format_ok: bool
    passed: int
    cases: int
    detail: str


def extract_code(completion: str) -> str:
    """The last fenced Python block, or the whole answer when there is none."""

    blocks = _FENCE.findall(completion)
    return blocks[-1] if blocks else completion


def check_format(code: str, entry_point: str) -> bool:
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return False
    return any(isinstance(node, ast.FunctionDef) and node.name == entry_point for node in tree.body)


def score(
    task: Task, completion: str, executor: ToolExecutor, *, timeout: float = TIMEOUT_SECONDS
) -> Reward:
    code = extract_code(completion)
    if not check_format(code, task.entry_point):
        return Reward(0.0, False, False, 0, len(task.tests), "unparseable or missing function")
    with tempfile.TemporaryDirectory(prefix="conductor-rl-") as tmp:
        workspace = Path(tmp)
        (workspace / "solution.py").write_text(code, encoding="utf-8")
        (workspace / "cases.json").write_text(
            json.dumps([test["args"] for test in task.tests]), encoding="utf-8"
        )
        runner = _RUNNER.replace("ENTRY", repr(task.entry_point)).replace("MARKER", repr(_MARKER))
        (workspace / "run_tests.py").write_text(runner, encoding="utf-8")
        result = executor.execute(
            "shell",
            {"command": "python -I run_tests.py", "timeout_seconds": timeout},
            ToolContext(workspace=workspace, environ={"PATH": _path()}),
        )
    if result.is_error and result.output.startswith("command timed out"):
        return Reward(0.0, False, True, 0, len(task.tests), "timeout")
    report = _last_report(result.output)
    if report is None or "error" in report:
        reason = report["error"] if report else "no result (crash)"
        return Reward(0.0, False, True, 0, len(task.tests), f"crash: {reason}")
    outcomes = report.get("results")
    if not isinstance(outcomes, list) or len(outcomes) != len(task.tests):
        return Reward(0.0, False, True, 0, len(task.tests), "malformed result")
    passed = sum(
        1
        for outcome, test in zip(outcomes, task.tests, strict=True)
        if isinstance(outcome, dict)
        and outcome.get("ok")
        and _same(outcome.get("value"), test["expected"])
    )
    correct = passed == len(task.tests)
    total = (CORRECT_REWARD if correct else 0.0) + FORMAT_REWARD
    return Reward(total, correct, True, passed, len(task.tests), "passed" if correct else "failed")


def _last_report(output: str) -> dict[str, Any] | None:
    report = None
    for line in output.splitlines():
        if line.startswith(_MARKER):
            try:
                parsed = json.loads(line[len(_MARKER) :])
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                report = parsed
    return report


def _same(actual: Any, expected: Any) -> bool:
    if isinstance(expected, float) or isinstance(actual, float):
        if isinstance(actual, bool) or isinstance(expected, bool):
            return False
        if not isinstance(actual, (int, float)) or not isinstance(expected, (int, float)):
            return False
        return math.isclose(actual, expected, rel_tol=1e-9, abs_tol=1e-12)
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(
            _same(a, e) for a, e in zip(actual, expected, strict=True)
        )
    return bool(actual == expected)


def _path() -> str:
    import os

    return os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
