#!/usr/bin/env bash
set -euo pipefail

# Bootstrap writable ChromaDB directory for Cloud Run (e.g. CHROMA_DATA_DIR=/tmp/chroma_data)
# from either a baked source directory or an optional GCS URI (CHROMA_GCS_URI=gs://bucket/prefix).
CHROMA_SOURCE_DIR="${CHROMA_SOURCE_DIR:-/workspace/chroma_data}"
CHROMA_TARGET_DIR="${CHROMA_DATA_DIR:-}"
EFFECTIVE_CHROMA_DIR="${CHROMA_TARGET_DIR:-$CHROMA_SOURCE_DIR}"

if [[ -n "$CHROMA_TARGET_DIR" && "$CHROMA_TARGET_DIR" != "$CHROMA_SOURCE_DIR" ]]; then
  if [[ -f "$CHROMA_SOURCE_DIR/chroma.sqlite3" && ! -f "$CHROMA_TARGET_DIR/chroma.sqlite3" ]]; then
    mkdir -p "$CHROMA_TARGET_DIR"
    cp -a "$CHROMA_SOURCE_DIR/." "$CHROMA_TARGET_DIR/"
  fi
fi

if [[ -n "${CHROMA_GCS_URI:-}" && ! -f "$EFFECTIVE_CHROMA_DIR/chroma.sqlite3" ]]; then
  mkdir -p "$EFFECTIVE_CHROMA_DIR"
  python3 - "$CHROMA_GCS_URI" "$EFFECTIVE_CHROMA_DIR" <<'PY'
import os
import posixpath
import sys

from google.cloud import storage

gcs_uri = sys.argv[1].strip()
target_dir = os.path.abspath(sys.argv[2])

if not gcs_uri.startswith("gs://"):
    raise SystemExit(f"Invalid CHROMA_GCS_URI (expected gs://...): {gcs_uri!r}")

remainder = gcs_uri[5:].lstrip("/")
bucket_name, _, prefix = remainder.partition("/")
if not bucket_name:
    raise SystemExit(f"Missing bucket name in CHROMA_GCS_URI: {gcs_uri!r}")

prefix = prefix.strip("/")
list_prefix = f"{prefix}/" if prefix else ""

client = storage.Client()
bucket = client.bucket(bucket_name)
real_target = os.path.realpath(target_dir)

for blob in client.list_blobs(bucket, prefix=list_prefix):
    rel = blob.name[len(list_prefix):] if list_prefix else blob.name
    rel = rel.lstrip("/")
    if not rel or rel.endswith("/"):
        continue
    if "\x00" in rel or "\\" in rel:
        raise SystemExit(f"Unsafe Chroma blob path: {blob.name!r}")
    norm_rel = posixpath.normpath(rel)
    if norm_rel in {"", ".", ".."} or norm_rel.startswith("../") or norm_rel.startswith("/"):
        raise SystemExit(f"Disallowed Chroma blob relative path: {blob.name!r}")
    dest = os.path.abspath(os.path.join(real_target, *norm_rel.split("/")))
    if os.path.commonpath([real_target, dest]) != real_target or dest == real_target:
        raise SystemExit(f"Path escape detected for Chroma blob: {blob.name!r}")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    blob.download_to_filename(dest)
PY
fi

exec "$@"
