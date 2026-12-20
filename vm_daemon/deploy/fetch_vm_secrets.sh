#!/usr/bin/env bash
set -euo pipefail

# Boot-time secret fetcher for the private Compute Engine EEG sandbox VM.
# Uses ONLY standard curl + python3 against the host GCE Metadata Server and
# Secret Manager REST API over Private Google Access (no gcloud CLI required),
# regenerating volatile /run/eeg-sandbox/env on EVERY VM boot.

CONFIG_FILE="${CONFIG_FILE:-/etc/eeg-sandbox/config}"
RUNTIME_DIR="${RUNTIME_DIR:-/run/eeg-sandbox}"
ENV_FILE="${RUNTIME_DIR}/env"

if [[ -f "${CONFIG_FILE}" ]]; then
  # shellcheck disable=SC1090
  source "${CONFIG_FILE}"
fi

METADATA_BASE="http://169.254.169.254/computeMetadata/v1"
MD_HEADER="Metadata-Flavor: Google"

PROJECT_ID="${PROJECT_ID:-$(curl -fsS -H "${MD_HEADER}" "${METADATA_BASE}/project/project-id")}"
VM_BIND_IP="${VM_BIND_IP:-$(curl -fsS -H "${MD_HEADER}" "${METADATA_BASE}/instance/network-interfaces/0/ip")}"
ACCESS_TOKEN="$(
  curl -fsS -H "${MD_HEADER}" \
    "${METADATA_BASE}/instance/service-accounts/default/token" \
  | python3 -c "import json, sys; print(json.load(sys.stdin)['access_token'])"
)"

fetch_secret() {
  local secret_name="$1"
  local url="https://secretmanager.googleapis.com/v1/projects/${PROJECT_ID}/secrets/${secret_name}/versions/latest:access"
  curl -fsS -H "Authorization: Bearer ${ACCESS_TOKEN}" "${url}" \
    | python3 -c "import base64, json, sys; print(base64.b64decode(json.load(sys.stdin)['payload']['data']).decode('utf-8').strip())"
}

KG_TOKEN="$(fetch_secret "${KG_AUTH_SECRET_NAME:-eeg-kg-auth-token}")"
DAEMON_TOKEN="$(fetch_secret "${DAEMON_SECRET_NAME:-eeg-sandbox-daemon-token}")"

install -d -m 0700 "${RUNTIME_DIR}"
TMP_ENV="$(mktemp "${RUNTIME_DIR}/.env.XXXXXX")"
chmod 0600 "${TMP_ENV}"
cat > "${TMP_ENV}" <<EOF
KG_AUTH_TOKEN=${KG_TOKEN}
SANDBOX_DAEMON_TOKEN=${DAEMON_TOKEN}
VM_BIND_IP=${VM_BIND_IP}
SANDBOX_IMAGE_URI=${SANDBOX_IMAGE_URI:-}
DAEMON_IMAGE_URI=${DAEMON_IMAGE_URI:-}
SCRATCH_ROOT=${SCRATCH_ROOT:-/scratch}
SANDBOX_IDLE_TIMEOUT_MINUTES=${SANDBOX_IDLE_TIMEOUT_MINUTES:-25}
SANDBOX_CONTAINER_MEMORY=${SANDBOX_CONTAINER_MEMORY:-26g}
JUPYTER_GATEWAY_URL=http://${VM_BIND_IP}:8888
EOF
mv -f "${TMP_ENV}" "${ENV_FILE}"
chmod 0600 "${ENV_FILE}"
