"""Artifact storage abstraction supporting local disk and Google Cloud Storage."""

from abc import ABC, abstractmethod
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import mimetypes
import os
import posixpath
import re
import shutil
import threading
from typing import Any, Optional

PLOT_ARTIFACT_PREFIX = "artifact:"

_GCS_CLIENT_LOCK = threading.Lock()
_DEFAULT_GCS_CLIENT: Any = None

_UPLOADED_PLOT_LOCK = threading.Lock()
_UPLOADED_PLOT_HASHES: dict[str, dict[str, str]] = {}


def _validate_run_id(run_id: str) -> str:
    """Ensure a run_id is a non-empty single path segment without traversal."""
    if not isinstance(run_id, str):
        raise ValueError("Invalid run_id.")
    clean = run_id.strip()
    if not clean or clean in {".", ".."} or "/" in clean or "\\" in clean or "\x00" in clean:
        raise ValueError(f"Invalid run_id: {run_id!r}")
    return clean


def _validate_rel_path(filename: str) -> str:
    """Validate a relative artifact path inside a run folder, blocking traversal."""
    if not isinstance(filename, str):
        raise ValueError("Artifact filename must be a string.")
    if "\x00" in filename or "\\" in filename or filename.startswith("/"):
        raise ValueError(f"Disallowed artifact path: {filename!r}")
    clean = filename.strip()
    if not clean:
        raise ValueError("Artifact filename cannot be empty.")
    parts = clean.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"Disallowed artifact path: {filename!r}")
    return posixpath.normpath(clean)


def make_plot_artifact_ref(filename: str) -> str:
    """Create a lightweight artifact reference string (`artifact:<filename>`) for a saved plot."""
    if not isinstance(filename, str):
        raise ValueError("Plot filename must be a string.")
    clean = filename.strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean or "\x00" in clean:
        raise ValueError(f"Invalid plot filename: {filename!r}")
    return f"{PLOT_ARTIFACT_PREFIX}{clean}"


def parse_plot_artifact_ref(value: Any) -> Optional[str]:
    """Return the validated filename if `value` is an `artifact:<filename>` reference."""
    if not isinstance(value, str) or not value.startswith(PLOT_ARTIFACT_PREFIX):
        return None
    filename = value[len(PLOT_ARTIFACT_PREFIX) :].strip()
    if not filename or "/" in filename or "\\" in filename or ".." in filename or "\x00" in filename:
        raise ValueError(f"Invalid plot artifact reference: {value!r}")
    return filename


