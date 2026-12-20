"""Unit tests for src.utils.archive_peek — zero-VM selective archive inspection."""

import io
import json
import os
import tarfile
import zipfile

import pytest

from src.utils.archive_peek import (
    archive_extract_stem,
    is_archive_path,
    peek_archive_dataset,
)


def test_is_archive_path_and_stem():
    assert is_archive_path("study.zip") is True
    assert is_archive_path("study.tar.gz") is True
    assert is_archive_path("study.tgz") is True
    assert is_archive_path("sample.fif") is False
    assert archive_extract_stem("nested/ds001.tar.gz") == "ds001"
    assert archive_extract_stem("nested/ds002.tgz") == "ds002"
    assert archive_extract_stem("nested/ds003.zip") == "ds003"


def test_peek_bids_zip_and_sidecar_phi_scrub(tmp_path):
    zip_path = tmp_path / "ds0099.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(
            "ds0099_root/dataset_description.json",
            json.dumps({"Name": "Audit BIDS Zip", "BIDSVersion": "1.9.0"}),
        )
        zf.writestr(
            "ds0099_root/participants.tsv",
            "participant_id\tage\tpatient_name\tgroup\n"
            "sub-01\t25\tAlice Secret\tctrl\n"
            "sub-02\t30\tBob Secret\tctrl\n",
        )
        zf.writestr(
            "ds0099_root/sub-01/eeg/sub-01_task-odd_events.tsv",
            "onset\tduration\ttrial_type\n"
            "1.0\t0.1\ttarget\n"
            "2.5\t0.1\tstandard\n"
            "4.0\t0.1\tstandard\n",
        )
        zf.writestr(
            "ds0099_root/sub-01/eeg/sub-01_task-odd_channels.tsv",
            "name\ttype\tstatus\nCz\tEEG\tgood\nPz\tEEG\tbad\nVEOG\tEOG\tgood\n",
        )
        # Placeholder .fif so BIDS inspector runs gracefully without needing real FIFF binary
        zf.writestr("ds0099_root/sub-01/eeg/sub-01_task-odd_eeg.fif", b"not-real-fiff")

    res = peek_archive_dataset(str(zip_path), "uploads/ds0099.zip")
    assert res["is_bids"] is True
    assert res["container_data_path"] == "/mnt/data/ds0099/ds0099_root"
    assert "patient_name" in res["privacy_notice"]

    meta = json.loads(res["metadata_json"])
    assert meta["dataset_name"] == "Audit BIDS Zip"
    assert meta["participants_summary"]["n_rows"] == 2
    assert "patient_name" not in meta["participants_summary"]["columns"]
    assert meta["representative_events_summary"]["n_events"] == 3
    assert meta["representative_channels_summary"]["bad_channel_count"] == 1
    assert "Alice Secret" not in res["metadata_json"]


def test_peek_tar_gz_flat_non_bids(tmp_path):
    tgz_path = tmp_path / "flat_data.tar.gz"
    with tarfile.open(tgz_path, "w:gz") as tf:
        payload = b"dummy xdf stream"
        info = tarfile.TarInfo(name="subj01.xdf")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))

    res = peek_archive_dataset(str(tgz_path), "flat_data.tar.gz")
    assert res["is_bids"] is False
    assert res["container_data_path"] == "/mnt/data/flat_data"
    meta = json.loads(res["metadata_json"])
    assert meta["archive_total_eeg_files"] == 1
    assert meta["representative_metadata"]["file_format"] == ".XDF"


def test_peek_rejects_zip_slip_and_tar_symlink(tmp_path):
    bad_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.txt", "boom")
    with pytest.raises(ValueError, match="traversal"):
        peek_archive_dataset(str(bad_zip), "evil.zip")

    bad_tar = tmp_path / "link.tar.gz"
    with tarfile.open(bad_tar, "w:gz") as tf:
        info = tarfile.TarInfo(name="evil_link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    with pytest.raises(ValueError, match="link"):
        peek_archive_dataset(str(bad_tar), "link.tar.gz")
