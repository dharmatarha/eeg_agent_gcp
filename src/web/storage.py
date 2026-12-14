"""Artifact storage abstraction supporting local disk and Google Cloud Storage."""

from abc import ABC, abstractmethod
import os
import posixpath
import shutil
from typing import Any, Optional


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


class RunArtifactStore(ABC):
    """Interface for storing and reading per-run output artifacts."""

    @abstractmethod
    def write_text(self, run_id: str, filename: str, content: str) -> str:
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

    def write_text(self, run_id: str, filename: str, content: str) -> str:
        path = self._resolve_file(run_id, filename)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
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
        with open(path, "wb") as f:
            f.write(data)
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
                rel = os.path.relpath(full, run_dir).replace("\\", "/").replace(os.sep, "/")
                found.append(rel)
        return sorted(found)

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
        if self._client is None:
            from google.cloud import storage

            self._client = storage.Client()
        return self._client.bucket(self.bucket_name)

    def _run_prefix(self, run_id: str) -> str:
        clean_id = _validate_run_id(run_id)
        return f"{self.prefix}/{clean_id}/" if self.prefix else f"{clean_id}/"

    def _blob_name(self, run_id: str, filename: str) -> str:
        return f"{self._run_prefix(run_id)}{_validate_rel_path(filename)}"

    def write_text(self, run_id: str, filename: str, content: str) -> str:
        blob_name = self._blob_name(run_id, filename)
        blob = self._get_bucket().blob(blob_name)
        blob.upload_from_string(content.encode("utf-8"), content_type="text/plain; charset=utf-8")
        return f"gs://{self.bucket_name}/{blob_name}"

    def read_text(self, run_id: str, filename: str) -> str:
        blob_name = self._blob_name(run_id, filename)
        blob = self._get_bucket().blob(blob_name)
        return blob.download_as_bytes().decode("utf-8")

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
        return blob.download_as_bytes()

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
                files.append(name[len(run_prefix) :])
        return sorted(files)

    def delete_run_artifacts(self, run_id: str) -> int:
        run_prefix = self._run_prefix(run_id)
        bucket = self._get_bucket()
        blobs = list(bucket.list_blobs(prefix=run_prefix))
        for blob in blobs:
            blob.delete()
        return len(blobs)


def get_artifact_store(output_dir: Optional[str] = None) -> RunArtifactStore:
    """Return `GcsArtifactStore` when `GCS_OUTPUT_BUCKET` is set, else `LocalArtifactStore`."""
    gcs_bucket = os.environ.get("GCS_OUTPUT_BUCKET", "").strip()
    if gcs_bucket:
        return GcsArtifactStore(bucket_name=gcs_bucket)
    if not output_dir:
        project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        output_dir = os.path.join(project_root, "output")
    return LocalArtifactStore(output_dir)
