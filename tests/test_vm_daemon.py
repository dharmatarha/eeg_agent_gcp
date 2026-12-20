"""Offline unit & API tests for `vm_daemon` (archive guard, staging, watchdog, `:8890` app)."""

import io
import os
import stat
import tarfile
import zipfile
from types import SimpleNamespace
from fastapi.testclient import TestClient
import pytest

from vm_daemon.app import create_daemon_app
from vm_daemon.archive_guard import (
    ArchiveSecurityError,
    safe_extract_archive,
    safe_extract_tar,
    safe_extract_zip,
)
from vm_daemon.config import DaemonConfig
from vm_daemon.staging import stage_in_dataset, stage_out_run
from vm_daemon.watchdog import IdleWatchdog


class _FakeBlob:
    def __init__(self, store: dict[str, bytes], name: str):
        self._store = store
        self.name = name

    def exists(self) -> bool:
        return self.name in self._store

    def download_to_filename(self, filename: str) -> None:
        if self.name not in self._store:
            raise FileNotFoundError(self.name)
        with open(filename, "wb") as f:
            f.write(self._store[self.name])

    def upload_from_filename(self, filename: str, content_type: str = "") -> None:
        with open(filename, "rb") as f:
            self._store[self.name] = f.read()

    def upload_from_string(self, data: bytes, content_type: str = "") -> None:
        self._store[self.name] = bytes(data)


class _FakeBucket:
    def __init__(self, store: dict[str, bytes]):
        self._store = store

    def blob(self, name: str) -> _FakeBlob:
        return _FakeBlob(self._store, name)

    def list_blobs(self, prefix: str = ""):
        return [
            _FakeBlob(self._store, key)
            for key in sorted(self._store.keys())
            if key.startswith(prefix)
        ]


def _make_fake_gcs(initial_objects: dict[str, bytes]):
    store = dict(initial_objects)
    client = SimpleNamespace(bucket=lambda _name: _FakeBucket(store))
    return client, store


# ---------------------------------------------------------------------------
# Archive guard tests
# ---------------------------------------------------------------------------


def test_safe_extract_zip_valid_and_blocks_attacks(tmp_path):
    good_zip = tmp_path / "good.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("sub-01/eeg/data.fif", b"FIF-BYTES")
        zf.writestr("dataset_description.json", b'{"Name": "ok"}')

    out_dir = tmp_path / "out_good"
    files, total = safe_extract_archive(str(good_zip), str(out_dir))
    assert files == ["dataset_description.json", "sub-01/eeg/data.fif"]
    assert total == len(b"FIF-BYTES") + len(b'{"Name": "ok"}')
    assert (out_dir / "sub-01/eeg/data.fif").read_bytes() == b"FIF-BYTES"

    # Zip-Slip traversal
    slip_zip = tmp_path / "slip.zip"
    with zipfile.ZipFile(slip_zip, "w") as zf:
        zf.writestr("../escape.txt", b"boom")
    with pytest.raises(ArchiveSecurityError):
        safe_extract_zip(str(slip_zip), str(tmp_path / "out_slip"))
    assert not (tmp_path / "escape.txt").exists()

    # Windows backslash traversal & absolute path
    bs_zip = tmp_path / "backslash.zip"
    with zipfile.ZipFile(bs_zip, "w") as zf:
        zf.writestr("..\\evil.txt", b"boom")
    with pytest.raises(ArchiveSecurityError):
        safe_extract_zip(str(bs_zip), str(tmp_path / "out_bs"))

    # Symlink entry inside zip external_attr
    sym_zip = tmp_path / "sym.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        info = zipfile.ZipInfo("link.txt")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "/etc/passwd")
    with pytest.raises(ArchiveSecurityError, match="symlink"):
        safe_extract_zip(str(sym_zip), str(tmp_path / "out_sym"))

    # Byte cap (zip bomb guard) & max files cap
    with pytest.raises(ArchiveSecurityError, match="size limit"):
        safe_extract_zip(str(good_zip), str(tmp_path / "out_cap"), max_total_bytes=8)
    assert not (tmp_path / "out_cap").exists()

    with pytest.raises(ArchiveSecurityError, match="file count"):
        safe_extract_zip(str(good_zip), str(tmp_path / "out_count"), max_files=1)


