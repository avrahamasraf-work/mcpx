---
name: mcpx-logs
description: Inspect redacted MCPX gateway, Caddy, OAuth 2.1, and per-server log files for debugging live deployments and tool failures.
server: mcpx-logs
---
# MCPX Logs (`mcpx-logs`)

Use this skill to inspect gateway and MCP server logs under `/var/log/mcpx`.

## Tools

- `list_log_sources()` — lists available gateway logs (`mcpx-gateway`, `caddy`, `mcpx-oauth`) and per-server logs (`/var/log/mcpx/servers/<name>.log`) with `exists`, `size_bytes`, and `modified_at` metadata.
- `get_logs(source, lines=100, search=None)`:
  - `source`: `mcpx-gateway`, `caddy`, `mcpx-oauth`, or an MCP server name (e.g. `huji-slurm`, `gemini-sound`, `twitterapi`, `mcpx-logs`). If a server has no dedicated file (such as `uv-time` or `context7`), it automatically filters `mcpx-gateway.log` for that server name.
  - `lines`: trailing lines to return (clamped to `1..1000`, default `100`).
  - `search`: optional case-insensitive substring filter.

## Debugging Workflow & Redaction

1. Run `list_log_sources()` to see active sources and recent modification times.
2. Tail the failing server directly: `get_logs(source="<server>", lines=100)`.
3. Correlate with gateway supervision/routing: `get_logs(source="mcpx-gateway", lines=100, search="<server>")`.
4. Check `mcpx-oauth` or `caddy` for HTTP 401/404/TLS issues.
5. Secrets (Bearer/Basic headers, JWTs, API keys, passwords, OTPs) are redacted before `search` filtering runs so `search` cannot leak sensitive values.
