# Conductor as an MCP server

`conductor mcp serve` is a stdio MCP server. An MCP client (Claude Desktop, Cursor, or any other) can start, watch, cancel, and resume Conductor runs as tools. Every tool goes through the API at `CONDUCTOR_API_URL`, so the API and at least one worker must be running:

```zsh
docker compose up -d --wait
docker compose --profile api up -d --wait
uv run conductor worker --id w1 --concurrency 2
```

## Tools

| Tool | Input | Output |
| --- | --- | --- |
| `start_run` | `task`; optional `model` (`PROVIDER:MODEL`, default `fake:fake-model`), `max_steps`, `max_dollars`, `sandbox`, `base_url`, `price_in`, `price_out` | `run_id`, `status`, `job_state` |
| `get_run` | `run_id` | `status`, `job_state`, `attempts`, `answer`, `error`, `events`, `cost_usd` |
| `list_runs` | optional `limit` | `runs` |
| `cancel_run` | `run_id` | `status`, `job_state` |
| `resume_run` | `run_id` | `job_state`, `requeued` |

The JSON Schemas are in `schemas/mcp/`. The server validates every input before calling the API and every output before returning it. `start_run` uses the free fake provider unless you name a model. A model without a known price needs `price_in` and `price_out`, the same rule as `conductor run` (ADR 0012). Tool arguments never carry API keys: the worker reads its own keys from its environment.

## Claude Desktop

Edit `claude_desktop_config.json`. On macOS it is `~/Library/Application Support/Claude/claude_desktop_config.json`. Replace `CONDUCTOR_REPO` with the absolute path to your checkout and `UV_PATH` with the output of `which uv`:

```json
{
  "mcpServers": {
    "conductor": {
      "command": "UV_PATH",
      "args": ["run", "--directory", "CONDUCTOR_REPO", "conductor", "mcp", "serve"],
      "env": {
        "CONDUCTOR_API_URL": "http://127.0.0.1:8787"
      }
    }
  }
}
```

Restart Claude Desktop. The five tools appear under the `conductor` server.

## Cursor

Add the same entry to `.cursor/mcp.json` in a project, or `~/.cursor/mcp.json` for every project:

```json
{
  "mcpServers": {
    "conductor": {
      "command": "UV_PATH",
      "args": ["run", "--directory", "CONDUCTOR_REPO", "conductor", "mcp", "serve"],
      "env": {
        "CONDUCTOR_API_URL": "http://127.0.0.1:8787"
      }
    }
  }
}
```

## Check it from a terminal

This sends `initialize` and `tools/list` as newline-delimited JSON, the way an MCP client does, and prints the replies:

```zsh
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{}}}' '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' | uv run conductor mcp serve
```

## Notes

- Transport is stdio only. The server reads newline-delimited JSON (what MCP clients send) and also `Content-Length` framing (what Conductor's own MCP client sends). It replies in whichever framing it received first.
- Only protocol messages go to stdout. Diagnostics go to stderr.
- The API has no authentication and listens on localhost (ADR 0011). Anyone who can run the MCP server on your machine can start runs.