def test_safe_extract_tar_blocks_symlinks_hardlinks_and_traversal(tmp_path):
    good_tar = tmp_path / "good.tar.gz"
    with tarfile.open(good_tar, "w:gz") as tf:
        payload = b"EEG"
        ti = tarfile.TarInfo("study/sample.edf")
        ti.size = len(payload)
        tf.addfile(ti, io.BytesIO(payload))

    files, total = safe_extract_archive(str(good_tar), str(tmp_path / "tar_ok"))
    assert files == ["study/sample.edf"]
    assert total == 3

    sym_tar = tmp_path / "sym.tar"
    with tarfile.open(sym_tar, "w") as tf:
        ti = tarfile.TarInfo("badlink")
        ti.type = tarfile.SYMTYPE
        ti.linkname = "/etc/shadow"
        tf.addfile(ti)
    with pytest.raises(ArchiveSecurityError):
        safe_extract_tar(str(sym_tar), str(tmp_path / "tar_sym"))

    abs_tar = tmp_path / "abs.tar"
    with tarfile.open(abs_tar, "w") as tf:
        ti = tarfile.TarInfo("/etc/passwd")
        ti.size = 1
        tf.addfile(ti, io.BytesIO(b"x"))
    with pytest.raises(ArchiveSecurityError):
        safe_extract_tar(str(abs_tar), str(tmp_path / "tar_abs"))


# ---------------------------------------------------------------------------
# Staging tests
# ---------------------------------------------------------------------------


def test_stage_in_and_stage_out_single_sidecars_bids_and_archive(tmp_path):
    scratch = tmp_path / "scratch"
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("sub-01/sub-01.fif", b"ZIP-FIF")

    client, gcs_store = _make_fake_gcs(
        {
            "datasets/bv/subj1.vhdr": b"header",
            "datasets/bv/subj1.vmrk": b"markers",
            "datasets/bv/subj1.eeg": b"binary",
            "datasets/bids_study/dataset_description.json": b"{}",
            "datasets/bids_study/sub-01/eeg/sub-01.fif": b"BIDS-FIF",
            "datasets/study_arch.tar.gz": b"",
            "datasets/bundle.zip": zip_buf.getvalue(),
        }
    )

    # 1. Single BrainVision .vhdr automatically pulls .vmrk + .eeg sidecars
    res1 = stage_in_dataset(
        scratch_root=str(scratch),
        run_id="run_1",
        dataset_rel_path="bv/subj1.vhdr",
        gcs_data_bucket="data-b",
        storage_client=client,
    )
    assert res1["container_data_path"] == "/mnt/data/bv/subj1.vhdr"
    assert res1["staged_files"] == ["bv/subj1.eeg", "bv/subj1.vhdr", "bv/subj1.vmrk"]
    assert (scratch / "data/bv/subj1.eeg").read_bytes() == b"binary"

    # 2. BIDS folder prefix download cleans previous scratch/data contents without removing scratch/data
    data_dir_inode = (scratch / "data").stat().st_ino
    res2 = stage_in_dataset(
        scratch_root=str(scratch),
        run_id="run_2",
        dataset_rel_path="bids_study",
        gcs_data_bucket="data-b",
        storage_client=client,
    )
    assert res2["container_data_path"] == "/mnt/data/bids_study"
    assert not (scratch / "data/bv").exists()
    assert (scratch / "data/bids_study/sub-01/eeg/sub-01.fif").read_bytes() == b"BIDS-FIF"
    assert (scratch / "data").stat().st_ino == data_dir_inode

    # 3. Archive staging extracts safely and returns extracted folder as container_data_path
    res3 = stage_in_dataset(
        scratch_root=str(scratch),
        run_id="run_3",
        dataset_rel_path="bundle.zip",
        gcs_data_bucket="data-b",
        storage_client=client,
    )
    assert res3["container_data_path"] == "/mnt/data/bundle"
    assert (scratch / "data/bundle/sub-01/sub-01.fif").read_bytes() == b"ZIP-FIF"

    # 4. Stage-out uploads scratch/output/<run_id> to GCS and cleans scratch/output & scratch/data
    out_run = scratch / "output/run_3"
    (out_run / "preprocessed.fif").write_bytes(b"CLEAN-FIF")
    res_out = stage_out_run(
        scratch_root=str(scratch),
        run_id="run_3",
        gcs_output_bucket="out-b",
        storage_client=client,
    )
    assert res_out["uploaded_files"] == ["preprocessed.fif"]
    assert gcs_store["output/run_3/preprocessed.fif"] == b"CLEAN-FIF"
    assert res_out["cleaned_output"] is True
    assert res_out["cleaned_data"] is True
    assert not out_run.exists()
    assert list((scratch / "data").iterdir()) == []


# ---------------------------------------------------------------------------
# IdleWatchdog tests
# ---------------------------------------------------------------------------


