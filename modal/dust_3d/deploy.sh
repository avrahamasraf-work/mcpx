#!/usr/bin/env bash
# Deploy script for the Modal Dust 3D MCP service (`modal/dust_3d/app.py`).
# Loads Modal/HF credentials from ENV_FILE (never printing secret values),
# ensures `hf-token` and `dust-3d-signing` Modal Secrets exist, deploys the app,
# and prints the deployed MCP and signed-file-download URLs.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
ENV_FILE="${ENV_FILE:-/home/avreymi/mcpx/env/mcpx.mcps.env}"
APP_NAME="${DUST_APP_NAME:-dust-3d}"
ENV_FLAG=()
if [ -n "${MODAL_ENVIRONMENT:-}" ]; then
  ENV_FLAG=(-e "${MODAL_ENVIRONMENT}")
fi

read_env_value() {
  local key="$1"
  local file="$2"
  python3 - "$key" "$file" <<'PY'
import re, sys
target, path = sys.argv[1], sys.argv[2]
val = ""
with open(path, encoding="utf-8") as handle:
    for raw in handle:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        m = re.match(r"^([A-Za-z0-9_-]+)\s*[:=]\s*(.*)$", line)
        if m and m.group(1) == target:
            v = m.group(2).strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            val = v
print(val, end="")
PY
}

if [ -f "${ENV_FILE}" ]; then
  if [ -z "${MODAL_TOKEN_ID:-}" ]; then
    MODAL_TOKEN_ID="$(read_env_value MODAL_TOKEN_ID "${ENV_FILE}")"
  fi
  if [ -z "${MODAL_TOKEN_SECRET:-}" ]; then
    MODAL_TOKEN_SECRET="$(read_env_value MODAL_TOKEN_SECRET "${ENV_FILE}")"
  fi
  if [ -z "${HF_TOKEN:-}" ]; then
    HF_TOKEN="$(read_env_value HF_TOKEN "${ENV_FILE}")"
  fi
  if [ -z "${DUST_SIGNING_SECRET:-}" ]; then
    DUST_SIGNING_SECRET="$(read_env_value DUST_SIGNING_SECRET "${ENV_FILE}")"
  fi
  if [ -z "${MODAL_KEY:-}" ]; then
    MODAL_KEY="$(read_env_value MODAL_KEY "${ENV_FILE}")"
  fi
  if [ -z "${MODAL_KEY:-}" ]; then
    MODAL_KEY="$(read_env_value Modal-Key "${ENV_FILE}")"
  fi
fi

if [ -z "${MODAL_TOKEN_ID:-}" ] || [ -z "${MODAL_TOKEN_SECRET:-}" ]; then
  echo "ERROR: MODAL_TOKEN_ID (ak-...) and MODAL_TOKEN_SECRET (as-...) are required." >&2
  echo "Add them to ${ENV_FILE} from Modal -> Settings -> API Tokens." >&2
  exit 1
fi

export MODAL_TOKEN_ID MODAL_TOKEN_SECRET

secret_exists() {
  local name="$1"
  local listing
  listing="$(uvx --from modal modal secret list "${ENV_FLAG[@]}" --json)"
  python3 -c "import json,sys; data=json.load(sys.stdin); sys.exit(0 if any((x.get('Name') or x.get('name'))=='${name}' for x in data) else 1)" <<<"${listing}"
}

if [ -n "${HF_TOKEN:-}" ]; then
  if secret_exists "hf-token"; then
    echo "==> Modal secret 'hf-token' already exists (keeping current value)."
  else
    echo "==> Creating Modal secret 'hf-token'..."
    uvx --from modal modal secret create "${ENV_FLAG[@]}" hf-token "HF_TOKEN=${HF_TOKEN}" >/dev/null
  fi
else
  if ! secret_exists "hf-token"; then
    echo "==> HF_TOKEN not set; creating empty placeholder Modal secret 'hf-token'..."
    uvx --from modal modal secret create "${ENV_FLAG[@]}" hf-token "HF_TOKEN=" >/dev/null
  fi
fi

if secret_exists "dust-3d-signing"; then
  echo "==> Modal secret 'dust-3d-signing' already exists (keeping current value)."
else
  echo "==> Creating Modal secret 'dust-3d-signing'..."
  if [ -z "${DUST_SIGNING_SECRET:-}" ]; then
    DUST_SIGNING_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
  fi
  uvx --from modal modal secret create "${ENV_FLAG[@]}" dust-3d-signing "DUST_SIGNING_SECRET=${DUST_SIGNING_SECRET}" >/dev/null
fi

echo "==> Building and publishing sandbox image '${APP_NAME}-sandbox'..."
(cd "${REPO_ROOT}" && uvx --from modal python -c "
import os, sys
import modal
sys.path.insert(0, 'modal')
from dust_3d.app import build_sandbox_image, SANDBOX_IMAGE_NAME
env_name = os.environ.get('MODAL_ENVIRONMENT') or None
img = build_sandbox_image()
img.build()
img.publish(SANDBOX_IMAGE_NAME, environment_name=env_name)
print(f'Published {SANDBOX_IMAGE_NAME}')
")

echo "==> Deploying Modal app '${APP_NAME}'..."
(cd "${REPO_ROOT}" && uvx --from modal modal deploy "${ENV_FLAG[@]}" modal/dust_3d/app.py)

if [ -n "${MODAL_KEY:-}" ]; then
  TARGET_ENV="${MODAL_ENVIRONMENT:-main}"
  echo "==> Ensuring proxy token is allowed on environment '${TARGET_ENV}'..."
  uvx --from modal modal workspace proxy-tokens allow "${MODAL_KEY}" "${TARGET_ENV}" >/dev/null 2>&1 || true
fi

echo "==> Deployed endpoint URLs:"
uvx --from modal python -c "
import modal, os
app_name = os.environ.get('DUST_APP_NAME', '${APP_NAME}')
env_name = os.environ.get('MODAL_ENVIRONMENT') or None
for fn_name in ('mcp_endpoint', 'files_endpoint'):
    fn = modal.Function.from_name(app_name, fn_name, environment_name=env_name)
    print(f'  {fn_name}: {fn.get_web_url()}')
"
