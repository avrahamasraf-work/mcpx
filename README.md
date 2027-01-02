# MCPX — Remote MCP Gateway on GCP

MCPX is a self-hosted, HTTPS-protected Model Context Protocol (MCP) gateway running on a GCP Always Free `e2-micro` VM. Powered by `mcpx-gateway` — a custom Python gateway built on the official `mcp` Python SDK, Starlette, and Uvicorn (`python:3.13-slim` with `uv`/`uvx` and Node.js 22/`npx`) — it aggregates remote and local `uv`-based MCP servers behind automatic Let's Encrypt TLS over stateless **Streamable HTTP** and **direct REST** (`/<server>/<tool>`), with built-in **MCP skills** (`skills/`) and strictly separated **OAuth 2.1** (`MCP_OAUTH_PASSWORD`) vs static **Bearer header** (`MCP_BEARER_TOKEN`) credentials.

## Architecture

```text
  MCP Client (Gemini, Claude.ai, ChatGPT)   OR   CLI / curl / REST / MCP Inspector
                      │                                        │
                      │ OAuth 2.1 PKCE JWT                     │ Authorization: Bearer <MCP_BEARER_TOKEN>
                      └───────────────────┬────────────────────┘
                                          ▼
       Caddy (ports 80/443, Let's Encrypt TLS, forward_auth)
          │                                     │
          │ /.well-known/*, /oauth/*            │ /mcp, /<server>/mcp, /groups/<group>/mcp
          ▼                                     │ /<server>, /<server>/<tool>, /skills
   mcpx-oauth (:9100)                           ▼
   (OAuth 2.1 + PKCE + DCR)        mcpx-gateway (:9000, MCP + REST + skills/)
                                   ┌──────────┼──────────┬────────────┬──────────┬────────────┐
                                   ▼          ▼          ▼            ▼          ▼            ▼
                               context7    uv-time  gemini-sound  mcpx-logs  huji-slurm  telegram  socialdata
                             (remote HTTP)(uvx stdio)(uv stdio)   (uv stdio) (uv stdio)  (uv stdio)
                                                         │            │          │            │
                                                         └────────► /var/log/mcpx ◄───────────┘
                                                               (shared log volume)
```

### Endpoints

`mcpx-gateway` exposes three Streamable HTTP MCP modes plus direct REST endpoints behind Caddy:

| Mode | URL | Behavior |
| :--- | :--- | :--- |
| **Unified MCP** | `https://<MCP_SUBDOMAIN>/mcp` | All enabled servers combined with `<server>__<tool>` namespaced tools, prompts, and `skills__*` |
| **Per-server MCP** | `https://<MCP_SUBDOMAIN>/<server-name>/mcp` | Single upstream server with unprefixed tool names plus `get_skill` / `skill://<server>/SKILL.md` |
| **Group MCP** | `https://<MCP_SUBDOMAIN>/groups/<group-name>/mcp` | Curated `<server>__<tool>` allow-list defined in `infra/groups/<group-name>.json` (e.g., `ops`) with scoped skills |
| **REST Discovery** | `GET https://<MCP_SUBDOMAIN>/<server-name>` | Lists server health, tool names, descriptions, and JSON input schemas |
| **REST Tool Call** | `POST https://<MCP_SUBDOMAIN>/<server-name>/<tool_name>` | Calls a single tool directly with a JSON object body (empty body allowed) without MCP JSON-RPC |
| **REST Skills** | `GET /skills`, `POST /skills/list_skills`, `POST /skills/get_skill` | Lists or fetches repo-managed `skills/*/SKILL.md` guides over plain HTTP |

### Included MCP Servers

