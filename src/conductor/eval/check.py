"""Deterministic checkers. No model is asked whether the task passed."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any


def check_task(checker: dict[str, Any], workspace: Path, answer: str | None) -> tuple[bool, str]:
    try:
        return _check(checker, workspace, answer or "")
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        return False, f"checker error: {exc}"


def _check(checker: dict[str, Any], workspace: Path, answer: str) -> tuple[bool, str]:
    kind = str(checker["type"])
    if kind == "all":
        details: list[str] = []
        for child in checker["checks"]:
            ok, detail = _check(dict(child), workspace, answer)
            if not ok:
                return False, detail
            details.append(detail)
        return True, "; ".join(details) or "ok"
    if kind == "file_equals":
        path = _path(workspace, str(checker["path"]))
        if not path.is_file():
            return False, f"missing {checker['path']}"
        actual = path.read_text(encoding="utf-8")
        expected = str(checker["content"])
        if actual != expected:
            return False, f"{checker['path']} was {actual!r}, expected {expected!r}"
        return True, f"{checker['path']} matched"
    if kind == "file_contains":
        path = _path(workspace, str(checker["path"]))
        if not path.is_file():
            return False, f"missing {checker['path']}"
        text = path.read_text(encoding="utf-8")
        needle = str(checker["text"])
        if needle not in text:
            return False, f"{checker['path']} does not contain {needle!r}"
        return True, f"{checker['path']} contains {needle!r}"
    if kind == "file_not_contains":
        path = _path(workspace, str(checker["path"]))
        if not path.is_file():
            return False, f"missing {checker['path']}"
        text = path.read_text(encoding="utf-8")
        needle = str(checker["text"])
        if needle in text:
            return False, f"{checker['path']} still contains {needle!r}"
        return True, f"{checker['path']} does not contain {needle!r}"
    if kind == "json_equals":
        path = _path(workspace, str(checker["path"]))
        if not path.is_file():
            return False, f"missing {checker['path']}"
        actual = json.loads(path.read_text(encoding="utf-8"))
        expected = checker["content"]
        if actual != expected:
            return False, f"{checker['path']} JSON did not match"
        return True, f"{checker['path']} JSON matched"
    if kind == "answer_equals":
        expected = str(checker["content"])
        if answer.strip() != expected.strip():
            return False, f"answer was {answer!r}"
        return True, "answer matched"
    if kind == "python_unittest":
        tests = str(checker["tests"])
        completed = subprocess.run(
            [sys.executable, "-m", "unittest", tests],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if completed.returncode != 0:
            tail = (completed.stderr or completed.stdout or "").strip().splitlines()
            detail = tail[-1] if tail else f"unittest exited {completed.returncode}"
            return False, detail
        return True, f"{tests} passed"
    raise ValueError(f"unknown checker {kind!r}")


def _path(workspace: Path, raw: str) -> Path:
    path = (workspace / raw).resolve()
    root = workspace.resolve()
    if path != root and root not in path.parents:
        raise ValueError(f"checker path escapes the workspace: {raw}")
    return path
