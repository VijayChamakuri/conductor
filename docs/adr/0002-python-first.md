# ADR 0002: Python first

## Status

Superseded by [ADR 0011](0011-typescript-api-python-workers.md).

## Context

The runtime has to talk to Postgres, call model APIs, run tools, and be
tested carefully. A TypeScript trace viewer is planned, because a timeline
is easier to read in a browser than in a terminal. Building both in the
first milestone would split the time across two stacks before either one
is worth reading.

Python is the language the tests, the CLI, and the model SDKs already live
in for most agent work. The standard library covers subprocesses and paths.
`uv` makes a 3.12 environment reproducible without a hand-written virtualenv
tutorial.

## Decision

The Day 1 runtime is a Python 3.12 package in `src/conductor`, managed with
`uv`. The CLI is Typer. The trace viewer is not started. When it exists it
should read the same Postgres log, not a second copy of the events.

Type hints are on, and `mypy --strict` is part of CI. The cost of a strict
check is small next to the cost of a resume bug that only shows up when a
payload is missing a field.

## Consequences

- One language to install for the milestone that has to be correct.
- The viewer can be added later without rewriting the log. The event
  payloads are JSON with a closed set of type names, which a TypeScript
  client can decode on its own.
- Developers who want the viewer today use `conductor show`, which prints
  the same timeline the viewer will eventually draw.

## Amendment (2026-12-05)

`viewer/` is a read-only Next.js list and timeline over this Postgres log. The orchestrator is still the Python package. There is no TypeScript API and no second copy of the events. `conductor show` remains the terminal view of the same rows.

## Superseded (2026-12-05)

[ADR 0011](0011-typescript-api-python-workers.md) moves the API and the run state machine to TypeScript in `api/`. Python keeps the agent loop, the tools, and the eval runner, and runs them as workers that claim jobs from Postgres.
