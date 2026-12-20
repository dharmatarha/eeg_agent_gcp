"""Compute Engine sandbox VM lifecycle orchestrator and `:8890` daemon client."""

from dataclasses import dataclass
import json
import logging
import os
import threading
import time
from typing import Any, Callable, Optional
import urllib.error
import urllib.request

logger = logging.getLogger("eeg_agent.web.vm_controller")

TRANSIENT_STOP_STATUSES = {"STOPPING", "SUSPENDING"}
STARTABLE_STATUSES = {"TERMINATED", "SUSPENDED"}
BOOTING_STATUSES = {"PROVISIONING", "STAGING", "REPAIRING"}


class VmControllerError(RuntimeError):
    """Raised when Compute Engine lifecycle or daemon control fails."""


class VmCancelledError(VmControllerError):
    """Raised when the active run is cancelled while waking or polling the VM."""


def _parse_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def _parse_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def is_cloud_vm_enabled() -> bool:
    """Return True when GCP Compute Engine sandbox VM orchestration is configured."""
    vm_name = os.environ.get("SANDBOX_VM_NAME", "").strip()
    project_id = os.environ.get("GCP_PROJECT_ID", "").strip()
    zone = (os.environ.get("SANDBOX_VM_ZONE") or os.environ.get("GCP_ZONE") or "").strip()
    return bool(vm_name and project_id and zone)


@dataclass
class VmControllerConfig:
    """Runtime settings for Compute Engine sandbox lifecycle and daemon communication."""

    project_id: str
    zone: str
    vm_name: str
    private_ip: Optional[str] = None
    daemon_port: int = 8890
    jupyter_port: int = 8888
    daemon_token: str = ""
    wake_timeout_seconds: float = 240.0
    health_timeout_seconds: float = 180.0
    poll_interval_seconds: float = 3.0
    lease_interval_seconds: float = 60.0
    lease_ttl_seconds: int = 240
    stage_timeout_seconds: float = 600.0

    @classmethod
    def from_env(cls) -> "VmControllerConfig":
        """Build `VmControllerConfig` from GCP environment variables."""
        project_id = os.environ.get("GCP_PROJECT_ID", "").strip()
        zone = (os.environ.get("SANDBOX_VM_ZONE") or os.environ.get("GCP_ZONE") or "").strip()
        vm_name = os.environ.get("SANDBOX_VM_NAME", "").strip()
        private_ip = os.environ.get("SANDBOX_VM_PRIVATE_IP", "").strip() or None
        daemon_token = os.environ.get("SANDBOX_DAEMON_TOKEN", "").strip()
        return cls(
            project_id=project_id,
            zone=zone,
            vm_name=vm_name,
            private_ip=private_ip,
            daemon_port=_parse_int_env("SANDBOX_DAEMON_PORT", 8890),
            jupyter_port=_parse_int_env("SANDBOX_JUPYTER_PORT", 8888),
            daemon_token=daemon_token,
            wake_timeout_seconds=_parse_float_env("SANDBOX_WAKE_TIMEOUT_SECONDS", 240.0),
            health_timeout_seconds=_parse_float_env("SANDBOX_HEALTH_TIMEOUT_SECONDS", 180.0),
            poll_interval_seconds=_parse_float_env("SANDBOX_POLL_INTERVAL_SECONDS", 3.0),
            lease_interval_seconds=_parse_float_env("SANDBOX_LEASE_INTERVAL_SECONDS", 60.0),
            lease_ttl_seconds=_parse_int_env("SANDBOX_LEASE_TTL_SECONDS", 240),
            stage_timeout_seconds=_parse_float_env("SANDBOX_STAGE_TIMEOUT_SECONDS", 600.0),
        )


def _extract_private_ip(instance: Any) -> Optional[str]:
    interfaces = getattr(instance, "network_interfaces", None) or []
    for iface in interfaces:
        ip = getattr(iface, "network_i_p", None) or getattr(iface, "network_ip", None)
        if isinstance(ip, str) and ip.strip():
            return ip.strip()
    return None