| Server | Type | Purpose & Key Tools |
| :--- | :--- | :--- |
| `context7` | Remote Streamable HTTP | Up-to-date library documentation (`resolve-library-id`, `query-docs`) |
| `uv-time` | `uvx` stdio | Current time & timezone conversion (`get_current_time`, `convert_time`) |
| `gemini-sound` | Local `uv` stdio | Gemini text-to-speech MP3 (default) / WAV audio generation (`gemini_generate_sound` with optional Google Drive upload & public link, `gemini_sound_list_voices`; default model `gemini-3.8-flash-tts`) |
| `mcpx-logs` | Local `uv` stdio | Gateway & server log inspection (`list_log_sources`, `get_logs`) |
| `telegram` | Local `uv` stdio | Read-only Telegram research: public channels via `t.me/s/`, plus joined chats when `TELEGRAM_*` MTProto credentials are set (12 tools) |
| `socialdata` | Remote Streamable HTTP (SocialData) | Read-only X (Twitter): search, profiles, timelines, threads, replies, followers (14 tools, billed per result from a prepaid balance) |
| `huji-slurm` | Local `uv` stdio | HUJI CS Slurm (`phoenix`) job submission & monitoring over persistent 2-hop SSH (`connect`, `connection_status`, `disconnect`, `set_job_env`, `submit_job`, `job_status`, `list_jobs`, `cancel_job`, `read_file`, `cluster_info`) |

---

## Controlling MCPX

### 1. Manage MCP Servers & Tool Groups

Each MCP server is defined in `infra/servers/<name>.json` and each tool group is defined in `infra/groups/<name>.json`.
Every file is the single source of truth for its entry—toggle `"enabled": true` or `"enabled": false` directly in the JSON file (defaults to `true` if omitted):

- **List enabled servers / groups:**
  ```bash
  bash scripts/mcp-servers.sh list
  bash scripts/mcp-servers.sh list-groups
  ```
- **Preview merged gateway config:**
  ```bash
  bash scripts/mcp-servers.sh build-config
  ```
- **Enable or disable a server or group:** set `"enabled": true` or `"enabled": false` in `infra/servers/<name>.json` or `infra/groups/<name>.json`, then redeploy.
- **Add a new server:**
  1. Create `infra/servers/<name>.json` with `"enabled": true` and its `mcpx-gateway` server definition under `"servers"` (remote `url` + `transportType`, or `uv`/`uvx` stdio `command` + `args`).
  2. If it is a repo-hosted Python server, place the script in `servers/<name>/server.py` (PEP 723 inline metadata) and invoke it via `uv run --script /servers/<name>/server.py`.
  3. Reference any required secrets via `${ENV_VAR}` in the JSON and set the real values as environment variables.
  4. Redeploy.
- **Add a new tool group:**
  1. Create `infra/groups/<group-name>.json` with `"enabled": true` mapping enabled server names to either `"*"` (all tools) or an explicit list of tool names:
     ```json
     {
       "groups": {
         "ops": {
           "enabled": true,
           "description": "Operations tools (current time and gateway/server logs)",
           "servers": {
             "uv-time": ["get_current_time"],
             "mcpx-logs": "*"
           }
         }
       }
     }
     ```
  2. Redeploy.

### 2. Built-in Skills (`skills/`)

MCPX includes a repo-managed `skills/` directory (`huji-slurm`, `gemini-sound`, `mcpx-logs`, `mcpx-rest`, `telegram`, `socialdata`) mounted read-only into `mcpx-gateway` at `/skills`:

- **Per-server MCP (`/<server>/mcp`):** servers with matching skills expose `get_skill` (optional `name` and `file` args), list `skill://<name>/SKILL.md` under `resources/list`, and advertise `get_skill` in `initialize` `instructions`.
- **Unified MCP (`/mcp`):** exposes `skills__list_skills` and `skills__get_skill` plus all `skill://<name>/SKILL.md` resources.
- **Group MCP (`/groups/<group>/mcp`):** scopes `skills__list_skills`, `skills__get_skill`, and `skill://` resources to servers enabled in that group.
- **Add a new skill:** create `skills/<skill-name>/SKILL.md` with YAML frontmatter (`name`, `description`, optional `server`) and any reference files inside `skills/<skill-name>/`, then redeploy (`--check-config` validates frontmatter automatically).

