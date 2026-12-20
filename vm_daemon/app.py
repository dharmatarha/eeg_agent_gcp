"""FastAPI VM Host Control Daemon (`:8890`) for the Compute Engine sandbox."""

import asyncio
from contextlib import asynccontextmanager
import hmac
import json
import logging
from typing import Any, Callable, Optional
import urllib.request

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from vm_daemon.archive_guard import ArchiveSecurityError
from vm_daemon.config import DaemonConfig
from vm_daemon.staging import stage_in_dataset, stage_out_run
from vm_daemon.watchdog import IdleWatchdog

logger = logging.getLogger("eeg_agent.vm_daemon.app")


class LeaseRequest(BaseModel):
    run_id: str = Field(..., min_length=1)
    ttl_seconds: int = Field(240, ge=30, le=1800)


class StageInRequest(BaseModel):
    run_id: str = Field(..., min_length=1)
    dataset_rel_path: str = Field("")
    gcs_data_bucket: str = Field("")
    gcs_data_prefix: str = Field("datasets")
    extract_archive: bool = True
    clean_existing: bool = True
    reference_derivative_run_ids: list[str] = Field(default_factory=list)
    output_bucket: Optional[str] = None
    skip_raw_dataset: bool = False


class StageOutRequest(BaseModel):
    run_id: str = Field(..., min_length=1)
    gcs_output_bucket: Optional[str] = None
    gcs_output_prefix: str = Field("output")
    upload_outputs: bool = True
    cleanup_scratch: bool = True
    cleanup_data: bool = True
    release_lease: bool = True


def _probe_jupyter_gateway(gateway_url: str, kg_auth_token: str = "") -> tuple[bool, Optional[str]]:
    headers = {"Authorization": f"token {kg_auth_token}"} if kg_auth_token else {}
    req = urllib.request.Request(
        f"{gateway_url.rstrip('/')}/api/kernelspecs", headers=headers, method="GET"
    )
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            if status == 200:
                json.loads(resp.read().decode("utf-8"))
                return True, None
            return False, f"HTTP {status}"
    except Exception as exc:
        return False, str(exc)


def create_daemon_app(
    config: Optional[DaemonConfig] = None,
    storage_client: Any = None,
    watchdog: Optional[IdleWatchdog] = None,
    jupyter_health_fn: Optional[Callable[[], tuple[bool, Optional[str]]]] = None,
) -> FastAPI:
    """Create a configured `:8890` VM Control Daemon FastAPI instance."""
    cfg = config or DaemonConfig.from_env()
    wd = watchdog or IdleWatchdog(
        idle_timeout_seconds=float(cfg.idle_timeout_minutes) * 60.0,
        jupyter_gateway_url=cfg.jupyter_gateway_url,
        kg_auth_token=cfg.kg_auth_token,
        enable_auto_poweroff=cfg.enable_auto_poweroff,
    )
    staging_lock = asyncio.Lock()

    async def _watchdog_loop() -> None:
        interval = max(1, int(cfg.watchdog_check_interval_seconds))
        while True:
            try:
                await asyncio.to_thread(wd.evaluate_once)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Watchdog check failed: %s", exc)
            await asyncio.sleep(interval)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        task = asyncio.create_task(_watchdog_loop())
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    daemon_app = FastAPI(
        title="EEG-ADK Sandbox VM Control Daemon",
        version="0.1.0",
        lifespan=lifespan,
    )

    def require_bearer_token(
        authorization: Optional[str] = Header(None, alias="Authorization"),
    ) -> None:
        expected = cfg.daemon_token.strip()
        if not expected:
            raise HTTPException(
                status_code=503,
                detail="SANDBOX_DAEMON_TOKEN is not configured on this VM.",
            )
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Missing Bearer authorization token.")
        presented = authorization[len("Bearer ") :].strip()
        if not presented or not hmac.compare_digest(presented, expected):
            raise HTTPException(status_code=401, detail="Invalid sandbox daemon token.")

    @daemon_app.get("/health", dependencies=[Depends(require_bearer_token)])
    async def health():
        probe = jupyter_health_fn or (
            lambda: _probe_jupyter_gateway(cfg.jupyter_gateway_url, cfg.kg_auth_token)
        )
        ready, detail = await asyncio.to_thread(probe)
        payload = {
            "status": "ok" if ready else "degraded",
            "jupyter_ready": bool(ready),
            "jupyter_detail": detail,
            "watchdog": wd.status(),
        }
        return JSONResponse(status_code=200 if ready else 503, content=payload)

    @daemon_app.post("/lease", dependencies=[Depends(require_bearer_token)])
    async def lease(req: LeaseRequest):
        ttl = max(30, min(1800, int(req.ttl_seconds)))
        info = wd.renew_lease(req.run_id, ttl)
        return JSONResponse(content=info)

    @daemon_app.post("/stage-in", dependencies=[Depends(require_bearer_token)])
    async def stage_in(req: StageInRequest):
        wd.renew_lease(req.run_id, max(300, cfg.idle_timeout_minutes * 60))
        async with staging_lock:
            try:
                result = await asyncio.to_thread(
                    stage_in_dataset,
                    scratch_root=cfg.scratch_root,
                    run_id=req.run_id,
                    dataset_rel_path=req.dataset_rel_path,
                    gcs_data_bucket=req.gcs_data_bucket,
                    gcs_data_prefix=req.gcs_data_prefix,
                    extract_archive=req.extract_archive,
                    clean_existing=req.clean_existing,
                    reference_derivative_run_ids=req.reference_derivative_run_ids,
                    output_bucket=req.output_bucket,
                    skip_raw_dataset=req.skip_raw_dataset,
                    max_archive_extract_bytes=cfg.max_archive_extract_bytes,
                    max_archive_files=cfg.max_archive_files,
                    sandbox_uid=cfg.sandbox_uid,
                    sandbox_gid=cfg.sandbox_gid,
                    storage_client=storage_client,
                )
            except (ValueError, ArchiveSecurityError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        wd.renew_lease(req.run_id, max(300, cfg.idle_timeout_minutes * 60))
        return JSONResponse(content=result)

    @daemon_app.post("/stage-out", dependencies=[Depends(require_bearer_token)])
    async def stage_out(req: StageOutRequest):
        wd.renew_lease(req.run_id, 300)
        async with staging_lock:
            try:
                result = await asyncio.to_thread(
                    stage_out_run,
                    scratch_root=cfg.scratch_root,
                    run_id=req.run_id,
                    gcs_output_bucket=req.gcs_output_bucket,
                    gcs_output_prefix=req.gcs_output_prefix,
                    upload_outputs=req.upload_outputs,
                    cleanup_scratch=req.cleanup_scratch,
                    cleanup_data=req.cleanup_data,
                    storage_client=storage_client,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        if req.release_lease:
            wd.release_lease(req.run_id)
        return JSONResponse(content=result)

    return daemon_app


app = create_daemon_app()
