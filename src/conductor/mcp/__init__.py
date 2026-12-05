"""MCP, both ways.

Client: `--mcp` starts a stdio MCP server and its tools join the executor
(ADR 0008). Server: `conductor mcp serve` offers runs as tools to an MCP
client such as Claude Desktop or Cursor, through the API (docs/mcp-server.md).
"""
