"""Direct GCS dataset listing and V4 Signed URL upload helpers."""

from datetime import timedelta
import os
import posixpath
from typing import Any, Optional

from src.web.storage import get_default_gcs_client

GCS_DATA_PREFIX_DEFAULT = "datasets"
GCS_VISIBLE_EEG_EXTENSIONS = {".fif", ".set", ".edf", ".bdf", ".vhdr", ".cnt", ".cdt", ".xdf", ".mff"}
GCS_ALLOWED_SIDECAR_EXTENSIONS = {".dpa", ".cef", ".ceo", ".xml", ".bin", ".vmrk", ".eeg", ".fdt"}
GCS_VISIBLE_ARCHIVE_EXTENSIONS = {".zip", ".tgz"}


class DatasetConflictError(Exception):
    """Raised when uploading files that already exist in GCS with `allow_overwrite=False`."""

    def __init__(self, conflicting_paths: list[str]):
        self.conflicting_paths = list(conflicting_paths)
        super().__init__(
            f"{len(self.conflicting_paths)} file(s) already exist in GCS."
        )
RESUMABLE_THRESHOLD_BYTES = 32 * 1024 * 1024
MAX_UPLOAD_BATCH_FILES = 1000
MAX_UPLOAD_FILE_BYTES = 10 * 1024 * 1024 * 1024
DEFAULT_SIGNED_URL_EXPIRATION_SECONDS = 900


def get_gcs_data_bucket() -> Optional[str]:
    """Return configured GCS dataset bucket name, or None when using local filesystem."""
    bucket = os.environ.get("GCS_DATA_BUCKET", "").strip()
    return bucket or None


def get_gcs_data_prefix() -> str:
    """Return normalized object key prefix for datasets inside `GCS_DATA_BUCKET`."""
    return os.environ.get("GCS_DATA_PREFIX", GCS_DATA_PREFIX_DEFAULT).strip().strip("/")


def validate_upload_relative_path(rel_path: str) -> str:
    """Validate and normalize a client-supplied dataset relative path."""
    if not isinstance(rel_path, str):
        raise ValueError("Relative path must be a string.")
    if "\x00" in rel_path or "\\" in rel_path or rel_path.startswith("/"):
        raise ValueError(f"Disallowed relative path: {rel_path!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in rel_path):
        raise ValueError(f"Disallowed control character in relative path: {rel_path!r}")
    clean = rel_path.strip()
    if not clean:
        raise ValueError("Relative path cannot be empty.")
    if len(clean) > 512:
        raise ValueError("Relative path exceeds maximum length (512).")
    parts = clean.split("/")
    for part in parts:
        if part != part.strip():
            raise ValueError(f"Disallowed leading/trailing whitespace in segment {part!r} of {rel_path!r}")
        if part in {"", ".", ".."} or part.startswith("."):
            raise ValueError(f"Disallowed path segment {part!r} in {rel_path!r}")
    normalized = posixpath.normpath(clean)
    if normalized in {"", ".", ".."} or normalized.startswith("../") or normalized.startswith("/"):
        raise ValueError(f"Disallowed normalized path: {rel_path!r}")
    return normalized


def _validate_content_type(raw_ct: Any) -> str:
    """Validate HTTP Content-Type header value against control-char/CRLF injection."""
    if raw_ct is None:
        return "application/octet-stream"
    if not isinstance(raw_ct, str):
        raise ValueError("Content-Type must be a string.")
    cleaned = raw_ct.strip()
    if not cleaned:
        return "application/octet-stream"
    if len(cleaned) > 255 or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"Invalid Content-Type header: {raw_ct!r}")
    return cleaned


def validate_dataset_prefix(dataset_prefix: Optional[str]) -> Optional[str]:
    """Validate an optional dataset folder prefix, returning None when omitted/blank."""
    if dataset_prefix is None:
        return None
    stripped = dataset_prefix.strip()
    if not stripped:
        return None
    return validate_upload_relative_path(stripped)


def _is_visible_gcs_dataset_file(filename: str) -> bool:
    lower = filename.lower()
    if lower.endswith(".tar.gz"):
        return True
    _, ext = posixpath.splitext(lower)
    return ext in GCS_VISIBLE_EEG_EXTENSIONS or ext in GCS_VISIBLE_ARCHIVE_EXTENSIONS


