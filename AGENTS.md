# AGENTS.md — MCPX Remote MCP Gateway on GCP

This repository manages a remote, HTTPS-protected Model Context Protocol (MCP) gateway hosted on Google Cloud Platform (GCP).

## Architecture Overview

- **Cloud Provider & Project:** GCP (`GCP_PROJECT_ID` stored in private `mcpx.agent.env` inside Google Drive folder `mcpx/`; currently `mcpx-515813`).
- **Compute Tier:** GCP Always Free `e2-micro` VM (`us-east1` / `us-east1-b`, Ubuntu 24.04 LTS, 30 GB `pd-standard` boot disk, 2 GB `/swapfile`).
- **Networking & TLS:**
  - Regional static external IP attached to the VM.
  - Firewall allows inbound TCP `80`, TCP/UDP `443` (`http-server`, `https-server` tags), and SSH (`22`, `mcpx-ssh` tag scoped to `SSH_SOURCE_RANGES`, defaulting to IAP `35.235.240.0/20`).
  - Domain: `mcpx.duckdns.org` (DuckDNS `A` record pointing to the static IP).
  - Reverse Proxy & Auth: `caddy:2.11.9-alpine` provides automatic Let's Encrypt HTTPS, routes OAuth 2.1 endpoints (`/.well-known/*`, `/oauth/*`) to `mcpx-oauth:9100`, and guards all MCP/REST/health routes via `forward_auth` (`mcpx-oauth` accepts either static `MCP_BEARER_TOKEN` or OAuth 2.1 PKCE JWTs authorized with `MCP_OAUTH_PASSWORD` — strictly separate from `MCP_BEARER_TOKEN` — returning `401` with RFC 9728 `WWW-Authenticate: Bearer resource_metadata=...` otherwise).
- **MCP Gateway:** `mcpx-gateway` — custom Python MCP gateway built on the official `mcp` Python SDK, Starlette, and Uvicorn (`infra/gateway/`, `python:3.13-slim` image with `uv`/`uvx` and Node.js 22/`npx`) running on internal Docker network port `9000` (never exposed directly to the public internet).
- **Enabled Servers & Groups (static config):**
  - Servers (`infra/servers/<name>.json`, controlled by `"enabled": true|false`): `context7`, `uv-time`, `gemini-sound`, `mcpx-logs`, `huji-slurm`, `telegram`, `socialdata`.
  - Groups (`infra/groups/<name>.json`, controlled by `"enabled": true|false`): `ops`, `research`.
- **Transport & Endpoints (stateless `streamable-http` + direct REST):**
  - **Unified MCP:** `https://<MCP_SUBDOMAIN>/mcp` — aggregates all enabled servers with `<server>__<tool>` namespaced tools, prompts, and `skills__list_skills` / `skills__get_skill` + `skill://` resources.
  - **Per-server MCP:** `https://<MCP_SUBDOMAIN>/<server-name>/mcp` — exposes a single upstream server with original unprefixed tool names plus `get_skill` / `skill://<server>/SKILL.md` when a skill matches.
  - **Group MCP:** `https://<MCP_SUBDOMAIN>/groups/<group-name>/mcp` — exposes a curated `<server>__<tool>` allow-list defined in `infra/groups/<group-name>.json` (e.g., starter group `ops`) with group-scoped skills.
  - **Direct REST:** `GET https://<MCP_SUBDOMAIN>/<server-name>` (tool discovery), `POST https://<MCP_SUBDOMAIN>/<server-name>/<tool_name>` (direct JSON tool call), and `GET /skills`, `POST /skills/list_skills`, `POST /skills/get_skill`.
