"""Lease-aware idle watchdog for safe Compute Engine sandbox VM auto-poweroff."""

import json
import logging
import subprocess
import threading
import time
from typing import Any, Callable, Optional
import urllib.request

logger = logging.getLogger("eeg_agent.vm_daemon.watchdog")


class IdleWatchdog:
    """
    Tracks active leases (`POST /lease`) and Jupyter kernel `execution_state`.
    Triggers `poweroff` only when no lease is active AND no kernel is `busy`
    for `idle_timeout_seconds`.
    """

    def __init__(
        self,
        idle_timeout_seconds: float,
        jupyter_gateway_url: str = "http://127.0.0.1:8888",
        kg_auth_token: str = "",
        enable_auto_poweroff: bool = True,
        clock_fn: Callable[[], float] = time.monotonic,
        kernel_probe_fn: Optional[Callable[[], int]] = None,
        poweroff_fn: Optional[Callable[[], None]] = None,
    ):
        self.idle_timeout_seconds = max(1.0, float(idle_timeout_seconds))
        self.jupyter_gateway_url = jupyter_gateway_url.rstrip("/")
        self.kg_auth_token = kg_auth_token.strip()
        self.enable_auto_poweroff = bool(enable_auto_poweroff)
        self.clock_fn = clock_fn
        self._kernel_probe_fn = kernel_probe_fn
        self._poweroff_fn = poweroff_fn

        self._lock = threading.Lock()
        now = self.clock_fn()
        self._last_activity_at: float = now
        self._lease_expires_at: float = 0.0
        self._active_run_id: Optional[str] = None
        self._last_busy_kernels: int = 0
        self._poweroff_triggered: bool = False

    def renew_lease(self, run_id: str, ttl_seconds: float) -> dict[str, Any]:
        """Extend or set the active lease for `run_id`."""
        now = self.clock_fn()
        ttl = max(1.0, float(ttl_seconds))
        with self._lock:
            self._active_run_id = run_id
            self._last_activity_at = now
            self._lease_expires_at = max(self._lease_expires_at, now + ttl)
            remaining = max(0.0, self._lease_expires_at - now)
            return {
                "run_id": run_id,
                "lease_active": True,
                "lease_remaining_seconds": round(remaining, 2),
            }

    def release_lease(self, run_id: Optional[str] = None) -> None:
        """Release an active lease and reset the idle countdown clock cleanly."""
        now = self.clock_fn()
        with self._lock:
            if run_id is None or self._active_run_id == run_id:
                self._active_run_id = None
                self._lease_expires_at = 0.0
            self._last_activity_at = now

    def check_busy_kernels(self) -> int:
        """Query Jupyter Kernel Gateway `/api/kernels` and count busy kernels."""
        if self._kernel_probe_fn is not None:
            return int(self._kernel_probe_fn())

        headers = (
            {"Authorization": f"token {self.kg_auth_token}"}
            if self.kg_auth_token
            else {}
        )
        req = urllib.request.Request(
            f"{self.jupyter_gateway_url}/api/kernels", headers=headers, method="GET"
        )
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                kernels = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            logger.debug("Kernel probe skipped/failed during watchdog check: %s", e)
            return 0

        if not isinstance(kernels, list):
            return 0
        return sum(
            1
            for k in kernels
            if isinstance(k, dict) and str(k.get("execution_state", "")).lower() == "busy"
        )

    def _default_poweroff(self) -> None:
        logger.warning(
            "VM idle timeout reached (%ss with no lease and no busy kernels); issuing poweroff.",
            self.idle_timeout_seconds,
        )
        subprocess.run(["sudo", "systemctl", "poweroff"], check=False)

    def evaluate_once(self) -> bool:
        """Check kernel + lease state and trigger poweroff if idle threshold has elapsed."""
        busy = self.check_busy_kernels()
        now = self.clock_fn()
        should_poweroff = False

        with self._lock:
            self._last_busy_kernels = busy
            lease_active = now < self._lease_expires_at
            if busy > 0 or lease_active:
                self._last_activity_at = now
                if not lease_active:
                    self._active_run_id = None
            else:
                self._active_run_id = None
                idle_for = now - self._last_activity_at
                if (
                    self.enable_auto_poweroff
                    and not self._poweroff_triggered
                    and idle_for >= self.idle_timeout_seconds
                ):
                    self._poweroff_triggered = True
                    should_poweroff = True

        if should_poweroff:
            fn = self._poweroff_fn or self._default_poweroff
            fn()
            return True
        return False

    def status(self) -> dict[str, Any]:
        """Return current watchdog telemetry snapshot."""
        now = self.clock_fn()
        with self._lock:
            lease_remaining = max(0.0, self._lease_expires_at - now)
            lease_active = lease_remaining > 0.0
            idle_seconds = 0.0 if (lease_active or self._last_busy_kernels > 0) else max(0.0, now - self._last_activity_at)
            should_poweroff = bool(
                not lease_active
                and self._last_busy_kernels == 0
                and idle_seconds >= self.idle_timeout_seconds
            )
            return {
                "idle_seconds": round(idle_seconds, 2),
                "idle_timeout_seconds": self.idle_timeout_seconds,
                "lease_active": lease_active,
                "lease_remaining_seconds": round(lease_remaining, 2),
                "active_run_id": self._active_run_id if lease_active else None,
                "busy_kernels": self._last_busy_kernels,
                "auto_poweroff_enabled": self.enable_auto_poweroff,
                "poweroff_triggered": self._poweroff_triggered,
                "should_poweroff": should_poweroff,
            }