def list_gcs_data_tree(
    bucket_name: str,
    prefix: str = GCS_DATA_PREFIX_DEFAULT,
    client: Any = None,
) -> list[dict[str, Any]]:
    """
    Build a nested `browseData` tree directly from the GCS List Objects API,
    avoiding GCS FUSE metadata cache lag after browser uploads.
    """
    if client is None:
        client = get_default_gcs_client()

    clean_prefix = (prefix or "").strip().strip("/")
    list_prefix = f"{clean_prefix}/" if clean_prefix else ""
    blobs = client.bucket(bucket_name).list_blobs(prefix=list_prefix)

    dirs: dict[str, dict[str, Any]] = {"": {"subdirs": set(), "files": [], "markers": set()}}

    def _ensure_dir(dir_path: str) -> dict[str, Any]:
        if dir_path in dirs:
            return dirs[dir_path]
        parent = posixpath.dirname(dir_path) if "/" in dir_path else ""
        parent_entry = _ensure_dir(parent)
        parent_entry["subdirs"].add(posixpath.basename(dir_path))
        entry = {"subdirs": set(), "files": [], "markers": set()}
        dirs[dir_path] = entry
        return entry

    for blob in blobs:
        raw_name = getattr(blob, "name", "") or ""
        if not raw_name or raw_name.endswith("/"):
            continue
        rel = raw_name[len(list_prefix) :] if list_prefix and raw_name.startswith(list_prefix) else raw_name
        rel = rel.strip("/")
        if not rel:
            continue
        parts = rel.split("/")
        if any(not p or p in {".", ".."} or p.startswith(".") for p in parts):
            continue

        filename = parts[-1]
        parent_dir = "/".join(parts[:-1])
        dir_entry = _ensure_dir(parent_dir)

        if filename == "dataset_description.json":
            dir_entry["markers"].add("dataset_description.json")

        if _is_visible_gcs_dataset_file(filename):
            size_val = getattr(blob, "size", 0)
            dir_entry["files"].append(
                {
                    "name": filename,
                    "path": rel,
                    "type": "file",
                    "size": int(size_val or 0),
                }
            )

    def _build_nodes(dir_path: str) -> list[dict[str, Any]]:
        entry = dirs[dir_path]
        dir_nodes: list[dict[str, Any]] = []
        for sub_name in sorted(entry["subdirs"]):
            sub_path = f"{dir_path}/{sub_name}" if dir_path else sub_name
            sub_entry = dirs[sub_path]
            children = _build_nodes(sub_path)
            is_bids = (
                "dataset_description.json" in sub_entry["markers"]
                or any(d.startswith("sub-") for d in sub_entry["subdirs"])
            )
            if is_bids or children:
                dir_nodes.append(
                    {
                        "name": sub_name,
                        "path": sub_path,
                        "type": "directory",
                        "is_bids": is_bids,
                        "children": children,
                    }
                )
        file_nodes = sorted(entry["files"], key=lambda item: item["name"])
        combined = dir_nodes + file_nodes
        combined.sort(key=lambda item: item["name"])
        return combined

    return _build_nodes("")


def _resolve_signing_kwargs(credentials: Any = None) -> dict[str, Any]:
    """
    Resolve GCS V4 URL signing kwargs.

    When local private-key signing credentials are loaded (without an explicit
    `GCS_SIGNING_SERVICE_ACCOUNT` override), pass `credentials` directly so URLs
    are signed offline without an IAM `signBlob` RPC. Otherwise, use keyless IAM
    `signBlob` via `(service_account_email, access_token)` for Cloud Run / GCE /
    impersonated ADC credentials.
    """
    if credentials is None:
        import google.auth

        credentials, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )

    explicit_sa = os.environ.get("GCS_SIGNING_SERVICE_ACCOUNT", "").strip()
    if (
        not explicit_sa
        and getattr(credentials, "signer", None) is not None
        and getattr(credentials, "signer_email", None)
    ):
        return {"credentials": credentials}

    if not getattr(credentials, "valid", False) or not getattr(credentials, "token", None):
        if hasattr(credentials, "refresh"):
            from google.auth.transport.requests import Request

            credentials.refresh(Request())

    sa_email = explicit_sa or getattr(credentials, "service_account_email", None)
    token = getattr(credentials, "token", None)
    if (
        isinstance(sa_email, str)
        and "@" in sa_email
        and sa_email != "default"
        and isinstance(token, str)
        and token
    ):
        return {
            "service_account_email": sa_email,
            "access_token": token,
        }
    return {"credentials": credentials}