### 3. Manage Secrets (environment variables)

Never commit secrets to git. All settings and tokens are environment variables: set on the Claude Code cloud environment, or exported in your shell. The deploy needs `GCP_PROJECT_ID`, `DOMAIN` (or `MCP_SUBDOMAIN`) and, without your own `gcloud` login, `GCP_JSON`. Gateway and server tokens:

- `MCP_BEARER_TOKEN` — static Bearer token for `Authorization: Bearer <token>` headers on MCP and REST endpoints (rejected by the OAuth 2.1 consent screen).
- `MCP_OAUTH_PASSWORD` — required OAuth 2.1 consent screen password, strictly distinct from `MCP_BEARER_TOKEN` (rejected if sent as a raw `Authorization: Bearer` header).
- `MCP_OAUTH_SIGNING_KEY` — optional HS256 JWT signing key for OAuth access tokens (rotating invalidates previously minted OAuth JWTs).
- `MCP_OAUTH_CLIENT_ID`, `MCP_OAUTH_CLIENT_SECRET` — optional pre-registered static OAuth 2.1 client credentials.
- `GEMINI_TOKEN` — API key used by `gemini-sound`.
- `SOCIALDATA_TOKEN` — API key used by `socialdata` for SocialData (sent as a Bearer header by the gateway).
- `GOOGLE_DRIVE_CLIENT_ID`, `GOOGLE_DRIVE_CLIENT_SECRET`, `GOOGLE_DRIVE_REFRESH_TOKEN`, and optional `GOOGLE_DRIVE_FOLDER_ID` — OAuth 2.0 credentials used by `gemini-sound` when `save_to_drive=true`.
- `HUJI_LOGIN`, `HUJI_PASSWORD`, `HUJI_WORK_DIR` — HUJI CS cluster login, password, and Slurm lab work directory (`/cs/labs/<supervisor>/<login>`) used by `huji-slurm`. OTPs are never stored.
- Any additional tokens referenced via `${ENV_VAR}` by custom servers in `infra/servers/<name>.json`.

### HUJI Slurm (`huji-slurm`)

`huji-slurm` exposes the HUJI CS `phoenix` Slurm cluster over HTTPS at `https://<MCP_SUBDOMAIN>/huji-slurm/mcp` (and namespaced on `/mcp` or REST at `/huji-slurm/<tool>`). Because `bava.cs.huji.ac.il` requires a ~30s time-based OTP on SSH login, the server keeps one two-hop `asyncssh` connection (`bava.cs.huji.ac.il` → `phoenix-gw.cs.huji.ac.il`) in memory across tool calls and pins host keys on first contact in the `ssh-known-hosts` volume (`/var/lib/mcpx-ssh/known_hosts`):

1. Ask the user for a fresh 6-digit OTP and call `connect(otp)`. Failed login attempts are never retried automatically.
2. Optionally call `set_job_env(env)` right after `connect` to atomically store cluster-side secret environment variables in `$HOME/.config/huji-slurm/job.env` (`0700` dir, `0600` file, outside `$HUJI_WORK_DIR`, transmitted over SSH stdin so values never enter sbatch scripts, `ps`, or logs). `connection_status` and `submit_job` report `job_env` metadata (`names`, `count`, `set_at`, `set_in_current_connection`) without values, and the file persists across `disconnect`.
3. Submit and monitor jobs using `submit_job`, `job_status`, `list_jobs`, `cancel_job`, `read_file` (strictly confined inside `$HUJI_WORK_DIR`), and `cluster_info`.
4. **Debugging:** check `connection_status` (`pinned_hosts`, `last_auth_details`, `last_command`, `last_error`, `job_env`), read `huji-slurm` / `mcpx-gateway` logs via `mcpx-logs`, or invoke tools from the CLI via `scripts/mcp-call.py` (passing `{"otp":"..."}` or `{"env":...}` via `--stdin`).
5. **Connection lifetime:** the SSH connection is lost on mcpx redeploy, a gateway restart of the `huji-slurm` process, or an idle drop by HUJI. Running cluster jobs and `$HOME/.config/huji-slurm/job.env` are unaffected; recovery is one fresh OTP and `connect(otp)`.

