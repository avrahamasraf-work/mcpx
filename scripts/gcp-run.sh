#!/usr/bin/env bash
# Runs a command with gcloud signed in from the GCP_JSON environment variable, for cloud
# sessions and CI that have no gcloud login of their own. The key and gcloud config live in
# a private temporary directory, removed on exit along with any SSH key created here.
# Usage: bash scripts/gcp-run.sh bash scripts/mcp-servers.sh deploy
set -euo pipefail

export PATH="$HOME/google-cloud-sdk/bin:$PATH"
export CLOUDSDK_CORE_DISABLE_PROMPTS=1

: "${GCP_JSON:?Set GCP_JSON to the GCP service account key (JSON)}"
if [ "$#" -eq 0 ]; then
  echo "Usage: bash scripts/gcp-run.sh <command> [args...]" >&2
  exit 2
fi

WORK_DIR="$(mktemp -d /tmp/mcpx-gcp.XXXXXX)"
SSH_KEY="${HOME}/.ssh/google_compute_engine"
had_ssh_key=0
if [ -f "${SSH_KEY}" ]; then
  had_ssh_key=1
fi
cleanup() {
  rm -rf "${WORK_DIR}"
  if [ "${had_ssh_key}" -eq 0 ]; then
    rm -f "${SSH_KEY}" "${SSH_KEY}.pub"
  fi
}
trap cleanup EXIT

# A throwaway SSH key must not stay in project metadata.
if [ "${had_ssh_key}" -eq 0 ]; then
  export SSH_KEY_EXPIRE_AFTER="${SSH_KEY_EXPIRE_AFTER:-2h}"
fi

export CLOUDSDK_CONFIG="${WORK_DIR}/gcloud"
unset CLOUDSDK_AUTH_ACCESS_TOKEN
(umask 077 && printf '%s' "${GCP_JSON}" > "${WORK_DIR}/key.json")
gcloud auth activate-service-account --key-file="${WORK_DIR}/key.json" --quiet
rm -f "${WORK_DIR}/key.json"

"$@"
