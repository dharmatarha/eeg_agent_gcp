#!/usr/bin/env bash
set -euo pipefail

# Bootstrap writable ChromaDB directory for Cloud Run (e.g. CHROMA_DATA_DIR=/tmp/chroma_data)
# from either a baked source directory or an optional GCS URI (CHROMA_GCS_URI=gs://bucket/prefix).
CHROMA_SOURCE_DIR="${CHROMA_SOURCE_DIR:-/workspace/chroma_data}"
CHROMA_TARGET_DIR="${CHROMA_DATA_DIR:-}"
EFFECTIVE_CHROMA_DIR="${CHROMA_TARGET_DIR:-$CHROMA_SOURCE_DIR}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

if [[ -n "$CHROMA_TARGET_DIR" && "$CHROMA_TARGET_DIR" != "$CHROMA_SOURCE_DIR" ]]; then
  if [[ -f "$CHROMA_SOURCE_DIR/chroma.sqlite3" && ! -f "$CHROMA_TARGET_DIR/chroma.sqlite3" ]]; then
    echo "[entrypoint] Copying baked ChromaDB from $CHROMA_SOURCE_DIR to $CHROMA_TARGET_DIR..."
    mkdir -p "$CHROMA_TARGET_DIR"
    cp -a "$CHROMA_SOURCE_DIR/." "$CHROMA_TARGET_DIR/"
    touch "$CHROMA_TARGET_DIR/.chroma_ready"
  fi
fi

if [[ -n "${CHROMA_GCS_URI:-}" && ! -f "$EFFECTIVE_CHROMA_DIR/chroma.sqlite3" ]]; then
  mkdir -p "$EFFECTIVE_CHROMA_DIR"
  "$PYTHON_BIN" - "$CHROMA_GCS_URI" "$EFFECTIVE_CHROMA_DIR" <<'PY'
from concurrent.futures import ThreadPoolExecutor
import os
import posixpath
import shutil
import sys
import tempfile
from typing import Any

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

jobs: list[tuple[Any, str, str]] = []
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
    jobs.append((blob, norm_rel, dest))

if not jobs:
    print(f"[entrypoint] No ChromaDB objects found under {gcs_uri}; skipping.", file=sys.stderr)
    sys.exit(0)

print(f"[entrypoint] Downloading {len(jobs)} ChromaDB objects from {gcs_uri} into {real_target}...", file=sys.stderr)
staging_dir = tempfile.mkdtemp(prefix=".chroma_staging_", dir=os.path.dirname(real_target) or "/tmp")
try:
    def _download(job):
        blob_obj, norm_rel, _ = job
        staged = os.path.join(staging_dir, *norm_rel.split("/"))
        os.makedirs(os.path.dirname(staged), exist_ok=True)
        blob_obj.download_to_filename(staged)
        return staged, norm_rel

    results: list[tuple[str, str, str]] = []
    with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as pool:
        for staged, norm_rel in pool.map(_download, jobs):
            final_dest = os.path.abspath(os.path.join(real_target, *norm_rel.split("/")))
            results.append((staged, norm_rel, final_dest))

    # Promote non-sqlite files first, then move chroma.sqlite3 last so a partial
    # download never appears ready.
    deferred_sqlite: list[tuple[str, str]] = []
    for staged, norm_rel, final_dest in results:
        if norm_rel == "chroma.sqlite3":
            deferred_sqlite.append((staged, final_dest))
            continue
        os.makedirs(os.path.dirname(final_dest), exist_ok=True)
        shutil.move(staged, final_dest)
    for staged, final_dest in deferred_sqlite:
        os.makedirs(os.path.dirname(final_dest), exist_ok=True)
        shutil.move(staged, final_dest)

    with open(os.path.join(real_target, ".chroma_ready"), "w", encoding="utf-8") as f:
        f.write("ok\n")
finally:
    shutil.rmtree(staging_dir, ignore_errors=True)
PY
fi

exec "$@"
