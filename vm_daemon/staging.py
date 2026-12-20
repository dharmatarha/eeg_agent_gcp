"""Dataset stage-in and run artifact stage-out helpers for the VM host daemon."""

from concurrent.futures import ThreadPoolExecutor
import os
import posixpath
import shutil
from typing import Any, Optional

from src.web.gcs_data import validate_upload_relative_path
from src.web.storage import _infer_text_content_type, _validate_run_id, get_default_gcs_client
from vm_daemon.archive_guard import (
    archive_stem,
    is_supported_archive,
    safe_extract_archive,
)

_SIBLING_SIDECAR_EXTENSIONS = {
    ".vhdr": (".vmrk", ".eeg"),
    ".set": (".fdt",),
    ".cdt": (".dpa", ".cef", ".ceo"),
}


def _infer_upload_content_type(filename: str) -> str:
    lower = filename.lower()
    ext = posixpath.splitext(lower)[1]
    if ext == ".png":
        return "image/png"
    if ext in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if ext == ".webp":
        return "image/webp"
    if ext in {".md", ".json", ".py", ".txt", ".log", ".csv", ".tsv"}:
        return _infer_text_content_type(filename)
    return "application/octet-stream"


def _clear_dir_contents(dir_path: str) -> None:
    """Delete all entries inside `dir_path` while preserving the directory inode itself."""
    os.makedirs(dir_path, exist_ok=True)
    for entry in os.listdir(dir_path):
        full = os.path.join(dir_path, entry)
        if os.path.isdir(full) and not os.path.islink(full):
            shutil.rmtree(full)
        else:
            os.unlink(full)


def _best_effort_chown(path: str, uid: int, gid: int) -> None:
    """Recursively chown `path` to `(uid, gid)` when running as root."""
    if os.geteuid() != 0:
        return
    try:
        os.chown(path, uid, gid)
    except OSError:
        return
    if os.path.isdir(path) and not os.path.islink(path):
        for root, dirs, files in os.walk(path, followlinks=False):
            for d in dirs:
                try:
                    os.chown(os.path.join(root, d), uid, gid)
                except OSError:
                    pass
            for f in files:
                try:
                    os.chown(os.path.join(root, f), uid, gid)
                except OSError:
                    pass


def _confine_path(root: str, target: str) -> str:
    real_root = os.path.realpath(os.path.abspath(root))
    real_target = os.path.realpath(os.path.abspath(target))
    try:
        contained = os.path.commonpath([real_root, real_target]) == real_root
    except ValueError:
        contained = False
    if not contained or real_target == real_root:
        raise ValueError(f"Path escapes scratch root: {target!r}")
    return real_target