- **Built-in Skills (`skills/`):** Repo-managed `<skills_dir>/<name>/SKILL.md` usage guides (`huji-slurm`, `gemini-sound`, `mcpx-logs`, `mcpx-rest`, `dust-3d`, `telegram`, `socialdata`) mounted read-only into `mcpx-gateway` at `/skills`.
- **Observability:** Each gateway service writes to its own log file under `/var/log/mcpx/` (`caddy.log`, `mcpx-gateway.log`, `mcpx-oauth.log`), and each repo-hosted local server writes to its own separate rotating file under `/var/log/mcpx/servers/<server-name>.log`; all are queryable over MCP via `mcpx-logs` (`list_log_sources`, `get_logs`), and client-side inspection uses `scripts/inspect.sh` (`--list` or Anthropic's MCP Inspector web UI).

## Repository Layout

- `README.md` — Human-oriented overview, architecture flow, server/group/skill management, REST API, observability, and client connection guide.
- `.agents/environment.json`, `.agents/setup.sh` — Cloud agent session bootstrap (installs `gcloud`, `dig`, `nslookup`, `jq`, `openssl`, `pyyaml`).
- `.agents/skills/` — Repo-local agent skills:
  - `coding-principles` — Clarity, 3-4 line file-context headers, uniform naming, live execution, no backward-compatibility cruft.
  - `testing` — Integration, CLI, and E2E testing over trivial unit tests.
  - `grow-autonomy` — Improving agent instructions and system structure from root causes.
  - `audit-agent-context` — Read-only audit of repo instructions, skills, and context quality (manual invocation).
- `skills/` — Repo-managed MCPX usage skills (`<name>/SKILL.md` for `huji-slurm`, `gemini-sound`, `mcpx-logs`, `mcpx-rest`, `telegram`, `socialdata`) mounted `:ro` into `mcpx-gateway` at `/skills`.
- `infra/docker-compose.yml` — Runs `mcpx-gateway` (built from `./gateway`, internal `:9000`) + `mcpx-oauth` (internal `:9100`) + `caddy` (ports `80`/`443`) with pinned image versions, memory limits, log rotation, `no-new-privileges`, shared `/var/log/mcpx` volume, and persistent `oauth-data`, `uv-cache`, `npm-cache`, `ssh-known-hosts`, and Caddy TLS volumes.
- `infra/Caddyfile` — Automatic HTTPS + `mcpx-oauth` `forward_auth` guard + OAuth 2.1 public route forwarding + streaming reverse proxy (`flush_interval -1`) to `mcpx-gateway:9000`.
- `infra/config.json` — Base `mcpx-gateway` configuration (`gateway` settings including `authTokens` and `skillsDir`, plus empty `servers` and `groups` merged at build/deploy time).
- `infra/gateway/` — Custom Python MCP gateway (`Dockerfile` based on `python:3.13-slim-bookworm` + `uv`/`uvx` + Node.js 22/`npx`, `pyproject.toml`, and `mcpx_gateway/` package: `app.py`, `config.py`, `main.py`, `rest.py`, `router.py`, `skills.py`, `upstream.py`).
- `infra/oauth/server.py` — Pure-stdlib Python OAuth 2.1 Authorization Server (RFC 9728, RFC 8414, RFC 7591 DCR, static Client ID/Secret, PKCE `S256`, refresh-token rotation, RFC 7009 revocation) and Caddy `forward_auth` verifier enforcing separation between `MCP_BEARER_TOKEN` and `MCP_OAUTH_PASSWORD`.
- `infra/servers/<name>.json` — Per-server `mcpx-gateway` definitions under `"servers"` (`context7.json`, `uv-time.json`, `gemini-sound.json`, `mcpx-logs.json`, `huji-slurm.json`, `telegram.json`, `socialdata.json`).
- `infra/groups/<name>.json` — Per-group tool allow-list definitions under `"groups"` (`ops.json`, `research.json`), mapping each group name to `description` and `servers` (`{ "<server>": "*" | ["<tool>", ...] }`).
- `infra/.env.example` — Non-secret environment variable template.
- `servers/mcp-code-standards.md` — Coding, async, `ToolError`, logging, and secret-hygiene standard for all repo-hosted MCP servers under `servers/`.
- `servers/gemini-sound/` — Self-contained Python `uv` MCP server for Gemini text-to-speech (`gemini_generate_sound` returning MP3 (default) or WAV `AudioContent` with optional Google Drive upload & public link sharing, default model `gemini-3.8-flash-tts`, and `gemini_sound_list_voices`).
- `servers/mcpx-logs/` — Self-contained Python `uv` MCP server exposing `list_log_sources` and `get_logs(source, lines, search)` over `/var/log/mcpx`.
- `servers/telegram/` — Read-only Python `uv` MCP server for Telegram research (12 tools; anonymous `t.me/s/` reading, plus MTProto when `TELEGRAM_*` credentials are set), with its cache in the `telegram-data` volume.
- `servers/huji-slurm/` — Self-contained Python `uv` MCP server for HUJI CS Slurm (`phoenix`) over persistent two-hop SSH (`bava.cs.huji.ac.il` OTP → `phoenix-gw.cs.huji.ac.il` password), with TOFU host-key pinning, atomic cluster-side secret job env (`$HOME/.config/huji-slurm/job.env`), and 10 tools (`connect`, `connection_status`, `disconnect`, `set_job_env`, `submit_job`, `job_status`, `list_jobs`, `cancel_job`, `read_file`, `cluster_info`).
- `modal/dust_3d/` — Standalone Modal cloud MCP server for Sandflow's Dust 3D model (`app.py`, `prompt.py`, `signing.py`, vendored Apache-2.0 `execute/`, `deploy.sh`, `e2e_test.py`) with offline scale-to-zero vLLM inference, networkless secretless Sand3D sandbox execution, HMAC-signed expiring downloads, daily retention cleanup, and Modal Proxy Auth (`Modal-Key`/`Modal-Secret` or `Authorization: Bearer <wk>.<ws>`).
- `scripts/provision-gcp.sh` — Idempotently enables Compute Engine API, reserves static IP, sets firewall rules, and creates the VM.
- `scripts/mcp-servers.sh` — Config builder and deployment entrypoint (`list`, `list-groups`, `build-config`, `start`/`deploy`); discovers enabled entries from `infra/servers/*.json` and `infra/groups/*.json` via each file's `"enabled"` flag, merges them with `infra/config.json`, validates group server references, and invokes `scripts/deploy-vm.sh` with `MCPS_ENV_FILE`.
- `scripts/deploy-vm.sh` — Verifies DNS, configures 2 GB `/swapfile` + Docker, uploads `infra/gateway/`, `infra/oauth/`, configs, `servers/`, `skills/`, and `.env`, validates `config.json` + `skills/`, builds and starts Docker Compose, verifies `uv`/`uvx`, checks HTTPS auth (`401` vs `200`), and runs `scripts/e2e-test.py`.
- `scripts/inspect.sh` — Client-side observability tool: `--list` prints tools/descriptions across all enabled servers, and default mode launches Anthropic's interactive MCP Inspector web UI with temporary `chmod 600` config.
- `scripts/mcp-call.py` — Stdlib-only Streamable HTTP CLI caller for invoking any MCP tool during debugging (`--stdin` keeps OTPs and secrets out of shell history/`argv`).
- `scripts/e2e-test.py` — Live E2E integration test & latency profiler against `https://<MCP_SUBDOMAIN>` (auth & token-separation checks, OAuth 2.1 flow + static client check, `/_healthz` & `/_readyz`, real MCP `initialize`/`tools/list`/`tools/call` + `skills` tools/resources across `/mcp`, `/<server>/mcp`, and `/groups/<name>/mcp`, direct REST `GET /<server>` + `POST /<server>/<tool>` + `/skills`, and p50/p95 latency budgets).

## Security & Secret Hygiene Rules

1. **Never commit secrets to git.** No Bearer tokens, API keys (`GEMINI_API_KEY`, `GEMINI_TOKEN`, etc.), `.env` / `*.env` files, or GCP Service Account JSON keys (`mcpx-agent-key.json`, `gcp-sa*.json`, etc.) may ever be committed or pushed.
2. **Private config & credentials live in Google Drive folder `mcpx/` (`1E0Ml9EUgTNMEZDWNqxmMXoX_VM5A6mL0`).** The folder stores three files:
   - `mcpx.agent.env` — GCP/agent infrastructure settings (`GCP_PROJECT_ID`, `DOMAIN`, `SERVICE_ACCOUNT_MAIN`).
   - `mcpx.mcps.env` — All MCP gateway, OAuth 2.1, & server secrets (`MCP_BEARER_TOKEN`, `MCP_OAUTH_PASSWORD`, `MCP_OAUTH_SIGNING_KEY`, `MCP_OAUTH_CLIENT_ID`, `MCP_OAUTH_CLIENT_SECRET`, `GEMINI_TOKEN`, `SOCIALDATA_TOKEN`, etc.).
   - `mcpx-agent-key.json` — GCP service account JSON key.
   Always download them into an isolated `chmod 700` temporary directory with `chmod 600` file permissions (never inside the git repo), and delete the temporary directory (`rm -rf`) immediately after provisioning/deployment completes.
3. **Never expose gateway or admin ports publicly.** Only Caddy binds host ports `80` and `443`. `mcpx-gateway` port `9000` (including its unauthenticated `/_healthz` and `/_readyz` endpoints) MUST stay internal to the Docker bridge network behind Caddy's `forward_auth` guard.
4. **Defense in depth & token separation:** Both `Caddyfile` (`mcpx-oauth` `forward_auth`) and `mcpx-gateway` (`gateway.authTokens`) enforce `MCP_BEARER_TOKEN`, while `mcpx-oauth` requires `MCP_OAUTH_PASSWORD` to be explicitly set and distinct from `MCP_BEARER_TOKEN`.

## Agent Workflow & Runbook

### 1. Prepare Cloud Environment & Fetch Credentials from Drive `mcpx/`
```bash
bash .agents/setup.sh
export PATH="$HOME/google-cloud-sdk/bin:$PATH"

# List Drive folder mcpx/ (1E0Ml9EUgTNMEZDWNqxmMXoX_VM5A6mL0) to confirm file IDs
gdrive readonly ls 1E0Ml9EUgTNMEZDWNqxmMXoX_VM5A6mL0

# Create a restricted temporary directory for secrets (NEVER inside the git repo)
WORK_TMP="$(mktemp -d /tmp/mcpx-secrets.XXXXXX)"
chmod 700 "$WORK_TMP"
export CLOUDSDK_CONFIG="$WORK_TMP/gcloud_cfg"

# Download mcpx-agent-key.json, mcpx.agent.env, and mcpx.mcps.env with strict permissions
gdrive readonly download <MCPX_AGENT_KEY_FILE_ID> --out "$WORK_TMP/mcpx-agent-key.json"
gdrive readonly download <MCPX_AGENT_ENV_FILE_ID> --out "$WORK_TMP/mcpx.agent.env"
gdrive readonly download <MCPX_MCPS_ENV_FILE_ID> --out "$WORK_TMP/mcpx.mcps.env"
chmod 600 "$WORK_TMP/mcpx-agent-key.json" "$WORK_TMP/mcpx.agent.env" "$WORK_TMP/mcpx.mcps.env"
```

### 2. Authenticate `gcloud` & Load Runtime Variables
```bash
gcloud auth activate-service-account --key-file="$WORK_TMP/mcpx-agent-key.json"
set -a && source "$WORK_TMP/mcpx.agent.env" && source "$WORK_TMP/mcpx.mcps.env" && set +a
```
*(Note: scripts accept either `MCP_SUBDOMAIN` or `DOMAIN` from `mcpx.agent.env`, falling back to `DOMAIN` when `MCP_SUBDOMAIN` is unset, and pass MCP server tokens from `mcpx.mcps.env` via `MCPS_ENV_FILE`.)*

*(Deploy scripts SSH as `VM_SSH_USER` (default `antigravity`, the owner of `~/mcp-server` on the VM) through the IAP tunnel (`USE_IAP_SSH=1`). In a cloud session, first `unset CLOUDSDK_AUTH_ACCESS_TOKEN`, which would override the activated service account, and set `SSH_KEY_EXPIRE_AFTER=1h` so the throwaway SSH key does not stay in project metadata.)*

### 3. Provision GCP Infrastructure
```bash
bash scripts/provision-gcp.sh
```
Pause after this step if DNS is not yet pointed: update the `A` record for `${MCP_SUBDOMAIN:-${DOMAIN:-mcpx.duckdns.org}}` to the printed Static External IP and confirm with `dig +short A "${MCP_SUBDOMAIN:-${DOMAIN:-mcpx.duckdns.org}}" @1.1.1.1`.

### 4. Deploy & Verify Gateway on VM
```bash
MCPS_ENV_FILE="$WORK_TMP/mcpx.mcps.env" bash scripts/mcp-servers.sh deploy
```
To also run a live `gemini_generate_sound` MP3 verification during E2E checks:
```bash
MCPS_ENV_FILE="$WORK_TMP/mcpx.mcps.env" E2E_EXTRA_ARGS="--call-gemini-sound" bash scripts/mcp-servers.sh deploy
```

Inspect live tools from the CLI after deployment:
```bash
AGENT_ENV_FILE="$WORK_TMP/mcpx.agent.env" MCPS_ENV_FILE="$WORK_TMP/mcpx.mcps.env" \
  bash scripts/inspect.sh --list
```

Always delete temporary secret files immediately after finishing:
```bash
rm -rf "$WORK_TMP"
```

### 5. Adding New MCP Servers, Tool Groups & Skills
- **Per-server config:** create `infra/servers/<name>.json` with `"enabled": true` and the `mcpx-gateway` server definition under `"servers"` (`url` + `transportType` for remote servers, or `command: "uv"` / `"uvx"` + `args` for stdio servers). Toggle `"enabled": false` in the same file to disable it.
- **Repo-hosted `uv` servers:** follow `servers/mcp-code-standards.md`; place scripts in `servers/<name>/server.py` using PEP 723 inline script metadata and run via `uv run --script /servers/<name>/server.py` so `/servers` stays mounted `:ro` and dependencies cache in `uv-cache`.
- **Tool groups:** create `infra/groups/<group-name>.json` with `"groups": { "<group-name>": { "enabled": true, "description": "...", "servers": { "<server>": "*" | ["<tool>", ...] } } }`. Toggle `"enabled": false` in the same file to disable it.
- **Skills:** create `skills/<skill-name>/SKILL.md` with YAML frontmatter (`name`, `description`, optional `server`) and any bundled reference files inside `skills/<skill-name>/`, then redeploy (`--check-config` validates frontmatter automatically).
- **Secrets:** reference secrets via `${ENV_VAR}` in `infra/servers/<name>.json` (`mcpx-gateway` expands env vars from the container environment) and store real values only in `mcpx.mcps.env` inside Drive folder `mcpx/` and `~/mcp-server/.env` (`chmod 600`) on the VM.

### 6. Testing & Profiling Policy (E2E / Integration Only — No Unit Tests)
This repository intentionally uses **only E2E and integration tests** (no unit tests or mocked tests — see `.agents/skills/testing/SKILL.md`).

- **Static config & script checks:**
  - `python3 -c "import yaml; yaml.safe_load(open('infra/docker-compose.yml'))"`
  - `jq empty .agents/environment.json infra/config.json infra/servers/*.json infra/groups/*.json`
  - `python3 -m py_compile infra/gateway/mcpx_gateway/*.py infra/oauth/server.py servers/*/*.py scripts/e2e-test.py scripts/mcp-call.py`
  - `bash -n .agents/setup.sh scripts/provision-gcp.sh scripts/mcp-servers.sh scripts/deploy-vm.sh scripts/inspect.sh`
- **Live E2E integration tests & latency profiling:**
  ```bash
  python3 scripts/e2e-test.py --iterations 5
  ```
  *(Auto-detects enabled servers from `scripts/mcp-servers.sh list`; supports `--servers`, `--skip-servers`, and `--call-gemini-sound`.)*
  Verifies:
  1. Unauthenticated, invalid-token, and cross-token (`MCP_OAUTH_PASSWORD` as Bearer / `MCP_BEARER_TOKEN` on OAuth consent) requests return `401` on `/_healthz`, MCP, and REST endpoints.
  2. Authorized `/_healthz` and `/_readyz` return `200` with zero unhealthy servers.
  3. Full MCP Streamable HTTP handshake (`initialize` → `tools/list` → `tools/call` + `resources/list` → `resources/read`) across unified (`/mcp`), per-server (`/<server>/mcp`), and group (`/groups/<name>/mcp`) endpoints on all enabled servers plus built-in `skills` tools/resources.
  4. Direct REST discovery (`GET /<server>`, `GET /skills`), tool calls (`POST /<server>/<tool>`, `POST /skills/*`), error contracts (`400`/`404`/`405`), and secret-hygiene checks.
  5. Multi-iteration latency profile (`min` / `p50` / `avg` / `p95` / `max` in ms) for MCP and REST calls against configurable p95 latency budgets.

### 7. Connecting to & Debugging `huji-slurm`
1. **Connecting to HUJI (`phoenix`):**
   - Check `connection_status` first (`login_configured`, `password_configured`, `work_dir`, `pinned_hosts`, `last_auth_details`, `last_error`).
   - Never ask for an OTP before a deploy completes (OTPs expire in ~30 s and any gateway restart drops the session). Once deployed and ready, ask the user for a fresh 6-digit OTP and call `connect(otp)` immediately via MCP or `printf '{"otp":"..."}' | AGENT_ENV_FILE=... MCPS_ENV_FILE=... python3 scripts/mcp-call.py huji-slurm connect --stdin`.
   - **Never retry a failed login:** inspect `stage` (`tcp` / `host_key` / `otp` / `password`) and `auth_details` (`auth_methods_attempted`, `kbdint_challenges`, `auth_banners`), fix the root cause, and ask the user for a new OTP.
2. **Debugging SSH, gateway, or server issues:**
   - Call `connection_status` for `last_auth_details`, `last_command`, `last_error`, and `pinned_hosts`.
   - Inspect live logs over MCP via `mcpx-logs` (`get_logs(source="huji-slurm", lines=100)` and `get_logs(source="mcpx-gateway", lines=100, search="huji-slurm")`) or via `scripts/mcp-call.py mcpx-logs get_logs '{"source":"huji-slurm","lines":100}'`.
   - Confirm `bava.cs.huji.ac.il:22` returns an SSH banner from both the VM and `sudo docker exec mcpx-gateway`; on `host_key` errors, inspect `/var/lib/mcpx-ssh/known_hosts` inside `mcpx-gateway`.
3. **Debugging Slurm jobs:**
   - Use `cluster_info` (`slimits`, `nquota`, `sinfo -o '%P %l %G'`), `list_jobs`, `job_status(job_ids)`, and `read_file(path, tail_lines=100)` for logs under `$HUJI_WORK_DIR`.
   - HUJI rejects plain `--gres=gpu:1`; always specify GPU type or group (`--gres=gpu:l40s:1` or `--gres=gg:g0:1`), and use `--killable --requeue` for quota-free killable jobs.
