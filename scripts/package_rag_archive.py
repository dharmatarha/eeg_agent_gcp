#!/usr/bin/env python3
"""
Package a local ChromaDB directory (`chroma.sqlite3`, HNSW segments, and `docstore/`)
into a single deterministic `.tar.gz` archive for fast Cloud Run cold-start sync,
and optionally upload it to Google Cloud Storage.
"""

import argparse
import os
import posixpath
import sys
import tarfile
from typing import Optional


def _validate_archive_rel(rel_path: str) -> str:
    clean = rel_path.replace(os.sep, "/").lstrip("/")
    if not clean or "\x00" in clean or "\\" in clean:
        raise ValueError(f"Unsafe relative path in chroma_dir: {rel_path!r}")
    parts = clean.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"Disallowed path segment in chroma_dir: {rel_path!r}")
    norm = posixpath.normpath(clean)
    if norm in {"", ".", ".."} or norm.startswith("../") or norm.startswith("/"):
        raise ValueError(f"Normalized path escapes archive root: {rel_path!r}")
    return norm


def package_chroma_archive(chroma_dir: str, output_path: str) -> tuple[int, int]:
    """
    Create a safe `.tar.gz` archive of `chroma_dir` at `output_path`.

    Rejects missing `chroma.sqlite3` and skips hidden temp files. Raises `ValueError`
    if symlinks or special files are encountered inside `chroma_dir`.
    Returns `(file_count, total_uncompressed_bytes)`.
    """
    real_root = os.path.realpath(os.path.abspath(chroma_dir))
    if not os.path.isdir(real_root):
        raise FileNotFoundError(f"ChromaDB directory not found: {chroma_dir}")

    sqlite_path = os.path.join(real_root, "chroma.sqlite3")
    if not os.path.isfile(sqlite_path) or os.path.islink(sqlite_path):
        raise FileNotFoundError(f"Missing required chroma.sqlite3 in {chroma_dir}")

    out_dir = os.path.dirname(os.path.abspath(output_path))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    entries: list[tuple[str, str]] = []
    for root, dirs, files in os.walk(real_root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for dname in dirs:
            dpath = os.path.join(root, dname)
            if os.path.islink(dpath):
                raise ValueError(f"Symlink directory is not allowed in RAG archive: {dpath}")
        for fname in sorted(files):
            if fname.startswith("."):
                continue
            fpath = os.path.join(root, fname)
            if os.path.islink(fpath):
                raise ValueError(f"Symlink file is not allowed in RAG archive: {fpath}")
            if not os.path.isfile(fpath):
                raise ValueError(f"Non-regular file is not allowed in RAG archive: {fpath}")
            rel = _validate_archive_rel(os.path.relpath(fpath, real_root))
            entries.append((fpath, rel))

    total_bytes = 0
    with tarfile.open(output_path, "w:gz") as tf:
        for fpath, rel in entries:
            st = os.stat(fpath)
            info = tf.gettarinfo(fpath, arcname=rel)
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.mode = 0o644
            with open(fpath, "rb") as src:
                tf.addfile(info, src)
            total_bytes += st.st_size

    return len(entries), total_bytes


def upload_archive_to_gcs(output_path: str, gcs_uri: str, client=None) -> str:
    """Upload a packaged `.tar.gz` archive to `gs://<bucket>/<object>`."""
    clean_uri = (gcs_uri or "").strip()
    if not clean_uri.startswith("gs://"):
        raise ValueError(f"Invalid GCS URI (expected gs://...): {gcs_uri!r}")
    remainder = clean_uri[5:].lstrip("/")
    bucket_name, _, blob_name = remainder.partition("/")
    if not bucket_name or not blob_name:
        raise ValueError(f"GCS URI must include bucket and object path: {gcs_uri!r}")

    if client is None:
        from google.cloud import storage

        client = storage.Client()
    blob = client.bucket(bucket_name).blob(blob_name)
    blob.upload_from_filename(output_path, content_type="application/gzip")
    return f"gs://{bucket_name}/{blob_name}"


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Package chroma_data/ into a .tar.gz archive.")
    parser.add_argument("--chroma-dir", default="chroma_data", help="Path to local chroma_data directory")
    parser.add_argument("--output", default="/tmp/chroma_data.tar.gz", help="Destination .tar.gz path")
    parser.add_argument("--gcs-uri", default=None, help="Optional gs://bucket/path/chroma_data.tar.gz upload target")
    args = parser.parse_args(argv)

    file_count, total_bytes = package_chroma_archive(args.chroma_dir, args.output)
    archive_bytes = os.path.getsize(args.output)
    print(
        f"Packaged {file_count} files ({total_bytes / (1024 * 1024):.1f} MiB raw -> "
        f"{archive_bytes / (1024 * 1024):.1f} MiB tar.gz) at {args.output}"
    )

    if args.gcs_uri:
        uri = upload_archive_to_gcs(args.output, args.gcs_uri)
        print(f"Uploaded RAG archive to {uri}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