def stage_in_dataset(
    *,
    scratch_root: str,
    run_id: str,
    dataset_rel_path: str = "",
    gcs_data_bucket: str = "",
    gcs_data_prefix: str = "datasets",
    extract_archive: bool = True,
    clean_existing: bool = True,
    reference_derivative_run_ids: Optional[list[str]] = None,
    output_bucket: Optional[str] = None,
    skip_raw_dataset: bool = False,
    max_archive_extract_bytes: int = 20 * 1024 * 1024 * 1024,
    max_archive_files: int = 50000,
    sandbox_uid: int = 1000,
    sandbox_gid: int = 1000,
    storage_client: Any = None,
) -> dict[str, Any]:
    """
    Download only the selected file, sibling sidecars, archive, or dataset directory from GCS
    into `<scratch_root>/data`, optionally stage parent run derivatives into
    `<scratch_root>/derivatives/<ref_id>`, and prepare `<scratch_root>/output/<run_id>`.
    """
    clean_run_id = _validate_run_id(run_id)
    if not skip_raw_dataset:
        clean_rel = validate_upload_relative_path(dataset_rel_path)
        if not gcs_data_bucket or not gcs_data_bucket.strip():
            raise ValueError("gcs_data_bucket is required for /stage-in.")
    else:
        clean_rel = ""

    data_root = os.path.join(scratch_root, "data")
    derivatives_root = os.path.join(scratch_root, "derivatives")
    output_root = os.path.join(scratch_root, "output")
    tmp_root = os.path.join(scratch_root, "tmp")

    os.makedirs(data_root, exist_ok=True)
    os.makedirs(derivatives_root, exist_ok=True)
    os.makedirs(output_root, exist_ok=True)
    os.makedirs(tmp_root, exist_ok=True)

    if clean_existing:
        _clear_dir_contents(data_root)
        _clear_dir_contents(derivatives_root)

    run_output_dir = os.path.join(output_root, clean_run_id)
    os.makedirs(run_output_dir, exist_ok=True)
    _confine_path(output_root, run_output_dir)
    _best_effort_chown(run_output_dir, sandbox_uid, sandbox_gid)

    client = storage_client or get_default_gcs_client()
    staged_files: list[str] = []
    staged_derivatives: list[str] = []
    total_bytes = 0
    container_data_path = "/mnt/data"

    # Optional parent run derivatives staging (for `followup_derivatives` runs)
    ref_ids = [r.strip() for r in (reference_derivative_run_ids or []) if isinstance(r, str) and r.strip()]
    if ref_ids and output_bucket and output_bucket.strip():
        out_bucket = client.bucket(output_bucket.strip())
        for ref_id in ref_ids:
            clean_ref = _validate_run_id(ref_id)
            ref_prefix = f"output/{clean_ref}/"
            ref_dest_root = os.path.join(derivatives_root, clean_ref)
            os.makedirs(ref_dest_root, exist_ok=True)
            _confine_path(derivatives_root, ref_dest_root)
            for blob in out_bucket.list_blobs(prefix=ref_prefix):
                blob_name = getattr(blob, "name", "") or ""
                if not blob_name.startswith(ref_prefix) or blob_name.endswith("/"):
                    continue
                rel_art = blob_name[len(ref_prefix) :]
                clean_art = validate_upload_relative_path(rel_art)
                dest_art = os.path.join(ref_dest_root, *clean_art.split("/"))
                os.makedirs(os.path.dirname(dest_art), exist_ok=True)
                _confine_path(ref_dest_root, dest_art)
                blob.download_to_filename(dest_art)
                total_bytes += os.path.getsize(dest_art) if os.path.exists(dest_art) else 0
                staged_derivatives.append(f"{clean_ref}/{clean_art}")
            _best_effort_chown(ref_dest_root, sandbox_uid, sandbox_gid)

    if skip_raw_dataset:
        return {
            "run_id": clean_run_id,
            "staged_files": [],
            "staged_derivatives": sorted(staged_derivatives),
            "total_bytes": total_bytes,
            "container_data_path": f"/mnt/derivatives/{_validate_run_id(ref_ids[0])}" if ref_ids else "/mnt/derivatives",
            "output_dir": run_output_dir,
        }

    bucket = client.bucket(gcs_data_bucket.strip())
    clean_prefix = (gcs_data_prefix or "").strip().strip("/")
    exact_key = f"{clean_prefix}/{clean_rel}" if clean_prefix else clean_rel

    exact_blob = bucket.blob(exact_key)

    if exact_blob.exists():
        if extract_archive and is_supported_archive(clean_rel):
            ext_suffix = (
                ".tar.gz"
                if clean_rel.lower().endswith(".tar.gz")
                else posixpath.splitext(clean_rel)[1].lower()
            )
            tmp_archive = os.path.join(tmp_root, f"{clean_run_id}_archive{ext_suffix}")
            try:
                exact_blob.download_to_filename(tmp_archive)
                stem = archive_stem(clean_rel)
                extract_dir = os.path.join(data_root, stem)
                _confine_path(data_root, extract_dir)
                extracted_rel, total_bytes = safe_extract_archive(
                    tmp_archive,
                    extract_dir,
                    max_total_bytes=max_archive_extract_bytes,
                    max_files=max_archive_files,
                )
                staged_files = [f"{stem}/{item}" for item in extracted_rel]
                _best_effort_chown(extract_dir, sandbox_uid, sandbox_gid)
                container_data_path = f"/mnt/data/{stem}"
            finally:
                if os.path.exists(tmp_archive):
                    try:
                        os.unlink(tmp_archive)
                    except OSError:
                        pass
        else:
            dest_path = os.path.join(data_root, *clean_rel.split("/"))
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            _confine_path(data_root, dest_path)
            exact_blob.download_to_filename(dest_path)
            _best_effort_chown(data_root, sandbox_uid, sandbox_gid)
            total_bytes += os.path.getsize(dest_path) if os.path.exists(dest_path) else 0
            staged_files.append(clean_rel)

            # Auto-stage paired sidecar files in the same folder (.vhdr -> .vmrk/.eeg, .set -> .fdt)
            stem_rel, ext_rel = posixpath.splitext(clean_rel)
            sidecar_exts = _SIBLING_SIDECAR_EXTENSIONS.get(ext_rel.lower(), ())
            for s_ext in sidecar_exts:
                for candidate_ext in (s_ext, s_ext.upper()):
                    sidecar_rel = f"{stem_rel}{candidate_ext}"
                    sidecar_key = f"{clean_prefix}/{sidecar_rel}" if clean_prefix else sidecar_rel
                    sidecar_blob = bucket.blob(sidecar_key)
                    if sidecar_blob.exists():
                        sidecar_dest = os.path.join(data_root, *sidecar_rel.split("/"))
                        os.makedirs(os.path.dirname(sidecar_dest), exist_ok=True)
                        _confine_path(data_root, sidecar_dest)
                        sidecar_blob.download_to_filename(sidecar_dest)
                        _best_effort_chown(sidecar_dest, sandbox_uid, sandbox_gid)
                        total_bytes += (
                            os.path.getsize(sidecar_dest) if os.path.exists(sidecar_dest) else 0
                        )
                        staged_files.append(sidecar_rel)
                        break

            container_data_path = f"/mnt/data/{clean_rel}"
    else:
        dir_key_prefix = f"{exact_key}/"
        blobs = [
            b
            for b in bucket.list_blobs(prefix=dir_key_prefix)
            if (getattr(b, "name", "") or "").startswith(dir_key_prefix)
            and not (getattr(b, "name", "") or "").endswith("/")
        ]
        if not blobs:
            raise FileNotFoundError(
                f"Dataset object or directory '{exact_key}' not found in bucket '{gcs_data_bucket}'."
            )

        download_jobs: list[tuple[Any, str, str]] = []
        strip_prefix = f"{clean_prefix}/" if clean_prefix else ""
        for blob in blobs:
            blob_name = getattr(blob, "name", "")
            rel = blob_name[len(strip_prefix) :] if strip_prefix and blob_name.startswith(strip_prefix) else blob_name
            clean_blob_rel = validate_upload_relative_path(rel)
            dest_path = os.path.join(data_root, *clean_blob_rel.split("/"))
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            _confine_path(data_root, dest_path)
            download_jobs.append((blob, dest_path, clean_blob_rel))

        def _download_one(job: tuple[Any, str, str]) -> tuple[str, int]:
            blob_obj, target_path, rel_label = job
            blob_obj.download_to_filename(target_path)
            size = os.path.getsize(target_path) if os.path.exists(target_path) else 0
            return rel_label, size

        with ThreadPoolExecutor(max_workers=min(8, max(1, len(download_jobs)))) as pool:
            for rel_label, sz in pool.map(_download_one, download_jobs):
                staged_files.append(rel_label)
                total_bytes += sz

        _best_effort_chown(data_root, sandbox_uid, sandbox_gid)
        container_data_path = f"/mnt/data/{clean_rel}"

    return {
        "run_id": clean_run_id,
        "staged_files": sorted(staged_files),
        "staged_derivatives": sorted(staged_derivatives),
        "total_bytes": total_bytes,
        "container_data_path": container_data_path,
        "output_dir": run_output_dir,
    }


