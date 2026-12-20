"""Unit tests for RunArtifactStore (LocalArtifactStore and GcsArtifactStore)."""

from types import SimpleNamespace
import base64
import pytest

from src.web.storage import (
    GcsArtifactStore,
    LocalArtifactStore,
    decode_base64_image,
    get_artifact_store,
    is_gcs_output_enabled,
    make_plot_artifact_ref,
    parse_plot_artifact_ref,
)


class NotFound(Exception):
    pass


class _FakeBlob:
    def __init__(self, store_dict: dict[str, bytes], content_types: dict[str, str], name: str):
        self._store = store_dict
        self._content_types = content_types
        self.name = name

    def upload_from_string(self, data: bytes, content_type: str = "") -> None:
        self._store[self.name] = bytes(data)
        self._content_types[self.name] = content_type

    def download_as_bytes(self) -> bytes:
        if self.name not in self._store:
            raise NotFound(self.name)
        return self._store[self.name]

    def exists(self) -> bool:
        return self.name in self._store

    def delete(self) -> None:
        if self.name not in self._store:
            raise NotFound(self.name)
        self._store.pop(self.name, None)


class _FakeBucket:
    def __init__(self, objects: dict[str, bytes], content_types: dict[str, str]):
        self._objects = objects
        self._content_types = content_types

    def blob(self, name: str) -> _FakeBlob:
        return _FakeBlob(self._objects, self._content_types, name)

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
        self.content_types: dict[str, dict[str, str]] = {}

    def bucket(self, name: str) -> _FakeBucket:
        return _FakeBucket(
            self.buckets.setdefault(name, {}),
            self.content_types.setdefault(name, {}),
        )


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


def test_local_list_artifacts_categories_and_slice(tmp_path):
    from src.web.storage import classify_artifact_category

    store = LocalArtifactStore(str(tmp_path / "output"))
    run_id = "run_20261220_artifacts"
    store.write_text(run_id, "qc_summary.csv", "subject,bad\nsub-01,0\n" * 10)
    store.write_text(run_id, "analysis_notebook.ipynb", '{"nbformat": 4}')
    store.write_bytes(run_id, "sub-01_evo.fif", b"\x00\x01\x02")
    store.write_bytes(run_id, "nested/plot.png", b"\x89PNG")

    artifacts = store.list_artifacts(run_id)
    by_path = {a["path"]: a for a in artifacts}
    assert by_path["qc_summary.csv"]["category"] == "table"
    assert by_path["analysis_notebook.ipynb"]["category"] == "code"
    assert by_path["sub-01_evo.fif"]["category"] == "eeg_derivative"
    assert by_path["nested/plot.png"]["category"] == "plot"
    assert classify_artifact_category("foo.tsv") == "table"
    assert classify_artifact_category("foo.unknown") == "other"

    chunk, total, truncated = store.read_bytes_slice(run_id, "qc_summary.csv", max_bytes=20)
    assert len(chunk) == 20
    assert total > 20
    assert truncated is True
    assert store.generate_download_url(run_id, "qc_summary.csv") is None


def test_gcs_artifact_store_list_artifacts_and_signed_download():
    client = _FakeGcsClient()
    store = GcsArtifactStore(bucket_name="my-out", client=client)
    run_id = "run_gcs_art"
    store.write_text(run_id, "stats.tsv", "cond\tp\nA\t0.01\n")

    items = store.list_artifacts(run_id)
    assert len(items) == 1
    assert items[0]["path"] == "stats.tsv"
    assert items[0]["category"] == "table"

    # Inject generate_signed_url onto _FakeBlob via monkeypatch on class
    _FakeBlob.generate_signed_url = lambda self, **kw: f"https://signed.example/{self.name}?disp={kw.get('response_disposition')}"
    try:
        url = store.generate_download_url(run_id, "stats.tsv")
        assert url and "stats.tsv" in url and "attachment" in url
    finally:
        delattr(_FakeBlob, "generate_signed_url")

    with pytest.raises(FileNotFoundError):
        store.generate_download_url(run_id, "missing.tsv")


