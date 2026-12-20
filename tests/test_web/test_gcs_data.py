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
        "bad\npath.fif",
        "bad\rpath.fif",
        "bad\tpath.fif",
        "ds/ bad /a.fif",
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

    expected_range = f"0,{MAX_UPLOAD_FILE_BYTES}"
    first, second = result["uploads"]
    assert first["relative_path"] == "study01/sub-01/eeg/sub-01_eeg.vhdr"
    assert first["object_name"] == "datasets/study01/sub-01/eeg/sub-01_eeg.vhdr"
    assert first["method"] == "PUT"
    assert first["resumable"] is False
    assert first["required_headers"] == {
        "Content-Type": "text/plain",
        "x-goog-content-length-range": expected_range,
    }

    assert second["relative_path"] == "study01/sub-01/eeg/sub-01_eeg.eeg"
    assert second["method"] == "POST"
    assert second["resumable"] is True
    assert second["required_headers"] == {
        "Content-Type": "application/octet-stream",
        "x-goog-content-length-range": expected_range,
        "x-goog-resumable": "start",
    }

    assert len(sign_calls) == 2
    assert sign_calls[0]["service_account_email"] == "eeg-control-plane-sa@proj.iam.gserviceaccount.com"
    assert sign_calls[0]["access_token"] == "ya29.fake-token"
    assert sign_calls[0]["method"] == "PUT"
    assert sign_calls[0]["headers"] == {"x-goog-content-length-range": expected_range}
    assert sign_calls[1]["method"] == "RESUMABLE"
    assert sign_calls[1]["headers"] == {
        "x-goog-content-length-range": expected_range,
        "x-goog-resumable": "start",
    }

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


def test_validation_precedes_gcs_client_and_signing_kwargs_modes(monkeypatch):
    from unittest.mock import patch
    from src.web.gcs_data import _resolve_signing_kwargs

    with patch("src.web.gcs_data.get_default_gcs_client") as mock_client, \
         patch("src.web.gcs_data._resolve_signing_kwargs") as mock_sign:
        with pytest.raises(ValueError, match="Invalid Content-Type"):
            generate_upload_urls(
                bucket_name="my-eeg-bucket",
                files=[{"relative_path": "ok.fif", "content_type": "text/plain\r\nX-Bad: 1"}],
            )
        with pytest.raises(ValueError, match="Disallowed"):
            generate_upload_urls(
                bucket_name="my-eeg-bucket",
                files=[{"relative_path": "../escape.fif"}],
            )
        mock_client.assert_not_called()
        mock_sign.assert_not_called()

    local_sa_creds = SimpleNamespace(
        signer=object(),
        signer_email="local-sa@proj.iam.gserviceaccount.com",
        service_account_email="local-sa@proj.iam.gserviceaccount.com",
        valid=True,
        token="tok",
    )
    monkeypatch.delenv("GCS_SIGNING_SERVICE_ACCOUNT", raising=False)
    assert _resolve_signing_kwargs(credentials=local_sa_creds) == {"credentials": local_sa_creds}

    monkeypatch.setenv("GCS_SIGNING_SERVICE_ACCOUNT", "impersonated@proj.iam.gserviceaccount.com")
    assert _resolve_signing_kwargs(credentials=local_sa_creds) == {
        "service_account_email": "impersonated@proj.iam.gserviceaccount.com",
        "access_token": "tok",
    }

    monkeypatch.delenv("GCS_SIGNING_SERVICE_ACCOUNT", raising=False)
    gce_creds = SimpleNamespace(
        valid=True,
        token="ya29.gce",
        service_account_email="control-plane@proj.iam.gserviceaccount.com",
    )
    assert _resolve_signing_kwargs(credentials=gce_creds) == {
        "service_account_email": "control-plane@proj.iam.gserviceaccount.com",
        "access_token": "ya29.gce",
    }


def test_generate_upload_urls_overwrite_conflict_guard():
    from src.web.gcs_data import DatasetConflictError

    existing = {"datasets/study01/sub-01.fif"}

    class _Blob:
        def __init__(self, name: str):
            self.name = name

        def exists(self) -> bool:
            return self.name in existing

        def generate_signed_url(self, **_kwargs):
            return f"https://signed.example/{self.name}"

    bucket = SimpleNamespace(blob=lambda name: _Blob(name))
    client = SimpleNamespace(bucket=lambda _name: bucket)
    creds = SimpleNamespace(valid=True, token="tok", service_account_email="sa@proj.iam.gserviceaccount.com")

    with pytest.raises(DatasetConflictError) as exc_info:
        generate_upload_urls(
            bucket_name="my-bucket",
            dataset_prefix="study01",
            files=[{"relative_path": "sub-01.fif", "size_bytes": 100}],
            allow_overwrite=False,
            client=client,
            credentials=creds,
        )
    assert exc_info.value.conflicting_paths == ["study01/sub-01.fif"]

    allowed = generate_upload_urls(
        bucket_name="my-bucket",
        dataset_prefix="study01",
        files=[{"relative_path": "sub-01.fif", "size_bytes": 100}],
        allow_overwrite=True,
        client=client,
        credentials=creds,
    )
    assert len(allowed["uploads"]) == 1