def stage_out_run(
    *,
    scratch_root: str,
    run_id: str,
    gcs_output_bucket: Optional[str] = None,
    gcs_output_prefix: str = "output",
    upload_outputs: bool = True,
    cleanup_scratch: bool = True,
    cleanup_data: bool = True,
    storage_client: Any = None,
) -> dict[str, Any]:
    """
    Upload files generated under `<scratch_root>/output/<run_id>` to GCS and clean
    scratch folders so no team member's EEG data persists on the VM disk.
    """
    clean_run_id = _validate_run_id(run_id)
    output_root = os.path.join(scratch_root, "output")
    data_root = os.path.join(scratch_root, "data")
    tmp_root = os.path.join(scratch_root, "tmp")

    run_output_dir = os.path.join(output_root, clean_run_id)
    if os.path.exists(run_output_dir):
        _confine_path(output_root, run_output_dir)

    uploaded_files: list[str] = []
    total_bytes = 0

    if upload_outputs and gcs_output_bucket and gcs_output_bucket.strip() and os.path.isdir(run_output_dir):
        client = storage_client or get_default_gcs_client()
        bucket = client.bucket(gcs_output_bucket.strip())
        clean_prefix = (gcs_output_prefix or "").strip().strip("/")
        run_prefix = f"{clean_prefix}/{clean_run_id}" if clean_prefix else clean_run_id

        upload_jobs: list[tuple[str, str, str, int]] = []
        for root, _, files in os.walk(run_output_dir, followlinks=False):
            for fname in files:
                full = os.path.join(root, fname)
                if os.path.islink(full):
                    continue
                rel = os.path.relpath(full, run_output_dir).replace("\\", "/").replace(os.sep, "/")
                key = f"{run_prefix}/{rel}"
                size = os.path.getsize(full) if os.path.exists(full) else 0
                upload_jobs.append((full, key, rel, size))

        def _upload_one(job: tuple[str, str, str, int]) -> tuple[str, int]:
            src_path, blob_key, rel_label, sz = job
            blob = bucket.blob(blob_key)
            ct = _infer_upload_content_type(rel_label)
            if hasattr(blob, "upload_from_filename"):
                blob.upload_from_filename(src_path, content_type=ct)
            else:
                with open(src_path, "rb") as f:
                    blob.upload_from_string(f.read(), content_type=ct)
            return rel_label, sz

        if upload_jobs:
            with ThreadPoolExecutor(max_workers=min(8, len(upload_jobs))) as pool:
                for rel_label, sz in pool.map(_upload_one, upload_jobs):
                    uploaded_files.append(rel_label)
                    total_bytes += sz

    cleaned_output = False
    cleaned_data = False
    if cleanup_scratch:
        if os.path.isdir(run_output_dir):
            shutil.rmtree(run_output_dir)
            cleaned_output = True
        if cleanup_data and os.path.isdir(data_root):
            _clear_dir_contents(data_root)
            cleaned_data = True
        if os.path.isdir(tmp_root):
            for entry in os.listdir(tmp_root):
                if entry.startswith(f"{clean_run_id}_"):
                    full_tmp = os.path.join(tmp_root, entry)
                    if os.path.isdir(full_tmp) and not os.path.islink(full_tmp):
                        shutil.rmtree(full_tmp, ignore_errors=True)
                    else:
                        try:
                            os.unlink(full_tmp)
                        except OSError:
                            pass

    return {
        "run_id": clean_run_id,
        "uploaded_files": sorted(uploaded_files),
        "total_bytes": total_bytes,
        "cleaned_output": cleaned_output,
        "cleaned_data": cleaned_data,
    }
