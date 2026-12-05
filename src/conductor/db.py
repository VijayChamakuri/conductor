"""SQL migrations.

Migrations are plain SQL files shipped inside the package. psycopg's
`execute` sends one statement, and a function body contains semicolons, so
the runner splits on semicolons that are outside dollar quotes rather than
shelling out to `psql` (the CI runner does not have it).
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row

# A dropped handshake did not run a statement. Retrying it cannot duplicate a write.
# 0.1s, 0.2s, 0.4s, 0.8s between five attempts. The last gap is just under a second,
# and the whole wait stays a few seconds.
CONNECT_ATTEMPTS = 5

# Transaction advisory lock held while migrations apply. The TypeScript API
# (api/src/migrate.ts) applies the same files under the same key, so a worker
# and the API starting together do not both run 003.
# The value is the ASCII bytes of "conductr" read as a big-endian integer.
MIGRATION_LOCK_KEY = 7165066909914985586


def connect(database_url: str, *, autocommit: bool = False) -> psycopg.Connection[dict[str, Any]]:
    """Open one connection. The handshake is retried. Statements are not.

    Migrations, the session advisory lock, and the reused query connection all
    enter through here. A bare `psycopg.connect` does not.
    """

    last: psycopg.OperationalError | None = None
    for attempt in range(CONNECT_ATTEMPTS):
        try:
            return psycopg.connect(database_url, row_factory=dict_row, autocommit=autocommit)
        except psycopg.OperationalError as exc:
            last = exc
            if attempt + 1 == CONNECT_ATTEMPTS:
                raise
            time.sleep(min(0.1 * (2**attempt), 1.0))
    raise psycopg.OperationalError("could not connect") from last


def split_sql(script: str) -> list[str]:
    """Split a migration into statements, keeping `$$` function bodies intact."""

    statements: list[str] = []
    buffer: list[str] = []
    in_dollar = False
    for line in script.splitlines(keepends=True):
        if "$$" in line and line.count("$$") % 2 == 1:
            in_dollar = not in_dollar
        buffer.append(line)
        if not in_dollar and line.rstrip().endswith(";"):
            statement = "".join(buffer).strip()
            if statement and not _only_comments(statement):
                statements.append(statement)
            buffer = []
    tail = "".join(buffer).strip()
    if tail and not _only_comments(tail):
        statements.append(tail)
    return statements


def _only_comments(statement: str) -> bool:
    for line in statement.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("--"):
            return False
    return True


def migrations_dir() -> Path:
    return Path(__file__).resolve().parent / "migrations"


def migration_sources() -> list[tuple[str, str]]:
    paths = sorted(migrations_dir().glob("*.sql"))
    return [(path.name, path.read_text(encoding="utf-8")) for path in paths]


def apply_migrations(database_url: str) -> list[str]:
    """Apply pending migrations. Returns the versions applied this call."""

    applied: list[str] = []
    with connect(database_url) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK_KEY,))
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
        done = {str(row["version"]) for row in rows}
        for version, script in migration_sources():
            if version in done:
                continue
            for statement in split_sql(script):
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migrations (version) VALUES (%s)",
                (version,),
            )
            applied.append(version)
        conn.commit()
    return applied
