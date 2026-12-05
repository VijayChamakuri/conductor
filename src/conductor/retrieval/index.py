"""Store chunk embeddings in pgvector and search them."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from conductor.retrieval.embed import embed, to_pgvector
from conductor.retrieval.rank import hybrid_rank
from conductor.store import Store

_TEXT_SUFFIXES = {".py", ".md", ".txt", ".json", ".rst"}


def index_paths(store: Store, scope: str, documents: list[tuple[str, str]]) -> int:
    with store._connection() as conn:
        conn.execute("DELETE FROM code_chunks WHERE scope = %s", (scope,))
        for path, text in documents:
            vector = to_pgvector(embed(f"{path}\n{text}"))
            conn.execute(
                """
                INSERT INTO code_chunks (scope, path, content, embedding)
                VALUES (%s, %s, %s, %s::vector)
                """,
                (scope, path, text, vector),
            )
    return len(documents)


def index_workspace(store: Store, scope: str, workspace: Path) -> int:
    documents: list[tuple[str, str]] = []
    if not workspace.is_dir():
        return 0
    for path in sorted(workspace.rglob("*")):
        if path.suffix.lower() not in _TEXT_SUFFIXES or path.is_symlink() or not path.is_file():
            continue
        if path.stat().st_size > 100_000:
            continue
        data = path.read_bytes()
        # A text suffix can belong to a binary fixture. PostgreSQL text rejects NUL.
        if b"\x00" in data:
            continue
        text = data.decode("utf-8", errors="replace")
        documents.append((str(path.relative_to(workspace)), text))
    return index_paths(store, scope, documents)


def search(store: Store, scope: str, query: str, k: int) -> list[str]:
    def load(conn: Any) -> list[tuple[str, str]]:
        rows = conn.execute(
            """
            SELECT path, content
            FROM code_chunks
            WHERE scope = %s
            ORDER BY embedding <=> %s::vector
            """,
            (scope, to_pgvector(embed(query))),
        ).fetchall()
        return [(str(row["path"]), str(row["content"])) for row in rows]

    documents = store._read(load)
    if not documents:
        return []
    return hybrid_rank(query, documents, k)
