# ADR 0008: MCP client, stdio first

## Status

Accepted.

## Context

MCP tools should not be a second agent loop. A tool the model calls has to pass the same budget check, land in the same event log, and resume the same way as `shell` and `file`. The first servers worth calling are local processes that speak JSON-RPC on stdin and stdout.

Conductor is not, in this change, an MCP server. Other clients do not attach to a run through MCP.

## Decision

`--mcp` (or `CONDUCTOR_MCP`) is a command. Conductor starts it, speaks the `Content-Length` framing, and sends `initialize`, `notifications/initialized`, `tools/list`, and `tools/call`.

Those tools are appended to the executor's spec list. A name that collides with a built-in tool is refused at startup. A call is a normal `ToolCalled` plus `Observation`. The budget check in the loop does not know the tool came from MCP.

`python -m conductor.mcp.demo_server` is a one-tool server (`ping` returns `pong`) so tests do not need a third-party binary.

The command is stored on the run header, without secrets, so resume starts the same server. The process is killed when the conductor process finishes.

## Consequences

- An MCP tool that is not idempotent has the same at-least-once window as a shell command. ADR 0003 still applies.
- HTTP and SSE transports are not implemented.
- The fake provider's built-in script does not call `ping`. A test script does. A real model will see `ping` in the tool list when the flag is set.

## Amendment (2026-12-05)

Conductor is now also an MCP server: `conductor mcp serve` offers `start_run`, `get_run`, `list_runs`, `cancel_run`, and `resume_run` over stdio, all through the API. It accepts both newline-delimited JSON (the MCP stdio transport) and the `Content-Length` framing this client speaks. See [docs/mcp-server.md](../mcp-server.md).
