"""`search` tool. It indexes the workspace, then returns hybrid hits."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from conductor.messages import ToolSpec
from conductor.retrieval.index import index_workspace, search
from conductor.store import Store
from conductor.tools.base import ToolContext, ToolResult, spec_of
from conductor.tools.executor import ToolExecutor

SEARCH_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "minLength": 1},
        "k": {"type": "integer", "minimum": 1, "maximum": 20},
    },
    "required": ["query"],
    "additionalProperties": False,
}


class SearchTool:
    name = "search"
    description = (
        "Search the workspace with BM25 plus a local embedding. "
        "Returns file paths, best first. Does not call a paid model."
    )
    parameters = SEARCH_PARAMETERS

    def __init__(self, store: Store) -> None:
        self._store = store

    def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip():
            return ToolResult(output="search requires a query string", is_error=True)
        k = arguments.get("k", 5)
        if isinstance(k, bool) or not isinstance(k, int) or k < 1:
            return ToolResult(output="k must be a positive integer", is_error=True)
        scope = ctx.workspace.name
        index_workspace(self._store, scope, ctx.workspace)
        hits = search(self._store, scope, query, k)
        if not hits:
            return ToolResult(output="no matches", is_error=False)
        return ToolResult(output="\n".join(hits), is_error=False)


class SearchExecutor:
    """Built-in or Docker tools, plus host-side search over pgvector."""

    def __init__(self, inner: ToolExecutor, store: Store) -> None:
        self._inner = inner
        self._search = SearchTool(store)

    def prepare(self, workspace: Path, environ: Mapping[str, str]) -> None:
        prepare = getattr(self._inner, "prepare", None)
        if callable(prepare):
            prepare(workspace, environ)

    def specs(self) -> tuple[ToolSpec, ...]:
        return (*self._inner.specs(), spec_of(self._search))

    def execute(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if name == "search":
            return self._search.execute(arguments, ctx)
        return self._inner.execute(name, arguments, ctx)

    def close(self) -> None:
        closer = getattr(self._inner, "close", None)
        if callable(closer):
            closer()
