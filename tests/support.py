"""Small test doubles shared by the loop tests."""

from __future__ import annotations

from threading import Lock

from conductor.messages import ToolSpec
from conductor.tools.base import ToolContext, ToolResult
from conductor.tools.executor import LocalExecutor, ToolExecutor


class CountingExecutor:
    def __init__(self, inner: ToolExecutor | None = None) -> None:
        self.inner = inner if inner is not None else LocalExecutor()
        self.calls: list[tuple[str, dict[str, object]]] = []
        self._lock = Lock()

    def specs(self) -> tuple[ToolSpec, ...]:
        return self.inner.specs()

    def execute(self, name: str, arguments: dict[str, object], ctx: ToolContext) -> ToolResult:
        with self._lock:
            self.calls.append((name, dict(arguments)))
        return self.inner.execute(name, arguments, ctx)