class SandboxVmController:
    """Controls on-demand Compute Engine sandbox VM wake-up, staging, leases, and teardown."""

    def __init__(
        self,
        config: VmControllerConfig,
        instances_client: Any = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        http_opener: Callable[..., Any] = urllib.request.urlopen,
    ):
        self.config = config
        self._instances_client = instances_client
        self.sleep_fn = sleep_fn
        self.clock_fn = clock_fn
        self.http_opener = http_opener

    def _get_instances_client(self) -> Any:
        if self._instances_client is None:
            from google.cloud import compute_v1

            self._instances_client = compute_v1.InstancesClient()
        return self._instances_client

    def _check_not_cancelled(self, cancel_event: Optional[threading.Event]) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise VmCancelledError("Run cancelled while waiting for sandbox VM.")

    def _emit_status(self, on_status: Optional[Callable[[str], None]], message: str) -> None:
        if on_status is not None:
            try:
                on_status(message)
            except Exception as e:
                logger.debug("Status callback error ignored: %s", e)

    def get_instance_status(self) -> tuple[str, Optional[str]]:
        """Return `(UPPER_STATUS, private_ip)` for the configured sandbox Compute Engine VM."""
        client = self._get_instances_client()
        instance = client.get(
            project=self.config.project_id,
            zone=self.config.zone,
            instance=self.config.vm_name,
        )
        status = str(getattr(instance, "status", "") or "").strip().upper()
        return status, _extract_private_ip(instance)

    def ensure_vm_running(
        self,
        cancel_event: Optional[threading.Event] = None,
        on_status: Optional[Callable[[str], None]] = None,
    ) -> str:
        """
        Ensure the private sandbox VM is `RUNNING`, handling `STOPPING` -> `TERMINATED`
        races cleanly, and return its private RFC1918 IP address.
        """
        deadline = self.clock_fn() + self.config.wake_timeout_seconds
        start_requested = False
        last_announced_state: Optional[str] = None

        while True:
            self._check_not_cancelled(cancel_event)
            status, discovered_ip = self.get_instance_status()

            if status == "RUNNING":
                vm_ip = discovered_ip or self.config.private_ip
                if not vm_ip:
                    raise VmControllerError(
                        f"Sandbox VM '{self.config.vm_name}' is RUNNING but has no private IP."
                    )
                logger.info(
                    "Sandbox VM '%s' is RUNNING at %s.", self.config.vm_name, vm_ip
                )
                return vm_ip

            if self.clock_fn() >= deadline:
                raise VmControllerError(
                    f"Timed out after {self.config.wake_timeout_seconds:.0f}s waiting for "
                    f"sandbox VM '{self.config.vm_name}' to reach RUNNING (last status: {status})."
                )

            if status in TRANSIENT_STOP_STATUSES:
                start_requested = False
                if last_announced_state != status:
                    last_announced_state = status
                    self._emit_status(
                        on_status,
                        "Sandbox VM is stopping; waiting for clean shutdown before starting...",
                    )
                logger.info(
                    "Sandbox VM '%s' is %s; waiting for TERMINATED before starting.",
                    self.config.vm_name,
                    status,
                )
            elif status in STARTABLE_STATUSES:
                if not start_requested:
                    start_requested = True
                    last_announced_state = status
                    self._emit_status(
                        on_status, "Starting private sandbox compute VM..."
                    )
                    logger.info(
                        "Issuing instances.start for sandbox VM '%s' (status=%s).",
                        self.config.vm_name,
                        status,
                    )
                    self._get_instances_client().start(
                        project=self.config.project_id,
                        zone=self.config.zone,
                        instance=self.config.vm_name,
                    )
            elif status in BOOTING_STATUSES:
                if last_announced_state != status:
                    last_announced_state = status
                    self._emit_status(on_status, "Sandbox VM is booting...")
                logger.debug("Sandbox VM '%s' status is %s...", self.config.vm_name, status)
            else:
                raise VmControllerError(
                    f"Sandbox VM '{self.config.vm_name}' is in unexpected state '{status}'."
                )

            self.sleep_fn(self.config.poll_interval_seconds)
            self._check_not_cancelled(cancel_event)

    def _daemon_request(
        self,
        vm_ip: str,
        method: str,
        path: str,
        payload: Optional[dict[str, Any]] = None,
        timeout: float = 30.0,
    ) -> tuple[int, dict[str, Any]]:
        if not self.config.daemon_token:
            raise VmControllerError(
                "SANDBOX_DAEMON_TOKEN must be configured to call the VM Control Daemon."
            )
        url = f"http://{vm_ip}:{self.config.daemon_port}{path}"
        headers = {"Authorization": f"Bearer {self.config.daemon_token}"}
        data: Optional[bytes] = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.http_opener(req, timeout=timeout) as resp:
                status_code = getattr(resp, "status", None) or resp.getcode()
                raw_body = resp.read().decode("utf-8") if hasattr(resp, "read") else "{}"
        except urllib.error.HTTPError as err:
            raw_err = ""
            try:
                raw_err = err.read().decode("utf-8", errors="replace")
            except Exception:
                raw_err = str(err)
            try:
                parsed_err = json.loads(raw_err) if raw_err.strip() else {}
            except json.JSONDecodeError:
                parsed_err = {"detail": raw_err}
            return int(err.code), parsed_err if isinstance(parsed_err, dict) else {"detail": raw_err}

        try:
            parsed = json.loads(raw_body) if raw_body.strip() else {}
        except json.JSONDecodeError:
            parsed = {"raw": raw_body}
        return int(status_code), parsed if isinstance(parsed, dict) else {"data": parsed}

    def wait_for_daemon_healthy(
        self,
        vm_ip: str,
        cancel_event: Optional[threading.Event] = None,
        on_status: Optional[Callable[[str], None]] = None,
    ) -> dict[str, Any]:
        """Poll `:8890/health` until both the daemon and Jupyter Kernel Gateway `:8888` report ready."""
        deadline = self.clock_fn() + self.config.health_timeout_seconds
        announced_waiting = False
        last_error: str = "no response"

        while True:
            self._check_not_cancelled(cancel_event)
            try:
                status_code, body = self._daemon_request(
                    vm_ip, "GET", "/health", timeout=10.0
                )
                if (
                    status_code == 200
                    and body.get("status") == "ok"
                    and body.get("jupyter_ready") is True
                ):
                    logger.info("Sandbox daemon & Jupyter gateway healthy at %s.", vm_ip)
                    return body
                if status_code in (401, 403):
                    raise VmControllerError(
                        f"Sandbox daemon authentication failed ({status_code}): "
                        f"{body.get('detail', 'unauthorized')}"
                    )
                last_error = f"HTTP {status_code}: {body}"
            except VmControllerError:
                raise
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = str(exc)

            if self.clock_fn() >= deadline:
                raise VmControllerError(
                    f"Timed out after {self.config.health_timeout_seconds:.0f}s waiting for "
                    f"sandbox daemon at {vm_ip}:{self.config.daemon_port} ({last_error})."
                )

            if not announced_waiting:
                announced_waiting = True
                self._emit_status(
                    on_status,
                    "Waiting for sandbox daemon and Jupyter Kernel Gateway to become ready...",
                )

            self.sleep_fn(self.config.poll_interval_seconds)
            self._check_not_cancelled(cancel_event)

    def stage_in(
        self,
        vm_ip: str,
        run_id: str,
        dataset_rel_path: str,
        gcs_data_bucket: str,
        gcs_data_prefix: str = "datasets",
        extract_archive: bool = True,
        clean_existing: bool = True,
        reference_derivative_run_ids: Optional[list[str]] = None,
        output_bucket: Optional[str] = None,
        skip_raw_dataset: bool = False,
    ) -> dict[str, Any]:
        """Tell the VM daemon to pull only the target dataset (and optional parent derivatives) from GCS."""
        payload: dict[str, Any] = {
            "run_id": run_id,
            "dataset_rel_path": dataset_rel_path,
            "gcs_data_bucket": gcs_data_bucket,
            "gcs_data_prefix": gcs_data_prefix,
            "extract_archive": extract_archive,
            "clean_existing": clean_existing,
        }
        if reference_derivative_run_ids:
            payload["reference_derivative_run_ids"] = list(reference_derivative_run_ids)
        if output_bucket:
            payload["output_bucket"] = output_bucket
        if skip_raw_dataset:
            payload["skip_raw_dataset"] = True
        status_code, body = self._daemon_request(
            vm_ip,
            "POST",
            "/stage-in",
            payload=payload,
            timeout=self.config.stage_timeout_seconds,
        )
        if not (200 <= status_code < 300):
            raise VmControllerError(
                f"Sandbox /stage-in failed ({status_code}): {body.get('detail', body)}"
            )
        return body

    def send_lease(
        self,
        vm_ip: str,
        run_id: str,
        ttl_seconds: Optional[int] = None,
    ) -> dict[str, Any]:
        """Refresh the active execution lease on `:8890/lease` to keep the watchdog alive."""
        payload = {
            "run_id": run_id,
            "ttl_seconds": ttl_seconds if ttl_seconds is not None else self.config.lease_ttl_seconds,
        }
        status_code, body = self._daemon_request(
            vm_ip,
            "POST",
            "/lease",
            payload=payload,
            timeout=15.0,
        )
        if not (200 <= status_code < 300):
            raise VmControllerError(
                f"Sandbox /lease failed ({status_code}): {body.get('detail', body)}"
            )
        return body

    def stage_out(
        self,
        vm_ip: str,
        run_id: str,
        gcs_output_bucket: Optional[str] = None,
        gcs_output_prefix: str = "output",
        upload_outputs: bool = True,
        cleanup_scratch: bool = True,
        cleanup_data: bool = True,
        release_lease: bool = True,
    ) -> dict[str, Any]:
        """Upload `/scratch/output/{run_id}` to GCS and wipe scratch directories cleanly."""
        payload = {
            "run_id": run_id,
            "gcs_output_bucket": gcs_output_bucket,
            "gcs_output_prefix": gcs_output_prefix,
            "upload_outputs": upload_outputs,
            "cleanup_scratch": cleanup_scratch,
            "cleanup_data": cleanup_data,
            "release_lease": release_lease,
        }
        status_code, body = self._daemon_request(
            vm_ip,
            "POST",
            "/stage-out",
            payload=payload,
            timeout=self.config.stage_timeout_seconds,
        )
        if not (200 <= status_code < 300):
            raise VmControllerError(
                f"Sandbox /stage-out failed ({status_code}): {body.get('detail', body)}"
            )
        return body


def get_vm_controller() -> Optional[SandboxVmController]:
    """Return configured `SandboxVmController` when GCP Compute Engine VM is enabled, else None."""
    if not is_cloud_vm_enabled():
        return None
    return SandboxVmController(VmControllerConfig.from_env())
