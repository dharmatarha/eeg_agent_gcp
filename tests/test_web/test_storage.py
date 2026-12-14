"""Unit tests for RunArtifactStore (LocalArtifactStore and GcsArtifactStore)."""

from types import SimpleNamespace
import pytest

from src.web.storage import (
    GcsArtifactStore,
    LocalArtifactStore,
    get_artifact_store,
)


class _FakeBlob:
    def __init__(self, store_dict: dict[str, bytes], name: str):
        self._store = store_dict
        self.name = name

    def upload_from_string(self, data: bytes, content_type: str = "") -> None:
        self._store[self.name] = bytes(data)

    def download_as_bytes(self) -> bytes:
        if self.name not in self._store:
            raise FileNotFoundError(self.name)
        return self._store[self.name]

    def exists(self) -> bool:
        return self.name in self._store

    def delete(self) -> None:
        self._store.pop(self.name, None)


class _FakeBucket:
    def __init__(self, objects: dict[str, bytes]):
        self._objects = objects

    def blob(self, name: str) -> _FakeBlob:
        return _FakeBlob(self._objects, name)

    def list_blobs(self, prefix: str = ""):
        return [
            SimpleNamespace(
                name=k,
                delete=lambda k=k: self._objects.pop(k, None),
            )
            for k in sorted(list(self._objects.keys()))
            if k.startswith(prefix)
        ]


class _FakeGcsClient:
    def __init__(self):
        self.buckets: dict[str, dict[str, bytes]] = {}

    def bucket(self, name: str) -> _FakeBucket:
        return _FakeBucket(self.buckets.setdefault(name, {}))


def test_local_artifact_store_roundtrip_and_confinement(tmp_path):
    store = LocalArtifactStore(str(tmp_path / "output"))
    run_id = "run_20261214_150000_abcd"

    store.write_text(run_id, "final_report.md", "# Report")
    store.write_bytes(run_id, "plot_1.png", b"\x89PNG", content_type="image/png")

    assert store.exists(run_id, "final_report.md") is True
    assert store.read_text(run_id, "final_report.md") == "# Report"
    assert store.read_bytes(run_id, "plot_1.png") == b"\x89PNG"
    assert store.list_files(run_id) == ["final_report.md", "plot_1.png"]

    for bad_run in ("../etc", "a/b", ""):
        with pytest.raises(ValueError):
            store.write_text(bad_run, "x.txt", "no")

    for bad_file in ("../escape.txt", "/etc/passwd", "sub/../x.txt", "a\\b.txt"):
        with pytest.raises(ValueError):
            store.write_text(run_id, bad_file, "no")

    assert store.delete_run_artifacts(run_id) == 1
    assert store.exists(run_id, "final_report.md") is False


def test_gcs_artifact_store_roundtrip_and_confinement():
    client = _FakeGcsClient()
    store = GcsArtifactStore("test-bucket", prefix="output", client=client)
    run_id = "run_20261214_150000_efgh"

    uri = store.write_text(run_id, "run_memory.json", '{"ok": true}')
    assert uri == f"gs://test-bucket/output/{run_id}/run_memory.json"
    store.write_bytes(run_id, "plot_1.png", b"pngbytes", content_type="image/png")

    assert store.exists(run_id, "run_memory.json") is True
    assert store.read_text(run_id, "run_memory.json") == '{"ok": true}'
    assert store.read_bytes(run_id, "plot_1.png") == b"pngbytes"
    assert store.list_files(run_id) == ["plot_1.png", "run_memory.json"]

    for bad_file in ("../secret", "/abs/path", "foo\\bar"):
        with pytest.raises(ValueError):
            store.read_bytes(run_id, bad_file)

    assert store.delete_run_artifacts(run_id) == 2
    assert store.list_files(run_id) == []


def test_get_artifact_store_selects_backend(monkeypatch, tmp_path):
    monkeypatch.delenv("GCS_OUTPUT_BUCKET", raising=False)
    local_store = get_artifact_store(str(tmp_path))
    assert isinstance(local_store, LocalArtifactStore)

    monkeypatch.setenv("GCS_OUTPUT_BUCKET", "my-eeg-bucket")
    gcs_store = get_artifact_store(str(tmp_path))
    assert isinstance(gcs_store, GcsArtifactStore)
    assert gcs_store.bucket_name == "my-eeg-bucket"
