---
name: mcpx-rest
description: Call any MCPX server tool or fetch gateway skills directly over HTTPS REST without speaking MCP JSON-RPC.
---
# MCPX Direct REST API (`/<server>/<tool>`)

Use this skill when calling MCPX tools from shell scripts, curl, webhooks, or HTTP clients without an MCP JSON-RPC client.

## Authentication

Send your static Bearer token (or an OAuth 2.1 access JWT) in the `Authorization` header:

```text
Authorization: Bearer <MCP_BEARER_TOKEN>
```

Note: `MCP_OAUTH_PASSWORD` is only for the OAuth 2.1 browser consent screen and returns HTTP `401` if sent as a Bearer header.

## Endpoints

| Action | Method & Path | Body |
| :--- | :--- | :--- |
| List server tools & schemas | `GET /<server-name>` | None |
| Call a server tool | `POST /<server-name>/<tool_name>` | JSON object (or empty body `{}`) |
| List all skills & skill endpoints | `GET /skills` | None |
| List skills (REST tool) | `POST /skills/list_skills` | `{}` or empty body |
| Fetch a skill (`SKILL.md` or file) | `POST /skills/get_skill` | `{"name": "<skill>", "file": "..."}` |
| Fetch a server's own skill | `POST /<server-name>/get_skill` | `{}` or `{"file": "..."}` |

## Examples

```bash
# 1. Discover tools & schemas on uv-time
curl -sS -H "Authorization: Bearer $MCP_BEARER_TOKEN" \
  "https://$MCP_SUBDOMAIN/uv-time"

# 2. Call a tool with JSON arguments
curl -sS -X POST \
  -H "Authorization: Bearer $MCP_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"timezone":"UTC"}' \
  "https://$MCP_SUBDOMAIN/uv-time/get_current_time"

# 3. Call a no-argument tool with an empty body
curl -sS -X POST \
  -H "Authorization: Bearer $MCP_BEARER_TOKEN" \
  "https://$MCP_SUBDOMAIN/mcpx-logs/list_log_sources"

# 4. Fetch a skill over REST
curl -sS -X POST \
  -H "Authorization: Bearer $MCP_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name":"huji-slurm"}' \
  "https://$MCP_SUBDOMAIN/skills/get_skill"
```

## Response Format & Status Codes

- `200 OK`: `{"ok": true, "server": "<server>", "tool": "<tool>", "result": <parsed>, "content": [...]}`
- `400 Bad Request`: invalid JSON/arguments, invalid parameters, or upstream `isError: true` (`{"ok": false, "error": ..., "content": [...]}`)
- `401 Unauthorized`: missing or invalid Bearer/JWT token (with RFC 9728 `WWW-Authenticate`)
- `404 Not Found`: unknown server or unknown tool
- `405 Method Not Allowed`: wrong HTTP method (`Allow: GET` on `/<server>`, `Allow: POST` on `/<server>/<tool>`)
- `503 Service Unavailable`: upstream server is currently starting or unhealthy
- `504 Gateway Timeout`: upstream tool execution exceeded server timeout