def generate_upload_urls(
    bucket_name: str,
    files: list[dict[str, Any]],
    dataset_prefix: Optional[str] = None,
    prefix: str = GCS_DATA_PREFIX_DEFAULT,
    expiration_seconds: int = DEFAULT_SIGNED_URL_EXPIRATION_SECONDS,
    allow_overwrite: bool = False,
    client: Any = None,
    credentials: Any = None,
) -> dict[str, Any]:
    """Generate V4 Signed URLs (standard PUT or RESUMABLE session start) for dataset uploads."""
    if not files:
        raise ValueError("At least one file descriptor is required.")
    if len(files) > MAX_UPLOAD_BATCH_FILES:
        raise ValueError(
            f"Too many files in one request ({len(files)} > {MAX_UPLOAD_BATCH_FILES})."
        )

    clean_dataset_prefix = validate_dataset_prefix(dataset_prefix)
    clean_prefix = (prefix or "").strip().strip("/")

    seen_dest_paths: set[str] = set()
    validated_specs: list[tuple[str, str, bool, str]] = []

    for spec in files:
        rel = validate_upload_relative_path(spec.get("relative_path", ""))
        size_bytes = spec.get("size_bytes")
        if size_bytes is not None:
            if not isinstance(size_bytes, int) or isinstance(size_bytes, bool) or size_bytes < 0:
                raise ValueError(f"Invalid size_bytes for {rel}: {size_bytes!r}")
            if size_bytes > MAX_UPLOAD_FILE_BYTES:
                raise ValueError(
                    f"File {rel} exceeds maximum allowed size ({MAX_UPLOAD_FILE_BYTES} bytes)."
                )

        dest_rel_path = f"{clean_dataset_prefix}/{rel}" if clean_dataset_prefix else rel
        if dest_rel_path in seen_dest_paths:
            raise ValueError(f"Duplicate relative upload path in batch: {dest_rel_path!r}")
        seen_dest_paths.add(dest_rel_path)

        object_name = f"{clean_prefix}/{dest_rel_path}" if clean_prefix else dest_rel_path
        explicit_resumable = spec.get("resumable")
        if explicit_resumable is not None:
            use_resumable = bool(explicit_resumable)
        else:
            use_resumable = (
                size_bytes is not None and size_bytes >= RESUMABLE_THRESHOLD_BYTES
            )

        content_type = _validate_content_type(spec.get("content_type"))
        validated_specs.append((dest_rel_path, object_name, use_resumable, content_type))

    if client is None:
        client = get_default_gcs_client()

    signing_kwargs = _resolve_signing_kwargs(credentials=credentials)
    bucket = client.bucket(bucket_name)

    if not allow_overwrite:
        conflicts: list[str] = []
        for dest_rel_path, object_name, _, _ in validated_specs:
            blob = bucket.blob(object_name)
            exists_fn = getattr(blob, "exists", None)
            if callable(exists_fn) and exists_fn():
                conflicts.append(dest_rel_path)
        if conflicts:
            raise DatasetConflictError(conflicts)

    uploads: list[dict[str, Any]] = []
    length_range = f"0,{MAX_UPLOAD_FILE_BYTES}"
    for dest_rel_path, object_name, use_resumable, content_type in validated_specs:
        blob = bucket.blob(object_name)
        signed_headers = {"x-goog-content-length-range": length_range}
        if use_resumable:
            signed_headers["x-goog-resumable"] = "start"
        signed_url = blob.generate_signed_url(
            version="v4",
            expiration=timedelta(seconds=expiration_seconds),
            method="RESUMABLE" if use_resumable else "PUT",
            content_type=content_type,
            headers=signed_headers,
            **signing_kwargs,
        )

        required_headers = (
            {
                "Content-Type": content_type,
                "x-goog-content-length-range": length_range,
                "x-goog-resumable": "start",
            }
            if use_resumable
            else {
                "Content-Type": content_type,
                "x-goog-content-length-range": length_range,
            }
        )
        uploads.append(
            {
                "relative_path": dest_rel_path,
                "object_name": object_name,
                "gcs_uri": f"gs://{bucket_name}/{object_name}",
                "upload_url": signed_url,
                "method": "POST" if use_resumable else "PUT",
                "resumable": use_resumable,
                "required_headers": required_headers,
            }
        )

    return {
        "bucket": bucket_name,
        "prefix": clean_prefix,
        "expires_in_seconds": expiration_seconds,
        "uploads": uploads,
    }
