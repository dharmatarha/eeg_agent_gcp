"""Configuration for the Compute Engine VM Control Daemon (`:8890`)."""

from dataclasses import dataclass
import os


def _parse_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val >= 0 else default
    except ValueError:
        return default


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


@dataclass
class DaemonConfig:
    """Runtime settings for the sandbox host control daemon."""

    daemon_token: str = ""
    host: str = "0.0.0.0"
    port: int = 8890
    scratch_root: str = "/scratch"
    jupyter_gateway_url: str = "http://127.0.0.1:8888"
    kg_auth_token: str = ""
    idle_timeout_minutes: int = 25
    watchdog_check_interval_seconds: int = 30
    max_archive_extract_bytes: int = 20 * 1024 * 1024 * 1024
    max_archive_files: int = 50000
    sandbox_uid: int = 1000
    sandbox_gid: int = 1000
    enable_auto_poweroff: bool = True

    @classmethod
    def from_env(cls) -> "DaemonConfig":
        """Load daemon configuration from environment variables."""
        return cls(
            daemon_token=os.environ.get("SANDBOX_DAEMON_TOKEN", "").strip(),
            host=os.environ.get("SANDBOX_DAEMON_HOST", "0.0.0.0").strip() or "0.0.0.0",
            port=_parse_int_env("SANDBOX_DAEMON_PORT", 8890) or 8890,
            scratch_root=os.path.abspath(
                os.environ.get("SCRATCH_ROOT", "/scratch").strip() or "/scratch"
            ),
            jupyter_gateway_url=(
                os.environ.get("JUPYTER_GATEWAY_URL", "http://127.0.0.1:8888")
                .strip()
                .rstrip("/")
                or "http://127.0.0.1:8888"
            ),
            kg_auth_token=(
                os.environ.get("KG_AUTH_TOKEN") or os.environ.get("JUPYTER_TOKEN") or ""
            ).strip(),
            idle_timeout_minutes=_parse_int_env("SANDBOX_IDLE_TIMEOUT_MINUTES", 25) or 25,
            watchdog_check_interval_seconds=(
                _parse_int_env("WATCHDOG_CHECK_INTERVAL_SECONDS", 30) or 30
            ),
            max_archive_extract_bytes=(
                _parse_int_env("MAX_ARCHIVE_EXTRACT_BYTES", 20 * 1024 * 1024 * 1024)
                or 20 * 1024 * 1024 * 1024
            ),
            max_archive_files=_parse_int_env("MAX_ARCHIVE_FILES", 50000) or 50000,
            sandbox_uid=_parse_int_env("SANDBOX_UID", 1000),
            sandbox_gid=_parse_int_env("SANDBOX_GID", 1000),
            enable_auto_poweroff=_parse_bool_env("ENABLE_AUTO_POWEROFF", True),
        )
