"""Additional Area 1 unit tests: stratified plot sampling, study_tag DB, kernel isolation, derivative stage-in."""

import json
from types import SimpleNamespace
from unittest.mock import patch

from src.agents.critic import _select_stratified_plots
from src.tools import jupyter_exec
from src.web.db import init_db, insert_run, search_runs, update_run_study_tag
from vm_daemon.staging import stage_in_dataset


def test_select_stratified_plots_preserves_head_middle_tail_order():
    plots = [f"p{i}" for i in range(1, 13)]
    sampled = _select_stratified_plots(plots, max_images=6)
    indices = [idx for idx, _ in sampled]
    assert len(indices) == 6
    assert indices[0] == 1 and indices[1] == 2
    assert indices[-2] == 11 and indices[-1] == 12
    assert indices == sorted(indices)
    assert len(set(indices)) == 6


def test_db_study_tag_migration_and_filtering(tmp_path):
    db_file = str(tmp_path / "study.sqlite")
    init_db(db_file)
    insert_run(
        db_file,
        "run_t1",
        "2026-12-20T10:00:00",
        "Oddball ERP",
        "completed",
        True,
        "/mnt/data/a.fif",
        study_tag="oddball-2026",
    )
    insert_run(
        db_file,
        "run_t2",
        "2026-12-20T11:00:00",
        "Resting PSD",
        "completed",
        True,
        "/mnt/data/b.fif",
        study_tag="rest-2026",
    )
    assert [r["run_id"] for r in search_runs(db_file, study_tag="oddball-2026")] == ["run_t1"]
    assert [r["run_id"] for r in search_runs(db_file, q="rest-2026")] == ["run_t2"]
    assert update_run_study_tag(db_file, "run_t2", "oddball-2026") is True
    assert len(search_runs(db_file, study_tag="oddball-2026")) == 2


def test_jupyter_exec_per_run_kernel_isolation():
    jupyter_exec._reset_cached_kernel()
    created = []

    class _FakeResp:
        def __init__(self, payload):
            self._payload = json.dumps(payload).encode("utf-8")

        def read(self):
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    def fake_urlopen(req, timeout=30.0):
        if req.get_method() == "POST":
            kid = f"kid-{len(created) + 1}"
            created.append(kid)
            return _FakeResp({"id": kid})
        return _FakeResp({"id": req.full_url.rsplit("/", 1)[-1]})

    with patch.object(jupyter_exec, "_urlopen_gateway", side_effect=fake_urlopen):
        k1 = jupyter_exec.get_or_create_kernel(run_id="run_a")
        k2 = jupyter_exec.get_or_create_kernel(run_id="run_b")
        assert k1 != k2
        assert jupyter_exec.get_or_create_kernel(run_id="run_a") == k1
    jupyter_exec._reset_cached_kernel()


def test_vm_daemon_stage_in_derivatives_and_skip_raw(tmp_path):
    store = {
        "output/run_parent/sub-01_evo.fif": b"evoked-bytes",
        "output/run_parent/qc_summary.csv": b"subject,pct_dropped\nsub-01,1.0\n",
    }

    class _FakeBlob:
        def __init__(self, name):
            self.name = name

        def exists(self):
            return self.name in store

        def download_to_filename(self, path):
            with open(path, "wb") as f:
                f.write(store[self.name])

    class _FakeBucket:
        def blob(self, name):
            return _FakeBlob(name)

        def list_blobs(self, prefix=""):
            return [_FakeBlob(k) for k in sorted(store) if k.startswith(prefix)]

    client = SimpleNamespace(bucket=lambda _name: _FakeBucket())
    res = stage_in_dataset(
        scratch_root=str(tmp_path / "scratch"),
        run_id="run_child",
        reference_derivative_run_ids=["run_parent"],
        output_bucket="out-bucket",
        skip_raw_dataset=True,
        storage_client=client,
    )
    assert res["staged_files"] == []
    assert "run_parent/sub-01_evo.fif" in res["staged_derivatives"]
    assert (tmp_path / "scratch" / "derivatives" / "run_parent" / "sub-01_evo.fif").read_bytes() == b"evoked-bytes"
    assert res["container_data_path"] == "/mnt/derivatives/run_parent"
