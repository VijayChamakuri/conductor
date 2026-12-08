from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from conductor import bench, chaos


def test_load_sends_the_env_workspace_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sent: list[dict[str, Any]] = []

    class Client:
        def __init__(self, api: str) -> None:
            pass

        def create_run(self, spec: dict[str, Any]) -> dict[str, Any]:
            sent.append(spec)
            raise bench.BenchError("stop")

        def close(self) -> None:
            pass

    class Proc:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float) -> int:
            return 0

    monkeypatch.setenv("CONDUCTOR_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(bench, "Store", lambda url: SimpleNamespace(migrate=lambda: None))
    monkeypatch.setattr(chaos, "_require_empty_queue", lambda store: None)
    monkeypatch.setattr(chaos, "_ensure_api", lambda api, url: None)
    monkeypatch.setattr(bench, "ApiClient", Client)
    monkeypatch.setattr(bench.subprocess, "Popen", Proc)
    with pytest.raises(bench.BenchError, match="stop"):
        bench.load(runs=1, workers=1, database_url="x", api="x", output=None, command=[])
    assert sent[0]["workspace_root"] == str(tmp_path.resolve())