def test_gcs_artifact_store_roundtrip_and_confinement():
    client = _FakeGcsClient()
    store = GcsArtifactStore("test-bucket", prefix="output", client=client)
    run_id = "run_20261214_150000_efgh"

    uri = store.write_text(run_id, "run_memory.json", '{"ok": true}')
    assert uri == f"gs://test-bucket/output/{run_id}/run_memory.json"
    store.write_text(run_id, "final_report.md", "# Title")
    store.write_text(run_id, "analysis_pipeline.py", "import mne\n")
    assert client.content_types["test-bucket"][f"output/{run_id}/run_memory.json"] == "application/json; charset=utf-8"
    assert client.content_types["test-bucket"][f"output/{run_id}/final_report.md"] == "text/markdown; charset=utf-8"
    assert client.content_types["test-bucket"][f"output/{run_id}/analysis_pipeline.py"] == "text/x-python; charset=utf-8"

    store.write_bytes(run_id, "plot_1.png", b"pngbytes", content_type="image/png")

    assert store.exists(run_id, "run_memory.json") is True
    assert store.read_text(run_id, "run_memory.json") == '{"ok": true}'
    assert store.read_bytes(run_id, "plot_1.png") == b"pngbytes"
    assert store.list_files(run_id) == [
        "analysis_pipeline.py",
        "final_report.md",
        "plot_1.png",
        "run_memory.json",
    ]

    with pytest.raises(FileNotFoundError):
        store.read_text(run_id, "missing.txt")
    with pytest.raises(FileNotFoundError):
        store.read_bytes(run_id, "missing.png")

    for bad_file in ("../secret", "/abs/path", "foo\\bar"):
        with pytest.raises(ValueError):
            store.read_bytes(run_id, bad_file)

    assert store.delete_run_artifacts(run_id) == 4
    assert store.list_files(run_id) == []


def test_get_artifact_store_selects_backend(monkeypatch, tmp_path):
    monkeypatch.delenv("GCS_OUTPUT_BUCKET", raising=False)
    assert is_gcs_output_enabled() is False
    local_store = get_artifact_store(str(tmp_path))
    assert isinstance(local_store, LocalArtifactStore)

    monkeypatch.setenv("GCS_OUTPUT_BUCKET", "my-eeg-bucket")
    assert is_gcs_output_enabled() is True
    gcs_store = get_artifact_store(str(tmp_path))
    assert isinstance(gcs_store, GcsArtifactStore)
    assert gcs_store.bucket_name == "my-eeg-bucket"


def test_plot_artifact_ref_and_base64_helpers():
    ref = make_plot_artifact_ref("plot_1.png")
    assert ref == "artifact:plot_1.png"
    assert parse_plot_artifact_ref(ref) == "plot_1.png"
    assert parse_plot_artifact_ref("raw_base64_string") is None
    assert parse_plot_artifact_ref(None) is None

    with pytest.raises(ValueError):
        make_plot_artifact_ref("../plot.png")
    with pytest.raises(ValueError):
        parse_plot_artifact_ref("artifact:../plot.png")

    raw = b"\x89PNG\r\n"
    encoded = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    assert decode_base64_image(encoded) == raw
    with pytest.raises(Exception):
        decode_base64_image("not!valid!base64!")


def test_gcs_client_cache_and_plot_dedup_cache(monkeypatch):
    from unittest.mock import MagicMock
    from src.web.storage import (
        clear_uploaded_plot_cache,
        get_default_gcs_client,
        is_plot_already_uploaded,
        make_iteration_plot_filename,
        record_uploaded_plot,
        reset_gcs_client_cache,
    )

    reset_gcs_client_cache()
    mock_client_cls = MagicMock(side_effect=[object(), object()])
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("google.cloud.storage.Client", mock_client_cls)
        c1 = get_default_gcs_client()
        c2 = get_default_gcs_client()
        assert c1 is c2
        assert mock_client_cls.call_count == 1
        reset_gcs_client_cache()
        c3 = get_default_gcs_client()
        assert c3 is not c1
        assert mock_client_cls.call_count == 2
    reset_gcs_client_cache()

    assert make_iteration_plot_filename(1, 1) == "plot_1.png"
    assert make_iteration_plot_filename(2, 3) == "plot_iter2_3.png"

    clear_uploaded_plot_cache("run_dedup")
    data = b"\x89PNG-bytes"
    assert is_plot_already_uploaded("run_dedup", "plot_1.png", data) is False
    record_uploaded_plot("run_dedup", "plot_1.png", data)
    assert is_plot_already_uploaded("run_dedup", "plot_1.png", data) is True
    assert is_plot_already_uploaded("run_dedup", "plot_1.png", b"other") is False
    clear_uploaded_plot_cache("run_dedup")
    assert is_plot_already_uploaded("run_dedup", "plot_1.png", data) is False
