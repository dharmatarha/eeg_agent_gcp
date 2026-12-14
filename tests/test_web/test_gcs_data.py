"""Offline unit tests for direct GCS dataset listing and V4 Signed URL uploads."""

from types import SimpleNamespace
import pytest

from src.web.gcs_data import (
    MAX_UPLOAD_FILE_BYTES,
    RESUMABLE_THRESHOLD_BYTES,
    generate_upload_urls,
    list_gcs_data_tree,
    validate_dataset_prefix,
    validate_upload_relative_path,
)


def test_validate_upload_relative_path_and_dataset_prefix():
    assert validate_upload_relative_path("ds004408/sub-01/eeg/a.set") == "ds004408/sub-01/eeg/a.set"
    assert validate_upload_relative_path("sample.fif") == "sample.fif"
    assert validate_dataset_prefix("  ") is None
    assert validate_dataset_prefix("study_a") == "study_a"

    for bad in (
        "",
        "../secret.fif",
        "ds/../secret.fif",
        "/abs/path.fif",
        "bad\\path.fif",
        ".DS_Store",
        "ds/.git/config",
        "sub//a.fif",
        "a\x00b.fif",
    ):
        with pytest.raises(ValueError):
            validate_upload_relative_path(bad)


def test_list_gcs_data_tree_detects_bids_and_filters_hidden():
    blobs = [
        SimpleNamespace(name="datasets/", size=0),
        SimpleNamespace(name="datasets/sample.fif", size=2048),
        SimpleNamespace(name="datasets/.DS_Store", size=128),
        SimpleNamespace(name="datasets/notes.txt", size=64),
        SimpleNamespace(name="datasets/raw_archive.tar.gz", size=4096),
        SimpleNamespace(name="datasets/auditory_bids/dataset_description.json", size=100),
        SimpleNamespace(name="datasets/auditory_bids/sub-01/eeg/sub-01_task-aud_eeg.set", size=8192),
        SimpleNamespace(name="datasets/auditory_bids/sub-01/eeg/sub-01_task-aud_eeg.fdt", size=16384),
        SimpleNamespace(name="datasets/plain/session1.edf", size=1024),
    ]

    class _FakeBucket:
        def __init__(self):
            self.last_prefix = None

        def list_blobs(self, prefix: str = ""):
            self.last_prefix = prefix
            return [b for b in blobs if b.name.startswith(prefix)]

    fake_bucket = _FakeBucket()
    fake_client = SimpleNamespace(bucket=lambda _name: fake_bucket)

    tree = list_gcs_data_tree("test-bucket", prefix="datasets", client=fake_client)
    assert fake_bucket.last_prefix == "datasets/"

    by_name = {node["name"]: node for node in tree}
    assert set(by_name.keys()) == {"auditory_bids", "plain", "raw_archive.tar.gz", "sample.fif"}
    assert by_name["sample.fif"] == {
        "name": "sample.fif",
        "path": "sample.fif",
        "type": "file",
        "size": 2048,
    }
    assert by_name["raw_archive.tar.gz"]["type"] == "file"

    bids_node = by_name["auditory_bids"]
    assert bids_node["is_bids"] is True
    assert bids_node["path"] == "auditory_bids"
    sub01 = bids_node["children"][0]
    assert sub01["name"] == "sub-01"
    eeg_files = sub01["children"][0]["children"]
    assert [f["name"] for f in eeg_files] == ["sub-01_task-aud_eeg.set"]


def test_generate_upload_urls_single_bids_resumable_and_keyless_signing():
    sign_calls: list[dict] = []

    class _FakeBlob:
        def __init__(self, name: str):
            self.name = name

        def generate_signed_url(self, **kwargs):
            sign_calls.append({"name": self.name, **kwargs})
            method = kwargs.get("method", "PUT")
            return f"https://storage.googleapis.com/signed/{self.name}?method={method}"

    fake_bucket = SimpleNamespace(blob=lambda name: _FakeBlob(name))
    fake_client = SimpleNamespace(bucket=lambda _name: fake_bucket)
    fake_creds = SimpleNamespace(
        valid=True,
        token="ya29.fake-token",
        service_account_email="eeg-control-plane-sa@proj.iam.gserviceaccount.com",
    )

    result = generate_upload_urls(
        bucket_name="my-eeg-bucket",
        dataset_prefix="study01",
        prefix="datasets",
        files=[
            {"relative_path": "sub-01/eeg/sub-01_eeg.vhdr", "content_type": "text/plain", "size_bytes": 1024},
            {"relative_path": "sub-01/eeg/sub-01_eeg.eeg", "size_bytes": RESUMABLE_THRESHOLD_BYTES},
        ],
        client=fake_client,
        credentials=fake_creds,
    )

    assert result["bucket"] == "my-eeg-bucket"
    assert result["prefix"] == "datasets"
    assert len(result["uploads"]) == 2

    first, second = result["uploads"]
    assert first["relative_path"] == "study01/sub-01/eeg/sub-01_eeg.vhdr"
    assert first["object_name"] == "datasets/study01/sub-01/eeg/sub-01_eeg.vhdr"
    assert first["method"] == "PUT"
    assert first["resumable"] is False
    assert first["required_headers"] == {"Content-Type": "text/plain"}

    assert second["relative_path"] == "study01/sub-01/eeg/sub-01_eeg.eeg"
    assert second["method"] == "POST"
    assert second["resumable"] is True
    assert second["required_headers"] == {
        "Content-Type": "application/octet-stream",
        "x-goog-resumable": "start",
    }

    assert len(sign_calls) == 2
    assert sign_calls[0]["service_account_email"] == "eeg-control-plane-sa@proj.iam.gserviceaccount.com"
    assert sign_calls[0]["access_token"] == "ya29.fake-token"
    assert sign_calls[0]["method"] == "PUT"
    assert sign_calls[1]["method"] == "RESUMABLE"

    # Duplicate path rejection
    with pytest.raises(ValueError, match="Duplicate relative upload path"):
        generate_upload_urls(
            bucket_name="my-eeg-bucket",
            files=[{"relative_path": "a.fif"}, {"relative_path": "a.fif"}],
            client=fake_client,
            credentials=fake_creds,
        )

    # Oversized file rejection
    with pytest.raises(ValueError, match="maximum allowed size"):
        generate_upload_urls(
            bucket_name="my-eeg-bucket",
            files=[{"relative_path": "huge.fif", "size_bytes": MAX_UPLOAD_FILE_BYTES + 1}],
            client=fake_client,
            credentials=fake_creds,
        )
