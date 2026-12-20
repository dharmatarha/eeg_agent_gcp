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

if [[ -n "${CHROMA_GCS_ARCHIVE_URI:-}" && ! -f "$EFFECTIVE_CHROMA_DIR/chroma.sqlite3" ]]; then
  mkdir -p "$EFFECTIVE_CHROMA_DIR"
  "$PYTHON_BIN" - "$CHROMA_GCS_ARCHIVE_URI" "$EFFECTIVE_CHROMA_DIR" <<'PY'
import os
import posixpath
import shutil
import sys
import tarfile
import tempfile

_CHUNK_BYTES = 64 * 1024
_MAX_TOTAL_BYTES = 4 * 1024 * 1024 * 1024
_MAX_FILES = 100000


def _validate_member_rel(member_name: str) -> str:
    if "\x00" in member_name or "\\" in member_name or member_name.startswith("/"):
        raise SystemExit(f"Unsafe Chroma archive member path: {member_name!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in member_name):
        raise SystemExit(f"Disallowed control char in Chroma archive member: {member_name!r}")
    clean = member_name.rstrip("/")
    if not clean:
        raise SystemExit(f"Empty Chroma archive member path: {member_name!r}")
    parts = clean.split("/")
    for part in parts:
        if part in {"", ".", ".."}:
            raise SystemExit(f"Disallowed path component in Chroma archive member: {member_name!r}")
    norm = posixpath.normpath(clean)
    if norm in {"", ".", ".."} or norm.startswith("../") or norm.startswith("/"):
        raise SystemExit(f"Disallowed normalized Chroma archive path: {member_name!r}")
    return norm


def _extract_archive_safely(archive_path: str, real_target: str) -> None:
    staging_dir = tempfile.mkdtemp(prefix=".chroma_tar_", dir=os.path.dirname(real_target) or "/tmp")
    try:
        extracted: list[tuple[str, str]] = []
        total_bytes = 0
        with tarfile.open(archive_path, "r:*") as tf:
            for member in tf:
                if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                    raise SystemExit(f"Disallowed non-regular/link entry in Chroma archive: {member.name!r}")
                norm_rel = _validate_member_rel(member.name)
                staged_dest = os.path.abspath(os.path.join(staging_dir, *norm_rel.split("/")))
                if os.path.commonpath([staging_dir, staged_dest]) != staging_dir or staged_dest == staging_dir:
                    raise SystemExit(f"Path escape detected in Chroma archive: {member.name!r}")
                if member.isdir():
                    os.makedirs(staged_dest, exist_ok=True)
                    continue
                if len(extracted) + 1 > _MAX_FILES:
                    raise SystemExit(f"Chroma archive exceeds file count cap ({_MAX_FILES}).")
                src = tf.extractfile(member)
                if src is None:
                    raise SystemExit(f"Unreadable entry in Chroma archive: {member.name!r}")
                os.makedirs(os.path.dirname(staged_dest), exist_ok=True)
                with src, open(staged_dest, "wb") as dst:
                    while True:
                        chunk = src.read(_CHUNK_BYTES)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > _MAX_TOTAL_BYTES:
                            raise SystemExit(f"Chroma archive exceeds size cap ({_MAX_TOTAL_BYTES} bytes).")
                        dst.write(chunk)
                final_dest = os.path.abspath(os.path.join(real_target, *norm_rel.split("/")))
                if os.path.commonpath([real_target, final_dest]) != real_target or final_dest == real_target:
                    raise SystemExit(f"Final path escape detected in Chroma archive: {member.name!r}")
                extracted.append((staged_dest, final_dest))

        deferred_sqlite: list[tuple[str, str]] = []
        for staged_dest, final_dest in extracted:
            if os.path.relpath(final_dest, real_target) == "chroma.sqlite3":
                deferred_sqlite.append((staged_dest, final_dest))
                continue
            os.makedirs(os.path.dirname(final_dest), exist_ok=True)
            shutil.move(staged_dest, final_dest)
        for staged_dest, final_dest in deferred_sqlite:
            os.makedirs(os.path.dirname(final_dest), exist_ok=True)
            shutil.move(staged_dest, final_dest)

        if deferred_sqlite:
            with open(os.path.join(real_target, ".chroma_ready"), "w", encoding="utf-8") as f:
                f.write("ok\n")
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


archive_uri = sys.argv[1].strip()
target_dir = os.path.realpath(os.path.abspath(sys.argv[2]))

if archive_uri.startswith("gs://"):
    from google.api_core.exceptions import NotFound
    from google.cloud import storage

    remainder = archive_uri[5:].lstrip("/")
    bucket_name, _, blob_name = remainder.partition("/")
    if not bucket_name or not blob_name:
        raise SystemExit(f"Invalid CHROMA_GCS_ARCHIVE_URI: {archive_uri!r}")

    client = storage.Client()
    blob = client.bucket(bucket_name).blob(blob_name)
    tmp_fd, tmp_archive = tempfile.mkstemp(prefix=".chroma_dl_", suffix=".tar.gz", dir=os.path.dirname(target_dir) or "/tmp")
    os.close(tmp_fd)
    try:
        try:
            print(f"[entrypoint] Downloading RAG archive {archive_uri}...", file=sys.stderr)
            blob.download_to_filename(tmp_archive)
        except NotFound:
            print(f"[entrypoint] RAG archive {archive_uri} not found; falling back if CHROMA_GCS_URI is set.", file=sys.stderr)
            sys.exit(0)
        _extract_archive_safely(tmp_archive, target_dir)
    finally:
        if os.path.exists(tmp_archive):
            os.unlink(tmp_archive)
elif archive_uri.startswith("file://") or os.path.isfile(archive_uri):
    local_path = archive_uri[7:] if archive_uri.startswith("file://") else archive_uri
    if not os.path.isfile(local_path):
        print(f"[entrypoint] Local RAG archive {local_path} not found; skipping.", file=sys.stderr)
        sys.exit(0)
    print(f"[entrypoint] Extracting local RAG archive {local_path}...", file=sys.stderr)
    _extract_archive_safely(local_path, target_dir)
else:
    raise SystemExit(f"Invalid CHROMA_GCS_ARCHIVE_URI (expected gs://... or local path): {archive_uri!r}")
PY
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
