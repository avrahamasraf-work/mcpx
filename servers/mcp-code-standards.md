# MCP Server Code Standards

Coding and architecture standard for all repo-hosted MCP servers under `servers/`.
Fits into MCPX alongside [AGENTS.md](../AGENTS.md) and `.agents/skills/coding-principles`
so every `<name>` server behaves uniformly behind `mcpx-gateway` over stdio and HTTPS.

---

## 1. Core Principles (Coding Principles & Minimalism)

- **Clarity for an outsider:** Structure, file layout, and names must tell the reader immediately what the server does. Do not write clever or tricky code when boring, explicit Python works.
- **3–4 line file-context header:** Start every `servers/<name>/server.py` (immediately after the PEP 723 metadata block) with a 3–4 line module docstring explaining how the file fits into MCPX (`uv run --script`, gateway endpoint, auth/env inputs, and log path).
- **One concept, one name:** Keep the exact `<name>` uniform across `servers/<name>/server.py`, `infra/servers/<name>.json`, `SERVER_NAME`, `<MCPX_LOG_DIR>/servers/<name>.log`, and `run_<name>_e2e` in `scripts/e2e-test.py`.
- **Reuse & minimalism ladder:** Before writing custom code, check if stdlib, an existing pattern in `servers/`, or an already-used dependency (`mcp>=2.0.0`, `httpx`) already solves it. No speculative abstractions, no unused flags, and no backward-compatibility shims—provide one clear, direct way to use each tool.
- **Gentle edits & explicit ceilings:** Modify only what is needed when updating a server. If you deliberately cut a corner with a known ceiling (e.g., an in-memory lock or output cap), mark it with a `# ponytail:` comment naming the ceiling and upgrade path.

## 2. Packaging, Config & Runtime Contract

- **Self-contained PEP 723 script:** Every `servers/<name>/server.py` declares inline script metadata:
  ```python
  # /// script
  # requires-python = ">=3.11"
  # dependencies = [
  #   "mcp>=2.0.0",
  # ]
  # ///
  ```
- **Static server config:** Define `infra/servers/<name>.json` with `"enabled": true|false`, `"command": "uv"`, `"args": ["run", "--script", "/servers/<name>/server.py"]`, explicit `"timeout"` (seconds), `"MCPX_LOG_DIR": "/var/log/mcpx"`, and `${ENV_VAR}` placeholders for any secrets or configuration.
- **Read-only code mount:** `mcpx-gateway` mounts `servers/` as `:ro`. Never write state or caches into `/servers/<name>/`; mount a dedicated named volume in `infra/docker-compose.yml` if persistence across container restarts is required.

## 3. Async Execution & Gateway Liveness

- `mcpx-gateway` runs each stdio server as a long-lived child process and sends periodic MCP `ping` requests. Blocking the asyncio event loop causes missed pings, gateway restarts, and loss of in-memory state.
- Declare I/O-bound tools as `async def` and use async libraries (`httpx.AsyncClient`, `asyncssh`). Offload unavoidable synchronous SDK calls (e.g., OAuth token refresh) with `asyncio.to_thread`.
- Always pass explicit network and command timeouts so hung upstream calls cannot wedge the server.

## 4. Error Handling (`mcp>=2.0.0`)

- **Always raise `ToolError` for anticipated failures:** Import `from mcp.server.mcpserver.exceptions import ToolError`. Under `mcp>=2.0.0`, plain `ValueError` or `RuntimeError` raised from a tool is masked as a generic `"Error executing tool <name>"`, hiding the reason from clients.
- Raise `ToolError` with clear, actionable messages (and zero secrets) for missing env configuration, invalid parameters, disconnected sessions, timeouts, and upstream HTTP/CLI errors.
- Catch unexpected external SDK exceptions at the tool boundary, log them server-side, and raise a sanitized `ToolError`.

## 5. Logging, Secrets & Trust Boundaries

- **Uniform logging:** Write to both `stderr` and a rotating file at `<MCPX_LOG_DIR>/servers/<name>.log` (5 MiB max × 3 backups, `propagate = False`). Quiet noisy third-party library loggers (`logging.WARNING`) so internal traces never flood or leak sensitive data.
- **Zero secret leaks:** Never commit secrets or write passwords, API keys, bearer tokens, or OTPs into logs, tool return values, or error strings. Scrub secrets before logging or raising `ToolError`.
- **Log redaction registration:** Whenever adding a new secret environment variable, add its exact lowercase name to `SECRET_KEYS` in `servers/mcpx-logs/server.py` (regex `\b` boundaries do not split on `_`, so prefixed names like `GOOGLE_DRIVE_CLIENT_SECRET` are not matched by `client_secret`) and add a commented placeholder in `infra/.env.example`.
- **Validate trust boundaries:** Validate and clamp inputs (`path`, `max_bytes`, IDs, query lengths) at tool entry. When reading remote or local files within a root directory, resolve symlinks first (`realpath -e`) before checking containment.

## 6. Verification Policy (No Trivial Unit Tests)

- Do not add `pytest`/`unittest` files with trivial unit tests or mocks (see `.agents/skills/testing/SKILL.md`).
- **Run directly while building:** Verify new tools and edge cases by running `uv run --script servers/<name>/server.py` over real `mcp.client.stdio` and executing parsers/helpers against realistic data.
- **E2E coverage:** Add `run_<name>_e2e` and unified `/mcp` assertions in `scripts/e2e-test.py`, then verify live HTTPS behavior after deployment.

## 7. New-Server Checklist

1. `servers/<name>/server.py` — PEP 723 metadata, 3–4 line header, `MCPServer(SERVER_NAME)`, rotating log + `stderr`, async tools, `ToolError`, boundary validation.
2. `infra/servers/<name>.json` — `"enabled": true`, `uv run --script`, `${ENV_VAR}` references, `"MCPX_LOG_DIR": "/var/log/mcpx"`, `"timeout"`.
3. `infra/docker-compose.yml` — named volume only if the server persists non-`/var/log/mcpx` state.
4. `servers/mcpx-logs/server.py` — add any new secret env var names to `SECRET_KEYS`.
5. `infra/.env.example` — add non-secret commented env placeholders (real values live only in environment variables, never in git).
6. `scripts/e2e-test.py` — add `DEFAULT_SERVERS`, `run_<name>_e2e`, unified `/mcp` expectations, and `main()` dispatch.
7. `README.md` & `AGENTS.md` — add the server to the architecture/table and secret docs.