### 4. Deploy to GCP

With the variables above set, and `gcloud` signed in:

```bash
bash scripts/mcp-servers.sh deploy
```

Without a `gcloud` login (cloud sessions, CI), `scripts/gcp-run.sh` signs in from `GCP_JSON`:

```bash
bash scripts/gcp-run.sh bash scripts/mcp-servers.sh deploy
```

The deploy writes the VM `.env` from your environment. It stops if that would remove a key the VM already has (`ALLOW_ENV_REMOVAL=1` removes it).

This merges `infra/config.json` with the active `infra/servers/<name>.json` and `infra/groups/<name>.json` definitions, uploads `infra/gateway/`, configs, `servers/`, and `skills/` to the VM, builds and restarts Docker Compose, and runs `scripts/e2e-test.py`.

To also run a live Gemini audio generation check during deployment:

```bash
E2E_EXTRA_ARGS="--call-gemini-sound" bash scripts/mcp-servers.sh deploy
```

### 5. Client-Side Observability (`scripts/inspect.sh`)

Inspect the live gateway directly from your terminal or browser:

- **Print every enabled server's tools and descriptions (CLI catalog):**
  ```bash
  bash scripts/inspect.sh --list
  ```
- **Launch Anthropic's interactive MCP Inspector web UI:**
  ```bash
  bash scripts/inspect.sh              # opens with all enabled servers
  bash scripts/inspect.sh gemini-sound   # opens focused on gemini-sound
  ```
  `scripts/inspect.sh` writes a `chmod 600` temporary config with Bearer auth, launches `@modelcontextprotocol/inspector`, and deletes the temporary file on exit.

### 6. View Logs

- **Via MCP (`mcpx-logs`):** from any connected MCP client or MCP Inspector, call:
  - `list_log_sources` — lists available log files under `/var/log/mcpx` (`mcpx-gateway`, `caddy`, `mcpx-oauth`, `mcpx-logs`, `gemini-sound`, etc.).
  - `get_logs(source, lines, search)` — tails and optionally filters recent log lines (gateway logs write to `/var/log/mcpx/mcpx-gateway.log`).
- **Via SSH (Docker Compose logs):**
  ```bash
  gcloud compute ssh antigravity@mcpx-gateway --tunnel-through-iap --zone=us-east1-b --project="$GCP_PROJECT_ID" \
    --command='cd ~/mcp-server && sudo docker compose logs --tail=100'
  ```

### 7. Connect via MCP or Direct REST

Choose whichever protocol fits your client:

- **Unified MCP (all enabled servers, `<server>__<tool>` namespaced):** `https://<MCP_SUBDOMAIN>/mcp`
- **Per-server MCP (original unprefixed tool names + `get_skill`):** `https://<MCP_SUBDOMAIN>/<server-name>/mcp` (for example, `https://mcpx.duckdns.org/uv-time/mcp`)
- **Group MCP (curated `<server>__<tool>` allow-list):** `https://<MCP_SUBDOMAIN>/groups/<group-name>/mcp` (for example, `https://mcpx.duckdns.org/groups/ops/mcp`)
- **Direct REST (`GET /<server>`, `POST /<server>/<tool>`, `/skills`):** call any tool with `curl` or any HTTP client without speaking MCP JSON-RPC.

#### Option A — OAuth 2.1 (Gemini Custom Connected Apps, Claude.ai, ChatGPT)
1. Paste `https://<MCP_SUBDOMAIN>/mcp`, `https://<MCP_SUBDOMAIN>/<server-name>/mcp`, or `https://<MCP_SUBDOMAIN>/groups/<group-name>/mcp` as the MCP Server URL.
2. Leave Client ID / Client Secret blank to use Dynamic Client Registration (RFC 7591), **or** enter the optional pre-registered `MCP_OAUTH_CLIENT_ID` and `MCP_OAUTH_CLIENT_SECRET` configured in `mcpx.mcps.env`.
3. When redirected to the MCPX consent screen, enter your `MCP_OAUTH_PASSWORD` (distinct from `MCP_BEARER_TOKEN`) and click **Authorize**.

