"""Offline unit tests for `src/web/vm_controller.py`."""

import io
import json
import threading
from types import SimpleNamespace
import urllib.error
import pytest

from src.web.vm_controller import (
    SandboxVmController,
    VmCancelledError,
    VmControllerConfig,
    VmControllerError,
    get_vm_controller,
    is_cloud_vm_enabled,
)


def _fake_instance(status: str, private_ip: str = "10.10.2.2"):
    iface = SimpleNamespace(network_i_p=private_ip) if private_ip else SimpleNamespace()
    return SimpleNamespace(status=status, network_interfaces=[iface] if private_ip else [])


class _FakeHttpResponse:
    def __init__(self, status: int, payload: dict):
        self.status = status
        self._raw = json.dumps(payload).encode("utf-8")

    def getcode(self) -> int:
        return self.status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_is_cloud_vm_enabled_and_from_env(monkeypatch):
    monkeypatch.delenv("SANDBOX_VM_NAME", raising=False)
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    monkeypatch.delenv("SANDBOX_VM_ZONE", raising=False)
    monkeypatch.delenv("GCP_ZONE", raising=False)
    assert is_cloud_vm_enabled() is False
    assert get_vm_controller() is None

    monkeypatch.setenv("SANDBOX_VM_NAME", "eeg-sandbox-dev")
    monkeypatch.setenv("GCP_PROJECT_ID", "proj-dev")
    monkeypatch.setenv("GCP_ZONE", "europe-west4-a")
    monkeypatch.setenv("SANDBOX_DAEMON_TOKEN", "tok-123")
    monkeypatch.setenv("SANDBOX_DAEMON_PORT", "8891")

    assert is_cloud_vm_enabled() is True
    ctrl = get_vm_controller()
    assert ctrl is not None
    assert ctrl.config.vm_name == "eeg-sandbox-dev"
    assert ctrl.config.zone == "europe-west4-a"
    assert ctrl.config.daemon_port == 8891
    assert ctrl.config.daemon_token == "tok-123"


def test_ensure_vm_running_when_already_running():
    client = SimpleNamespace(
        get=lambda **_kwargs: _fake_instance("RUNNING", "10.10.2.4"),
        start=lambda **_kwargs: (_ for _ in ()).throw(AssertionError("start should not be called")),
    )
    cfg = VmControllerConfig(project_id="p", zone="z", vm_name="vm1", daemon_token="tok")
    ctrl = SandboxVmController(cfg, instances_client=client)
    assert ctrl.ensure_vm_running() == "10.10.2.4"


def test_ensure_vm_running_prefers_discovered_ip_over_stale_config():
    client = SimpleNamespace(
        get=lambda **_kwargs: _fake_instance("RUNNING", "10.10.2.99"),
        start=lambda **_kwargs: (_ for _ in ()).throw(AssertionError("start should not be called")),
    )
    cfg = VmControllerConfig(
        project_id="p",
        zone="z",
        vm_name="vm1",
        private_ip="10.10.2.2",
        daemon_token="tok",
    )
    ctrl = SandboxVmController(cfg, instances_client=client)
    assert ctrl.ensure_vm_running() == "10.10.2.99"

    # Falls back to configured IP if GCE omits network_interfaces IP
    client_no_ip = SimpleNamespace(
        get=lambda **_kwargs: _fake_instance("RUNNING", ""),
        start=lambda **_kwargs: None,
    )
    ctrl_fallback = SandboxVmController(cfg, instances_client=client_no_ip)
    assert ctrl_fallback.ensure_vm_running() == "10.10.2.2"


def test_ensure_vm_running_waits_for_stopping_then_starts_once():
    statuses = iter(["STOPPING", "STOPPING", "TERMINATED", "STAGING", "RUNNING"])
    start_calls = []
    status_messages = []
    now = [0.0]

    def fake_get(**_kwargs):
        return _fake_instance(next(statuses), "10.10.2.8")

    def fake_start(**kwargs):
        start_calls.append(kwargs)

    def fake_sleep(secs: float):
        now[0] += secs

    cfg = VmControllerConfig(
        project_id="p",
        zone="z",
        vm_name="vm1",
        daemon_token="tok",
        poll_interval_seconds=1.0,
        wake_timeout_seconds=60.0,
    )
    ctrl = SandboxVmController(
        cfg,
        instances_client=SimpleNamespace(get=fake_get, start=fake_start),
        sleep_fn=fake_sleep,
        clock_fn=lambda: now[0],
    )
    ip = ctrl.ensure_vm_running(on_status=status_messages.append)
    assert ip == "10.10.2.8"
    assert len(start_calls) == 1
    assert any("stopping" in msg.lower() for msg in status_messages)
    assert any("starting" in msg.lower() for msg in status_messages)


