#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TEMPLATE_PATH="${SCRIPT_DIR}/service.yaml"
DRY_RUN=false
OUTPUT_PATH=""

usage() {
  cat <<'EOF'
Usage: deploy/render_and_deploy.sh [--dry-run] [--output <path>]

Render deploy/service.yaml using environment variables and either write/print
the rendered Knative Service YAML (--dry-run) or deploy it via gcloud run services replace.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=true
      shift
      ;;
    --output)
      if [[ $# -lt 2 ]]; then
        echo "Missing path after --output" >&2
        exit 2
      fi
      OUTPUT_PATH="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

export SERVICE_NAME="${SERVICE_NAME:-eeg-agent-dev}"
DEFAULT_GIT_SHA="$(git -C "${SCRIPT_DIR}/.." rev-parse --short=12 HEAD 2>/dev/null || echo 'dev')"
export IMAGE_TAG="${IMAGE_TAG:-${DEFAULT_GIT_SHA}}"
export DATA_BUCKET_NAME="${DATA_BUCKET_NAME:-${BUCKET_NAME:-}}"
export OUTPUT_BUCKET_NAME="${OUTPUT_BUCKET_NAME:-${BUCKET_NAME:-}}"
export IAP_ENABLED="${IAP_ENABLED:-true}"
export LLM_PROVIDER="${LLM_PROVIDER:-gemini}"
export VERTEX_AI_PROJECT="${VERTEX_AI_PROJECT:-${PROJECT_ID:-}}"
export VERTEX_AI_LOCATION="${VERTEX_AI_LOCATION:-${REGION:-}}"
export PROJECT_NUMBER="${PROJECT_NUMBER:-}"
if [[ -z "${IAP_EXPECTED_AUDIENCE:-}" && -n "${PROJECT_NUMBER}" && -n "${REGION:-}" ]]; then
  export IAP_EXPECTED_AUDIENCE="/projects/${PROJECT_NUMBER}/locations/${REGION}/services/${SERVICE_NAME}"
else
  export IAP_EXPECTED_AUDIENCE="${IAP_EXPECTED_AUDIENCE:-}"
fi

REQUIRED_VARS=(
  PROJECT_ID
  REGION
  ZONE
  SQL_CONN_NAME
  VPC_NAME
  CLOUDRUN_SUBNET
  CONTROL_PLANE_EMAIL
  DATA_BUCKET_NAME
  OUTPUT_BUCKET_NAME
  AR_REPO
  VM_NAME
  VM_PRIVATE_IP
  DEV_USER_EMAIL
)

MISSING_VARS=()
for var_name in "${REQUIRED_VARS[@]}"; do
  if [[ -z "${!var_name:-}" ]]; then
    MISSING_VARS+=("$var_name")
  fi
done

if [[ ${#MISSING_VARS[@]} -gt 0 ]]; then
  echo "Missing required environment variables: ${MISSING_VARS[*]}" >&2
  exit 1
fi

if [[ "$DRY_RUN" != "true" && "$IAP_ENABLED" == "true" && -z "$IAP_EXPECTED_AUDIENCE" ]]; then
  echo "WARNING: IAP_ENABLED=true but IAP_EXPECTED_AUDIENCE is empty; set PROJECT_NUMBER or IAP_EXPECTED_AUDIENCE to enforce cryptographic IAP JWT verification." >&2
fi

if ! command -v envsubst >/dev/null 2>&1; then
  echo "envsubst is required (install gettext-base)." >&2
  exit 1
fi

SUBST_LIST='${SERVICE_NAME} ${IMAGE_TAG} ${PROJECT_ID} ${REGION} ${ZONE} ${SQL_CONN_NAME} ${VPC_NAME} ${CLOUDRUN_SUBNET} ${CONTROL_PLANE_EMAIL} ${DATA_BUCKET_NAME} ${OUTPUT_BUCKET_NAME} ${IAP_ENABLED} ${IAP_EXPECTED_AUDIENCE} ${AR_REPO} ${VM_NAME} ${VM_PRIVATE_IP} ${DEV_USER_EMAIL} ${LLM_PROVIDER} ${VERTEX_AI_PROJECT} ${VERTEX_AI_LOCATION}'

TMP_RENDERED="$(mktemp)"
cleanup() {
  rm -f "$TMP_RENDERED"
}
trap cleanup EXIT

envsubst "$SUBST_LIST" < "$TEMPLATE_PATH" > "$TMP_RENDERED"

if grep -qE '\$\{[A-Za-z_][A-Za-z0-9_]*\}' "$TMP_RENDERED"; then
  echo "Unexpanded placeholders found in rendered manifest:" >&2
  grep -nE '\$\{[A-Za-z_][A-Za-z0-9_]*\}' "$TMP_RENDERED" >&2
  exit 1
fi

if [[ "$DRY_RUN" == "true" ]]; then
  if [[ -n "$OUTPUT_PATH" ]]; then
    cp "$TMP_RENDERED" "$OUTPUT_PATH"
  else
    cat "$TMP_RENDERED"
  fi
  exit 0
fi

if ! command -v gcloud >/dev/null 2>&1; then
  echo "gcloud CLI is required for deployment." >&2
  exit 1
fi

if [[ -n "$OUTPUT_PATH" ]]; then
  cp "$TMP_RENDERED" "$OUTPUT_PATH"
fi

gcloud run services replace "$TMP_RENDERED" --region="${REGION}"