#### Option B — Static Bearer Token (CLIs, IDEs, MCP Inspector, REST)
- **Header:** `Authorization: Bearer <MCP_BEARER_TOKEN>`

```json
{
  "mcpServers": {
    "mcpx-all": {
      "type": "streamable-http",
      "url": "https://mcpx.duckdns.org/mcp",
      "headers": {
        "Authorization": "Bearer <MCP_BEARER_TOKEN>"
      }
    },
    "mcpx-ops": {
      "type": "streamable-http",
      "url": "https://mcpx.duckdns.org/groups/ops/mcp",
      "headers": {
        "Authorization": "Bearer <MCP_BEARER_TOKEN>"
      }
    },
    "context7": {
      "type": "streamable-http",
      "url": "https://mcpx.duckdns.org/context7/mcp",
      "headers": {
        "Authorization": "Bearer <MCP_BEARER_TOKEN>"
      }
    }
  }
}
```

#### Option C — Direct REST API (`curl` / Webhooks / Scripts)

```bash
# Discover tools and JSON schemas on a server
curl -sS -H "Authorization: Bearer $MCP_BEARER_TOKEN" \
  "https://mcpx.duckdns.org/uv-time"

# Invoke any tool with JSON arguments (or empty body for no-arg tools)
curl -sS -X POST \
  -H "Authorization: Bearer $MCP_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"timezone":"UTC"}' \
  "https://mcpx.duckdns.org/uv-time/get_current_time"

# List or fetch MCPX usage skills over REST
curl -sS -H "Authorization: Bearer $MCP_BEARER_TOKEN" \
  "https://mcpx.duckdns.org/skills"
curl -sS -X POST \
  -H "Authorization: Bearer $MCP_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name":"huji-slurm"}' \
  "https://mcpx.duckdns.org/skills/get_skill"
```

---

## Standalone Modal MCP Server: Dust 3D (`modal/dust_3d/`)

`modal/dust_3d/` deploys a separate serverless **Dust 3D** MCP server on **Modal** (`Sandflow/dust-research-v1-9b`, CC BY-NC 4.0) that turns 1–4 images or a text description into an editable Sand3D Python program plus a downloadable GLB/OBJ/STL/USDA file:

- **Deploy:** `bash modal/dust_3d/deploy.sh` (loads `MODAL_TOKEN_ID` `ak-...`, `MODAL_TOKEN_SECRET` `as-...`, and optional `HF_TOKEN` from the environment, or from `ENV_FILE` if set; creates Modal Secrets `hf-token` and `dust-3d-signing`).
- **Live E2E verification:** `uvx --from modal --with httpx python modal/dust_3d/e2e_test.py` (verifies weight caching, Proxy Auth, `run_sand3d`, sandbox enforcement, `generate_3d` text + image, and daily cleanup).
- **Scale-to-zero & isolation:** `DustModel` runs offline on `L40S` (`min_containers=0`, `max_containers=1`, `scaledown_window=60`, zero secrets); `run_sand3d` executes untrusted code in an ephemeral `modal.Sandbox` with `block_network=True`, zero secrets, and vendored Apache-2.0 Sandflow policy/audit guards.
- **Client connection (Modal Proxy Auth):** pass either `Modal-Key: <MODAL_KEY>` + `Modal-Secret: <MODAL_SECRET>` headers or `Authorization: Bearer <MODAL_KEY>.<MODAL_SECRET>` (`wk-...` / `ws-...`) to the deployed `dust-3d-mcp` URL (`/mcp`). Download links (`glb_url`) are served from `dust-3d-files` with expiring HMAC-SHA256 signatures.