def decode_base64_image(img_b64: str) -> bytes:
    """Decode a raw or `data:image/...;base64,` prefixed base64 image string into bytes."""
    if not isinstance(img_b64, str):
        raise ValueError("Base64 image payload must be a string.")
    cleaned = re.sub(r"^data:image/[^;]+;base64,", "", img_b64.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", "", cleaned)
    if not cleaned:
        raise ValueError("Empty base64 image payload.")
    return base64.b64decode(cleaned, validate=True)


def make_iteration_plot_filename(iteration: int, plot_number: int) -> str:
    """Return canonical plot filename (`plot_<n>.png` or `plot_iter<k>_<n>.png`)."""
    return f"plot_{plot_number}.png" if iteration <= 1 else f"plot_iter{iteration}_{plot_number}.png"


def compute_plot_sha256(data: bytes) -> str:
    """Compute SHA-256 hex digest for plot bytes."""
    return hashlib.sha256(data).hexdigest()


def record_uploaded_plot(run_id: str, filename: str, data: bytes) -> None:
    """Record a plot filename and content digest as already persisted for `run_id`."""
    digest = compute_plot_sha256(data)
    with _UPLOADED_PLOT_LOCK:
        _UPLOADED_PLOT_HASHES.setdefault(run_id, {})[filename] = digest


def is_plot_already_uploaded(run_id: str, filename: str, data: bytes) -> bool:
    """Return True if the exact plot bytes were already persisted under `(run_id, filename)`."""
    digest = compute_plot_sha256(data)
    with _UPLOADED_PLOT_LOCK:
        return _UPLOADED_PLOT_HASHES.get(run_id, {}).get(filename) == digest


def clear_uploaded_plot_cache(run_id: Optional[str] = None) -> None:
    """Clear tracked uploaded plot hashes for one run or all runs."""
    with _UPLOADED_PLOT_LOCK:
        if run_id is not None:
            _UPLOADED_PLOT_HASHES.pop(run_id, None)
        else:
            _UPLOADED_PLOT_HASHES.clear()


def get_default_gcs_client() -> Any:
    """Lazily instantiate and cache a thread-safe default `google.cloud.storage.Client`."""
    global _DEFAULT_GCS_CLIENT
    with _GCS_CLIENT_LOCK:
        if _DEFAULT_GCS_CLIENT is None:
            from google.cloud import storage

            _DEFAULT_GCS_CLIENT = storage.Client()
        return _DEFAULT_GCS_CLIENT


def reset_gcs_client_cache() -> None:
    """Clear the cached default GCS client (intended for unit tests)."""
    global _DEFAULT_GCS_CLIENT
    with _GCS_CLIENT_LOCK:
        _DEFAULT_GCS_CLIENT = None


def _infer_text_content_type(filename: str) -> str:
    """Return an explicit UTF-8 MIME type based on text artifact extension."""
    ext = posixpath.splitext(filename.lower())[1]
    return {
        ".md": "text/markdown; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".ipynb": "application/x-ipynb+json; charset=utf-8",
        ".py": "text/x-python; charset=utf-8",
        ".csv": "text/csv; charset=utf-8",
        ".tsv": "text/tab-separated-values; charset=utf-8",
    }.get(ext, "text/plain; charset=utf-8")


def infer_artifact_content_type(filename: str) -> str:
    """Return a best-effort MIME content type for any artifact filename."""
    ext = posixpath.splitext(filename.lower())[1]
    explicit = {
        ".md": "text/markdown; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".ipynb": "application/x-ipynb+json; charset=utf-8",
        ".py": "text/x-python; charset=utf-8",
        ".csv": "text/csv; charset=utf-8",
        ".tsv": "text/tab-separated-values; charset=utf-8",
        ".txt": "text/plain; charset=utf-8",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".svg": "image/svg+xml",
        ".pdf": "application/pdf",
        ".parquet": "application/vnd.apache.parquet",
        ".fif": "application/octet-stream",
        ".npz": "application/octet-stream",
        ".npy": "application/octet-stream",
    }
    if ext in explicit:
        return explicit[ext]
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


def classify_artifact_category(rel_path: str) -> str:
    """Classify an artifact path into a researcher-facing UI category."""
    ext = posixpath.splitext((rel_path or "").lower())[1]
    if ext in {".csv", ".tsv", ".parquet"}:
        return "table"
    if ext in {".py", ".ipynb"}:
        return "code"
    if ext in {".md", ".json", ".txt"}:
        return "report"
    if ext in {".png", ".jpg", ".jpeg", ".webp", ".svg", ".pdf"}:
        return "plot"
    if ext in {".fif", ".set", ".fdt", ".edf", ".bdf", ".h5", ".hdf5", ".npz", ".npy", ".pkl"}:
        return "eeg_derivative"
    return "other"


def _is_gcs_not_found(exc: Exception) -> bool:
    """Return True if an exception represents a missing GCS object."""
    if isinstance(exc, FileNotFoundError):
        return True
    try:
        from google.api_core.exceptions import NotFound

        if isinstance(exc, NotFound):
            return True
    except ImportError:
        pass
    return type(exc).__name__ == "NotFound"


class RunArtifactStore(ABC):
    """Interface for storing and reading per-run output artifacts."""

    @abstractmethod
    def write_text(
        self,
        run_id: str,
        filename: str,
        content: str,
        content_type: Optional[str] = None,
    ) -> str:
        """Persist UTF-8 text and return an identifier/URI."""

    @abstractmethod
    def read_text(self, run_id: str, filename: str) -> str:
        """Read UTF-8 text for an artifact."""

    @abstractmethod
    def write_bytes(
        self,
        run_id: str,
        filename: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> str:
        """Persist binary artifact bytes and return an identifier/URI."""

    @abstractmethod
    def read_bytes(self, run_id: str, filename: str) -> bytes:
        """Read binary artifact bytes."""

    @abstractmethod
    def exists(self, run_id: str, filename: str) -> bool:
        """Return whether the artifact exists."""

    @abstractmethod
    def list_files(self, run_id: str) -> list[str]:
        """Return sorted relative filenames stored for `run_id`."""

    @abstractmethod
    def list_artifacts(self, run_id: str) -> list[dict]:
        """Return structured artifact descriptors stored for `run_id`."""

    def read_bytes_slice(
        self, run_id: str, rel_path: str, max_bytes: int = 65536
    ) -> tuple[bytes, int, bool]:
        """Read up to `max_bytes` from an artifact, returning `(data, total_size, truncated)`."""
        raw = self.read_bytes(run_id, rel_path)
        total = len(raw)
        if total <= max_bytes:
            return raw, total, False
        return raw[:max_bytes], total, True

    def generate_download_url(
        self, run_id: str, rel_path: str, expiration_seconds: int = 300
    ) -> Optional[str]:
        """Return a direct download URL (e.g., GCS V4 signed URL), or None for local disk."""
        return None

    def resolve_local_artifact_path(self, run_id: str, rel_path: str) -> Optional[str]:
        """Return a confined local filesystem path for direct FileResponse serving, if local."""
        return None

    @abstractmethod
    def list_run_ids(self) -> list[str]:
        """Return sorted valid run IDs present in this artifact store."""

    @abstractmethod
    def delete_run_artifacts(self, run_id: str) -> int:
        """Delete all stored artifacts for `run_id`, returning count/status."""


class LocalArtifactStore(RunArtifactStore):
    """Filesystem-backed `RunArtifactStore` confined strictly within `base_dir`."""

    def __init__(self, base_dir: str):
        self.base_dir = os.path.realpath(os.path.abspath(base_dir))

    def _resolve_run_dir(self, run_id: str) -> str:
        clean_id = _validate_run_id(run_id)
        run_dir = os.path.realpath(os.path.abspath(os.path.join(self.base_dir, clean_id)))
        try:
            contained = os.path.commonpath([self.base_dir, run_dir]) == self.base_dir
        except ValueError:
            contained = False
        if not contained or run_dir == self.base_dir:
            raise ValueError(f"Run path escapes output root: {run_id!r}")
        return run_dir

    def _resolve_file(self, run_id: str, filename: str) -> str:
        run_dir = self._resolve_run_dir(run_id)
        rel = _validate_rel_path(filename)
        target = os.path.realpath(os.path.abspath(os.path.join(run_dir, rel)))
        try:
            contained = os.path.commonpath([run_dir, target]) == run_dir
        except ValueError:
            contained = False
        if not contained or target == run_dir:
            raise ValueError(f"Artifact path escapes run directory: {filename!r}")
        return target

    def write_text(
        self,
        run_id: str,
        filename: str,
        content: str,
        content_type: Optional[str] = None,
    ) -> str:
        path = self._resolve_file(run_id, filename)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(content)
            os.replace(tmp_path, path)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            raise
        return path

    def read_text(self, run_id: str, filename: str) -> str:
        path = self._resolve_file(run_id, filename)
        with open(path, "r", encoding="utf-8") as f:
            return f.read()

    def write_bytes(
        self,
        run_id: str,
        filename: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> str:
        path = self._resolve_file(run_id, filename)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
        try:
            with open(tmp_path, "wb") as f:
                f.write(data)
            os.replace(tmp_path, path)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            raise
        return path

    def read_bytes(self, run_id: str, filename: str) -> bytes:
        path = self._resolve_file(run_id, filename)
        with open(path, "rb") as f:
            return f.read()

    def exists(self, run_id: str, filename: str) -> bool:
        try:
            path = self._resolve_file(run_id, filename)
        except ValueError:
            return False
        return os.path.exists(path)

    def list_files(self, run_id: str) -> list[str]:
        run_dir = self._resolve_run_dir(run_id)
        if not os.path.isdir(run_dir):
            return []
        found: list[str] = []
        for root, _, files in os.walk(run_dir):
            for fname in files:
                full = os.path.join(root, fname)
                if os.path.islink(full):
                    continue
                real_full = os.path.realpath(full)
                try:
                    if os.path.commonpath([run_dir, real_full]) != run_dir:
                        continue
                except ValueError:
                    continue
                rel = os.path.relpath(full, run_dir).replace("\\", "/").replace(os.sep, "/")
                found.append(rel)
        return sorted(found)

    def list_artifacts(self, run_id: str) -> list[dict]:
        run_dir = self._resolve_run_dir(run_id)
        if not os.path.isdir(run_dir):
            return []
        items: list[dict] = []
        for rel in self.list_files(run_id):
            try:
                full = self._resolve_file(run_id, rel)
                stat = os.stat(full)
            except (ValueError, OSError):
                continue
            modified_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
            items.append(
                {
                    "path": rel,
                    "name": posixpath.basename(rel),
                    "size_bytes": int(stat.st_size),
                    "content_type": infer_artifact_content_type(rel),
                    "category": classify_artifact_category(rel),
                    "modified_at": modified_at,
                }
            )
        return items

    def read_bytes_slice(
        self, run_id: str, rel_path: str, max_bytes: int = 65536
    ) -> tuple[bytes, int, bool]:
        path = self._resolve_file(run_id, rel_path)
        total = os.path.getsize(path)
        with open(path, "rb") as f:
            data = f.read(max_bytes)
        return data, int(total), total > max_bytes

    def resolve_local_artifact_path(self, run_id: str, rel_path: str) -> Optional[str]:
        path = self._resolve_file(run_id, rel_path)
        if not os.path.isfile(path):
            return None
        return path

    def list_run_ids(self) -> list[str]:
        if not os.path.isdir(self.base_dir):
            return []
        run_ids: list[str] = []
        for entry in sorted(os.listdir(self.base_dir)):
            full = os.path.join(self.base_dir, entry)
            if not os.path.isdir(full) or os.path.islink(full):
                continue
            try:
                run_ids.append(_validate_run_id(entry))
            except ValueError:
                continue
        return sorted(set(run_ids))

    def delete_run_artifacts(self, run_id: str) -> int:
        run_dir = self._resolve_run_dir(run_id)
        if not os.path.isdir(run_dir):
            return 0
        shutil.rmtree(run_dir)
        return 1


class GcsArtifactStore(RunArtifactStore):
    """Google Cloud Storage `RunArtifactStore` storing objects under `gs://<bucket>/<prefix>/<run_id>/`."""

    def __init__(
        self,
        bucket_name: str,
        prefix: str = "output",
        client: Any = None,
    ):
        clean_bucket = (bucket_name or "").strip()
        if not clean_bucket:
            raise ValueError("bucket_name must be non-empty for GcsArtifactStore.")
        self.bucket_name = clean_bucket
        self.prefix = prefix.strip("/")
        self._client = client

    def _get_bucket(self):
        client = self._client if self._client is not None else get_default_gcs_client()
        return client.bucket(self.bucket_name)

    def _run_prefix(self, run_id: str) -> str:
        clean_id = _validate_run_id(run_id)
        return f"{self.prefix}/{clean_id}/" if self.prefix else f"{clean_id}/"

    def _blob_name(self, run_id: str, filename: str) -> str:
        return f"{self._run_prefix(run_id)}{_validate_rel_path(filename)}"

    def write_text(
        self,
        run_id: str,
        filename: str,
        content: str,
        content_type: Optional[str] = None,
    ) -> str:
        blob_name = self._blob_name(run_id, filename)
        blob = self._get_bucket().blob(blob_name)
        resolved_ct = content_type or _infer_text_content_type(filename)
        blob.upload_from_string(content.encode("utf-8"), content_type=resolved_ct)
        return f"gs://{self.bucket_name}/{blob_name}"

    def read_text(self, run_id: str, filename: str) -> str:
        blob_name = self._blob_name(run_id, filename)
        blob = self._get_bucket().blob(blob_name)
        try:
            return blob.download_as_bytes().decode("utf-8")
        except Exception as e:
            if _is_gcs_not_found(e):
                raise FileNotFoundError(blob_name) from e
            raise

    def write_bytes(
        self,
        run_id: str,
        filename: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> str:
        blob_name = self._blob_name(run_id, filename)
        blob = self._get_bucket().blob(blob_name)
        blob.upload_from_string(data, content_type=content_type)
        return f"gs://{self.bucket_name}/{blob_name}"

    def read_bytes(self, run_id: str, filename: str) -> bytes:
        blob_name = self._blob_name(run_id, filename)
        blob = self._get_bucket().blob(blob_name)
        try:
            return blob.download_as_bytes()
        except Exception as e:
            if _is_gcs_not_found(e):
                raise FileNotFoundError(blob_name) from e
            raise

    def exists(self, run_id: str, filename: str) -> bool:
        try:
            blob_name = self._blob_name(run_id, filename)
        except ValueError:
            return False
        blob = self._get_bucket().blob(blob_name)
        return bool(blob.exists())

    def list_files(self, run_id: str) -> list[str]:
        run_prefix = self._run_prefix(run_id)
        blobs = self._get_bucket().list_blobs(prefix=run_prefix)
        files: list[str] = []
        for blob in blobs:
            name = getattr(blob, "name", "")
            if name.startswith(run_prefix) and len(name) > len(run_prefix):
                rel = name[len(run_prefix) :]
                if not rel.endswith("/"):
                    files.append(rel)
        return sorted(files)

    def list_artifacts(self, run_id: str) -> list[dict]:
        run_prefix = self._run_prefix(run_id)
        blobs = self._get_bucket().list_blobs(prefix=run_prefix)
        items: list[dict] = []
        for blob in blobs:
            name = getattr(blob, "name", "") or ""
            if not name.startswith(run_prefix) or len(name) <= len(run_prefix):
                continue
            rel = name[len(run_prefix) :]
            if rel.endswith("/"):
                continue
            updated = getattr(blob, "updated", None)
            modified_at = updated.isoformat() if hasattr(updated, "isoformat") else None
            size_val = getattr(blob, "size", None)
            content_type = getattr(blob, "content_type", None) or infer_artifact_content_type(rel)
            items.append(
                {
                    "path": rel,
                    "name": posixpath.basename(rel),
                    "size_bytes": int(size_val) if isinstance(size_val, (int, float)) else 0,
                    "content_type": content_type,
                    "category": classify_artifact_category(rel),
                    "modified_at": modified_at,
                }
            )
        items.sort(key=lambda it: it["path"])
        return items

    def read_bytes_slice(
        self, run_id: str, rel_path: str, max_bytes: int = 65536
    ) -> tuple[bytes, int, bool]:
        blob_name = self._blob_name(run_id, rel_path)
        blob = self._get_bucket().blob(blob_name)
        try:
            blob.reload()
            total = int(getattr(blob, "size", 0) or 0)
            if total > max_bytes:
                chunk = blob.download_as_bytes(start=0, end=max_bytes - 1)
                return chunk, total, True
            data = blob.download_as_bytes()
            actual_total = max(total, len(data))
            return data[:max_bytes], actual_total, actual_total > max_bytes
        except Exception as e:
            if _is_gcs_not_found(e):
                raise FileNotFoundError(blob_name) from e
            raise

    def generate_download_url(
        self, run_id: str, rel_path: str, expiration_seconds: int = 300
    ) -> Optional[str]:
        clean_rel = _validate_rel_path(rel_path)
        blob_name = self._blob_name(run_id, clean_rel)
        blob = self._get_bucket().blob(blob_name)
        if not blob.exists():
            raise FileNotFoundError(blob_name)
        basename = posixpath.basename(clean_rel).replace('"', "_")
        return blob.generate_signed_url(
            version="v4",
            expiration=timedelta(seconds=expiration_seconds),
            method="GET",
            response_disposition=f'attachment; filename="{basename}"',
        )

    def list_run_ids(self) -> list[str]:
        base_prefix = f"{self.prefix}/" if self.prefix else ""
        blobs = self._get_bucket().list_blobs(prefix=base_prefix)
        found: set[str] = set()
        for blob in blobs:
            name = getattr(blob, "name", "") or ""
            if not name or (base_prefix and not name.startswith(base_prefix)):
                continue
            rel = name[len(base_prefix) :] if base_prefix else name
            rel = rel.lstrip("/")
            if not rel or "/" not in rel:
                continue
            candidate = rel.split("/", 1)[0]
            try:
                found.add(_validate_run_id(candidate))
            except ValueError:
                continue
        return sorted(found)

    def delete_run_artifacts(self, run_id: str) -> int:
        run_prefix = self._run_prefix(run_id)
        bucket = self._get_bucket()
        blobs = list(bucket.list_blobs(prefix=run_prefix))
        deleted = 0
        for blob in blobs:
            try:
                blob.delete()
                deleted += 1
            except Exception as e:
                if not _is_gcs_not_found(e):
                    raise
        return deleted


def is_gcs_output_enabled() -> bool:
    """Return True when `GCS_OUTPUT_BUCKET` is configured to a non-empty bucket name."""
    return bool(os.environ.get("GCS_OUTPUT_BUCKET", "").strip())


def get_artifact_store(output_dir: Optional[str] = None) -> RunArtifactStore:
    """Return `GcsArtifactStore` when `GCS_OUTPUT_BUCKET` is set, else `LocalArtifactStore`."""
    gcs_bucket = os.environ.get("GCS_OUTPUT_BUCKET", "").strip()
    if gcs_bucket:
        return GcsArtifactStore(bucket_name=gcs_bucket)
    if not output_dir:
        project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        output_dir = os.path.join(project_root, "output")
    return LocalArtifactStore(output_dir)
