from uuid import UUID

import psycopg
import pytest

from conductor.db import migration_sources, split_sql
from conductor.events import EventType
from conductor.loop import continue_run, prepare_run, start_run
from conductor.models.fake import FakeProvider
from conductor.store import IdempotencyConflict, NewEvent, Store
from conductor.tools.executor import LocalExecutor
from tests.test_loop import _script


def test_migrations_are_idempotent_and_pgvector_is_present(store: Store) -> None:
    assert store.migrate() == []
    with psycopg.connect(store.database_url) as conn:
        row = conn.execute("SELECT extname FROM pg_extension WHERE extname = 'vector'").fetchone()
    assert row is not None


def test_events_reject_update_delete_and_truncate(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    prepare_run(store=store, task="leave a row", settings=settings)
    for statement in (
        "UPDATE events SET type = 'RunFailed'",
        "DELETE FROM events",
        "TRUNCATE events",
    ):
        with psycopg.connect(store.database_url) as conn:
            with pytest.raises(psycopg.errors.RaiseException):
                conn.execute(statement)
            conn.rollback()


def test_sql_splitter_keeps_the_function_body_intact() -> None:
    script = dict(migration_sources())["001_init.sql"]
    statements = split_sql(script)
    function = next(
        item
        for item in statements
        if "conductor_reject_event_mutation" in item and "CREATE OR REPLACE" in item
    )
    assert "RAISE EXCEPTION" in function
    assert function.endswith(";")
    assert any(item.startswith("CREATE TRIGGER events_append_only_row") for item in statements)
    assert any("CREATE EXTENSION IF NOT EXISTS vector" in item for item in statements)


def test_load_and_resume_survive_a_terminated_backend(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    """Docker's port proxy can drop a live TCP session without Postgres logging it.

    Terminating the backend is that failure. The next read must open a new
    connection and the run must still resume.
    """

    run_id = prepare_run(store=store, task="Create hello.txt", settings=settings)
    store.load_events(run_id)
    with store._connection() as conn:
        row = conn.execute("SELECT pg_backend_pid() AS pid").fetchone()
    assert row is not None
    pid = int(row["pid"])
    with psycopg.connect(store.database_url, autocommit=True) as killer:
        killer.execute("SELECT pg_terminate_backend(%s)", (pid,))
    events = store.load_events(run_id)
    assert [event.type for event in events] == [EventType.RUN_STARTED]
    state = continue_run(
        run_id,
        store=store,
        provider=FakeProvider(script=_script()),
        executor=LocalExecutor(),
    )
    assert state.status == "completed"
    assert store.get_run(run_id) is not None
    assert store.get_run(run_id)["status"] == "completed"  # type: ignore[index]


def test_cached_connection_recovers_after_the_backend_is_killed(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    """The next call must not reuse a backend that Postgres already killed.

    pg_terminate_backend is the port-proxy failure: the TCP session is gone
    and the server is still up. A read recovers. An append that carries an
    idempotency key recovers, and a second insert of that key is a no-op.
    """

    run_id = prepare_run(store=store, task="Create hello.txt", settings=settings)
    with store._connection() as conn:
        row = conn.execute("SELECT pg_backend_pid() AS pid").fetchone()
    assert row is not None
    dead = int(row["pid"])
    with psycopg.connect(store.database_url, autocommit=True) as killer:
        killer.execute("SELECT pg_terminate_backend(%s)", (dead,))
    assert store.load_events(run_id)
    with store._connection() as conn:
        row = conn.execute("SELECT pg_backend_pid() AS pid").fetchone()
    assert row is not None
    assert int(row["pid"]) != dead

    with store._connection() as conn:
        row = conn.execute("SELECT pg_backend_pid() AS pid").fetchone()
    assert row is not None
    dead = int(row["pid"])
    with psycopg.connect(store.database_url, autocommit=True) as killer:
        killer.execute("SELECT pg_terminate_backend(%s)", (dead,))
    store.append(
        run_id,
        NewEvent(
            type=EventType.OBSERVATION,
            idempotency_key="killed-connection",
            payload={"output": "ok"},
        ),
    )
    with pytest.raises(IdempotencyConflict):
        store.append(
            run_id,
            NewEvent(
                type=EventType.OBSERVATION,
                idempotency_key="killed-connection",
                payload={"output": "ok"},
            ),
        )
    matched = [
        event for event in store.load_events(run_id) if event.idempotency_key == "killed-connection"
    ]
    assert len(matched) == 1


def test_migrate_and_resume_retry_a_dropped_handshake(store: Store, settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The first connect of a process is the one chaos resume uses.

    `store.migrate` used to call a bare `psycopg.connect`. Four refused
    handshakes must not fail migrate or the resume that follows. The fifth
    attempt is the one that is allowed to succeed.
    """

    monkeypatch.setattr("conductor.db.time.sleep", lambda _seconds: None)
    run_id = prepare_run(store=store, task="Create hello.txt", settings=settings)
    real = psycopg.connect
    remaining = {"n": 4}

    def flaky(*args, **kwargs):  # type: ignore[no-untyped-def]
        if remaining["n"] > 0:
            remaining["n"] -= 1
            raise psycopg.OperationalError("server closed the connection unexpectedly")
        return real(*args, **kwargs)

    monkeypatch.setattr("conductor.db.psycopg.connect", flaky)
    assert store.migrate() == []
    assert remaining["n"] == 0

    remaining["n"] = 4
    store._discard()
    state = continue_run(
        run_id,
        store=store,
        provider=FakeProvider(script=_script()),
        executor=LocalExecutor(),
    )
    assert remaining["n"] == 0
    assert state.status == "completed"


def test_completed_run_status_projection_matches_the_fold(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    state = start_run(
        store=store,
        provider=FakeProvider(script=_script()),
        executor=LocalExecutor(),
        task="Create hello.txt",
        settings=settings,
    )
    header = store.get_run(UUID(str(state.run_id)))
    assert header is not None
    assert header["status"] == "completed"
    assert EventType.RUN_COMPLETED.value == "RunCompleted"
