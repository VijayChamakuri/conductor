"""Run FAIL_TO_PASS and PASS_TO_PASS against a workspace.

The CI path uses the fixture repo in this package. It is a normal Python
tree, so it runs on arm64 without emulation. Upstream SWE-bench images and
many project test environments are linux/amd64. On an arm64 Mac, Docker
Desktop can emulate them and is often slow or broken. `conductor swebench run`
without `--fixture` refuses on arm64 unless `--allow-emulation` is set, and
this repository does not download those images in CI.
"""

from __future__ import annotations

import platform
import shutil
import subprocess
import sys
from pathlib import Path

FIXTURE = Path(__file__).with_name("fixture_repo")
FAIL_TO_PASS = "test_fail"
PASS_TO_PASS = "test_pass"


def arm64_host() -> bool:
    return platform.machine().lower() in {"arm64", "aarch64"}


def copy_fixture(workspace: Path) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    for path in FIXTURE.iterdir():
        if path.is_file():
            shutil.copy(path, workspace / path.name)


def apply_gold_fix(workspace: Path) -> None:
    source = workspace / "app.py"
    source.write_text("def add(left, right):\n    return left + right\n", encoding="utf-8")


def run_listed_tests(workspace: Path, tests: list[str]) -> tuple[bool, str]:
    if not tests:
        return True, "no tests"
    completed = subprocess.run(
        [sys.executable, "-m", "unittest", *tests],
        cwd=workspace,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    detail = (completed.stderr or completed.stdout or "").strip().splitlines()
    tail = detail[-1] if detail else f"exit {completed.returncode}"
    return completed.returncode == 0, tail


def grade_fixture(workspace: Path) -> dict[str, object]:
    fail_ok, fail_detail = run_listed_tests(workspace, [FAIL_TO_PASS])
    pass_ok, pass_detail = run_listed_tests(workspace, [PASS_TO_PASS])
    return {
        "schema": "conductor.swebench.result/v1",
        "instance_id": "fixture-add",
        "fail_to_pass": fail_ok,
        "pass_to_pass": pass_ok,
        "passed": fail_ok and pass_ok,
        "fail_detail": fail_detail,
        "pass_detail": pass_detail,
        "provider": "fake",
        "cost_usd": "0.00000000",
        "tokens": 0,
    }
