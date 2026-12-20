# ADR 0006: Support both the MCP Python SDK 1.x (`FastMCP`) and 2.x (`MCPServer`)

## Context
SPECS.md requires `mcp>=1.2.0`. The resolver installs mcp 2.x, where `mcp.server.fastmcp.FastMCP`
was renamed to `mcp.server.mcpserver.MCPServer`.

## Decision
`mcp_server.py` imports `MCPServer` and falls back to `FastMCP`; tool functions are plain typed
Python functions registered on whichever class is available. Tests run against the installed SDK.

## Consequences
Only the installed major version is exercised by the test suite; the fallback path is a thin import.
