"""scripts/swebench-download.sh accepts real campaign names and nothing that escapes."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "swebench-download.sh"


def _run(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # A stub `gh` records its arguments instead of downloading anything.
    stub = tmp_path / "bin"
    stub.mkdir(exist_ok=True)
    gh = stub / "gh"
    gh.write_text('#!/usr/bin/env bash\necho "gh $*"\n', encoding="utf-8")
    gh.chmod(0o755)
    env = {**os.environ, "PATH": f"{stub}{os.pathsep}{os.environ['PATH']}"}
    return subprocess.run(
        ["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env, check=False
    )


@pytest.mark.parametrize(
    "campaign",
    ["gemini-3.1-flash-lite/seed-1", "haiku/seed-3", "smoke/seed-1", "a_b.c-d/seed-2"],
)
def test_accepts_campaign_folders(tmp_path: Path, campaign: str) -> None:
    result = _run(tmp_path, "123", campaign)
    assert result.returncode == 0, result.stderr
    assert f"--dir evals/swebench/{campaign}/report" in result.stdout


@pytest.mark.parametrize(
    "campaign",
    [
        "../haiku/seed-1",
        "../../etc/seed-1",
        "haiku/../seed-1",
        "a..b/seed-1",
        "./seed-1",
        "../seed-1",
        ".hidden/seed-1",
        "haiku/x/seed-1",
        "/abs/seed-1",
        "haiku/seed-4",
        "haiku",
        "haiku/seed-1/",
        "hai ku/seed-1",
        "haiku;rm/seed-1",
    ],
)
def test_rejects_anything_that_could_escape(tmp_path: Path, campaign: str) -> None:
    result = _run(tmp_path, "123", campaign)
    assert result.returncode == 2
    assert "Usage:" in result.stderr
    assert "gh " not in result.stdout


def test_rejects_a_non_numeric_run_id(tmp_path: Path) -> None:
    assert _run(tmp_path, "abc", "haiku/seed-1").returncode == 2