def test_idle_watchdog_respects_lease_and_busy_kernels_before_poweroff():
    now = [0.0]
    busy_count = [0]
    poweroffs = []

    wd = IdleWatchdog(
        idle_timeout_seconds=120.0,
        clock_fn=lambda: now[0],
        kernel_probe_fn=lambda: busy_count[0],
        poweroff_fn=lambda: poweroffs.append(now[0]),
    )

    # Renew lease for 60s; even after 150s? No, while <60s no poweroff.
    wd.renew_lease("run_1", ttl_seconds=60.0)
    now[0] = 50.0
    assert wd.evaluate_once() is False
    assert poweroffs == []

    # Lease expires at t=60, but kernel is BUSY at t=100 -> must reset idle timer
    assert wd.status()["should_poweroff"] is False
    busy_count[0] = 1
    now[0] = 200.0
    assert wd.evaluate_once() is False
    assert wd.status()["should_poweroff"] is False
    assert poweroffs == []

    # Kernel goes idle at t=210 -> idle timer starts from 200 (last busy tick) -> not yet 120s
    busy_count[0] = 0
    now[0] = 260.0
    assert wd.evaluate_once() is False
    assert wd.status()["should_poweroff"] is False
    assert poweroffs == []

    # At t=330 (130s idle with no lease and 0 busy kernels), poweroff fires once
    now[0] = 330.0
    assert wd.status()["should_poweroff"] is True
    assert wd.evaluate_once() is True
    assert poweroffs == [330.0]

    # Subsequent calls do not spam poweroff
    now[0] = 500.0
    assert wd.evaluate_once() is False
    assert len(poweroffs) == 1


# ---------------------------------------------------------------------------
# FastAPI daemon endpoint tests
# ---------------------------------------------------------------------------


def test_daemon_app_auth_and_endpoints(tmp_path):
    scratch = tmp_path / "scratch"
    client, gcs_store = _make_fake_gcs({"datasets/rec.fif": b"RAW-DATA"})
    jupyter_ready = [False]
    wd = IdleWatchdog(
        idle_timeout_seconds=300.0,
        enable_auto_poweroff=False,
        kernel_probe_fn=lambda: 0,
    )
    cfg = DaemonConfig(
        daemon_token="super-secret-daemon",
        scratch_root=str(scratch),
        enable_auto_poweroff=False,
    )
    app = create_daemon_app(
        config=cfg,
        storage_client=client,
        watchdog=wd,
        jupyter_health_fn=lambda: (jupyter_ready[0], None if jupyter_ready[0] else "starting"),
    )

    headers = {"Authorization": "Bearer super-secret-daemon"}
    with TestClient(app) as tc:
        # Missing/wrong auth rejected
        assert tc.get("/health").status_code == 401
        assert tc.get("/health", headers={"Authorization": "Bearer wrong"}).status_code == 401

        # Health 503 while Jupyter booting, 200 once ready
        assert tc.get("/health", headers=headers).status_code == 503
        jupyter_ready[0] = True
        ok_resp = tc.get("/health", headers=headers)
        assert ok_resp.status_code == 200
        assert ok_resp.json()["jupyter_ready"] is True

        # Stage-in traversal & missing 404
        bad_stage = tc.post(
            "/stage-in",
            headers=headers,
            json={"run_id": "../bad", "dataset_rel_path": "rec.fif", "gcs_data_bucket": "b"},
        )
        assert bad_stage.status_code == 400

        missing = tc.post(
            "/stage-in",
            headers=headers,
            json={"run_id": "run_ok", "dataset_rel_path": "missing.fif", "gcs_data_bucket": "b"},
        )
        assert missing.status_code == 404

        # Valid stage-in -> lease -> stage-out
        st_in = tc.post(
            "/stage-in",
            headers=headers,
            json={"run_id": "run_ok", "dataset_rel_path": "rec.fif", "gcs_data_bucket": "b"},
        )
        assert st_in.status_code == 200
        assert st_in.json()["container_data_path"] == "/mnt/data/rec.fif"

        lease = tc.post("/lease", headers=headers, json={"run_id": "run_ok", "ttl_seconds": 180})
        assert lease.status_code == 200
        assert lease.json()["lease_active"] is True

        (scratch / "output/run_ok/derivative.txt").write_text("ok")
        st_out = tc.post(
            "/stage-out",
            headers=headers,
            json={"run_id": "run_ok", "gcs_output_bucket": "out-b"},
        )
        assert st_out.status_code == 200
        assert st_out.json()["uploaded_files"] == ["derivative.txt"]
        assert gcs_store["output/run_ok/derivative.txt"] == b"ok"
        assert wd.status()["lease_active"] is False

    # Fail-closed 503 when SANDBOX_DAEMON_TOKEN is unset
    unconfigured_app = create_daemon_app(config=DaemonConfig(daemon_token="", scratch_root=str(scratch)))
    with TestClient(unconfigured_app) as tc_unconf:
        assert tc_unconf.get("/health", headers=headers).status_code == 503
