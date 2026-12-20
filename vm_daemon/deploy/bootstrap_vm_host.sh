#!/usr/bin/env bash
set -euo pipefail

# Hardened bootstrap script for the private Compute Engine EEG sandbox VM host.
# Expects GCP Secret Manager access for ONLY `eeg-kg-auth-token` and
# `eeg-sandbox-daemon-token` (zero LLM API keys or Cloud SQL credentials).

REPO_DIR="${REPO_DIR:-/opt/eeg_agent_gcp}"
SCRATCH_ROOT="${SCRATCH_ROOT:-/scratch}"
SANDBOX_IMAGE_URI="${SANDBOX_IMAGE_URI:?Set SANDBOX_IMAGE_URI to Artifact Registry sandbox image}"
IDLE_TIMEOUT_MINUTES="${SANDBOX_IDLE_TIMEOUT_MINUTES:-25}"
SANDBOX_CONTAINER_MEMORY="${SANDBOX_CONTAINER_MEMORY:-26g}"

# 1. Prepare /scratch directories with UID/GID 1000 ownership
mkdir -p "${SCRATCH_ROOT}/data" "${SCRATCH_ROOT}/derivatives" "${SCRATCH_ROOT}/output" "${SCRATCH_ROOT}/tmp"
chown -R 1000:1000 "${SCRATCH_ROOT}"

# 2. Enforce DOCKER-USER iptables/ip6tables block against GCE Metadata Server (169.254.169.254)
#    and block sandbox Docker bridge traffic to host control/SSH ports (:8890, :22)
systemctl enable --now docker
iptables -N DOCKER-USER 2>/dev/null || true
iptables -C DOCKER-USER -d 169.254.169.254/32 -j DROP 2>/dev/null || \
  iptables -I DOCKER-USER -d 169.254.169.254/32 -j DROP
if command -v ip6tables >/dev/null 2>&1; then
  ip6tables -N DOCKER-USER 2>/dev/null || true
  ip6tables -C DOCKER-USER -d fe80::/10 -j DROP 2>/dev/null || \
    ip6tables -I DOCKER-USER -d fe80::/10 -j DROP || true
fi
iptables -C INPUT -i docker0 -p tcp --dport 8890 -j DROP 2>/dev/null || \
  iptables -I INPUT -i docker0 -p tcp --dport 8890 -j DROP
iptables -C INPUT -i docker0 -p tcp --dport 22 -j DROP 2>/dev/null || \
  iptables -I INPUT -i docker0 -p tcp --dport 22 -j DROP
if command -v netfilter-persistent >/dev/null 2>&1; then
  netfilter-persistent save
fi

# 3. Persist non-secret host config; tokens are fetched on EVERY boot into volatile /run/eeg-sandbox/env
install -d -m 0755 /etc/eeg-sandbox
cat > /etc/eeg-sandbox/config <<EOF
SANDBOX_IMAGE_URI=${SANDBOX_IMAGE_URI}
SCRATCH_ROOT=${SCRATCH_ROOT}
SANDBOX_IDLE_TIMEOUT_MINUTES=${IDLE_TIMEOUT_MINUTES}
SANDBOX_CONTAINER_MEMORY=${SANDBOX_CONTAINER_MEMORY}
EOF
chmod 0644 /etc/eeg-sandbox/config

install -m 0700 "${REPO_DIR}/vm_daemon/deploy/fetch_vm_secrets.sh" /usr/local/sbin/fetch_vm_secrets.sh

# 4. Install and start systemd units (secrets oneshot runs before container & daemon)
cp "${REPO_DIR}/vm_daemon/deploy/eeg-sandbox-secrets.service" /etc/systemd/system/
cp "${REPO_DIR}/vm_daemon/deploy/eeg-sandbox-container.service" /etc/systemd/system/
cp "${REPO_DIR}/vm_daemon/deploy/eeg-sandbox-daemon.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now eeg-sandbox-secrets.service eeg-sandbox-container.service eeg-sandbox-daemon.service