def test_ensure_vm_running_respects_cancel_event():
    cancel_ev = threading.Event()
    calls = [0]

    def fake_get(**_kwargs):
        calls[0] += 1
        if calls[0] == 2:
            cancel_ev.set()
        return _fake_instance("STOPPING")

    cfg = VmControllerConfig(project_id="p", zone="z", vm_name="vm1", daemon_token="tok")
    ctrl = SandboxVmController(
        cfg,
        instances_client=SimpleNamespace(get=fake_get, start=lambda **_k: None),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(VmCancelledError):
        ctrl.ensure_vm_running(cancel_event=cancel_ev)


def test_wait_for_daemon_healthy_retries_503_and_fails_fast_on_401():
    responses = iter(
        [
            urllib.error.HTTPError(
                "http://10.10.2.2:8890/health",
                503,
                "Service Unavailable",
                hdrs=None,
                fp=io.BytesIO(json.dumps({"status": "degraded", "jupyter_ready": False}).encode()),
            ),
            _fake_HttpResponse_ok := _FakeHttpResponse(
                200, {"status": "ok", "jupyter_ready": True}
            ),
        ]
    )
    now = [0.0]

    def fake_open(_req, timeout=0):
        item = next(responses)
        if isinstance(item, Exception):
            raise item
        return item

    cfg = VmControllerConfig(
        project_id="p",
        zone="z",
        vm_name="vm1",
        daemon_token="tok",
        poll_interval_seconds=1.0,
        health_timeout_seconds=20.0,
    )
    ctrl = SandboxVmController(
        cfg,
        sleep_fn=lambda s: now.__setitem__(0, now[0] + s),
        clock_fn=lambda: now[0],
        http_opener=fake_open,
    )
    health = ctrl.wait_for_daemon_healthy("10.10.2.2")
    assert health["jupyter_ready"] is True

    def fail_401(_req, timeout=0):
        raise urllib.error.HTTPError(
            "http://10.10.2.2:8890/health",
            401,
            "Unauthorized",
            hdrs=None,
            fp=io.BytesIO(b'{"detail":"bad token"}'),
        )

    ctrl_bad = SandboxVmController(cfg, http_opener=fail_401)
    with pytest.raises(VmControllerError, match="401"):
        ctrl_bad.wait_for_daemon_healthy("10.10.2.2")


def test_daemon_stage_in_lease_and_stage_out_requests():
    recorded = []

    def fake_open(req, timeout=0):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        recorded.append((req.get_method(), req.full_url, req.headers.get("Authorization"), body, timeout))
        if req.full_url.endswith("/stage-in"):
            return _FakeHttpResponse(200, {"container_data_path": "/mnt/data/study"})
        return _FakeHttpResponse(200, {"ok": True})

    cfg = VmControllerConfig(
        project_id="p",
        zone="z",
        vm_name="vm1",
        daemon_token="secret-daemon",
        daemon_port=8890,
        lease_ttl_seconds=300,
    )
    ctrl = SandboxVmController(cfg, http_opener=fake_open)

    stage_in_res = ctrl.stage_in("10.10.2.2", "run_1", "study.zip", "data-bucket")
    assert stage_in_res["container_data_path"] == "/mnt/data/study"
    ctrl.send_lease("10.10.2.2", "run_1")
    ctrl.stage_out("10.10.2.2", "run_1", gcs_output_bucket="out-bucket")

    assert len(recorded) == 3
    assert all(auth == "Bearer secret-daemon" for _, _, auth, _, _ in recorded)
    assert recorded[0][1] == "http://10.10.2.2:8890/stage-in"
    assert recorded[0][3]["gcs_data_bucket"] == "data-bucket"
    assert recorded[1][1] == "http://10.10.2.2:8890/lease"
    assert recorded[1][3]["ttl_seconds"] == 300
    assert recorded[2][1] == "http://10.10.2.2:8890/stage-out"
    assert recorded[2][3]["gcs_output_bucket"] == "out-bucket"
