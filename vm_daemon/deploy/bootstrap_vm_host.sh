#!/usr/bin/env bash
set -euo pipefail

# Hardened bootstrap script for the private Compute Engine EEG sandbox VM host.
# Expects GCP Secret Manager access for ONLY `eeg-kg-auth-token` and
# `eeg-sandbox-daemon-token` (zero LLM API keys or Cloud SQL credentials).

REPO_DIR="${REPO_DIR:-/opt/eeg_agent_gcp}"
SCRATCH_ROOT="${SCRATCH_ROOT:-/scratch}"
SANDBOX_IMAGE_URI="${SANDBOX_IMAGE_URI:?Set SANDBOX_IMAGE_URI to Artifact Registry sandbox image}"
IDLE_TIMEOUT_MINUTES="${SANDBOX_IDLE_TIMEOUT_MINUTES:-25}"

# 1. Prepare /scratch directories with UID/GID 1000 ownership
mkdir -p "${SCRATCH_ROOT}/data" "${SCRATCH_ROOT}/output" "${SCRATCH_ROOT}/tmp"
chown -R 1000:1000 "${SCRATCH_ROOT}"

# 2. Enforce DOCKER-USER iptables block against GCE Metadata Server (169.254.169.254)
systemctl enable --now docker
iptables -N DOCKER-USER 2>/dev/null || true
iptables -C DOCKER-USER -d 169.254.169.254/32 -j DROP 2>/dev/null || \
  iptables -I DOCKER-USER -d 169.254.169.254/32 -j DROP
if command -v netfilter-persistent >/dev/null 2>&1; then
  netfilter-persistent save
fi

# 3. Materialize restricted runtime secrets in tmpfs/root-only /run/eeg-sandbox/env
install -d -m 0700 /run/eeg-sandbox
KG_TOKEN="$(gcloud secrets versions access latest --secret=eeg-kg-auth-token)"
DAEMON_TOKEN="$(gcloud secrets versions access latest --secret=eeg-sandbox-daemon-token)"
cat > /run/eeg-sandbox/env <<EOF
KG_AUTH_TOKEN=${KG_TOKEN}
SANDBOX_DAEMON_TOKEN=${DAEMON_TOKEN}
SANDBOX_IMAGE_URI=${SANDBOX_IMAGE_URI}
SCRATCH_ROOT=${SCRATCH_ROOT}
SANDBOX_IDLE_TIMEOUT_MINUTES=${IDLE_TIMEOUT_MINUTES}
JUPYTER_GATEWAY_URL=http://127.0.0.1:8888
EOF
chmod 0600 /run/eeg-sandbox/env

# 4. Install and start systemd units
cp "${REPO_DIR}/vm_daemon/deploy/eeg-sandbox-container.service" /etc/systemd/system/
cp "${REPO_DIR}/vm_daemon/deploy/eeg-sandbox-daemon.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now eeg-sandbox-container.service eeg-sandbox-daemon.service
