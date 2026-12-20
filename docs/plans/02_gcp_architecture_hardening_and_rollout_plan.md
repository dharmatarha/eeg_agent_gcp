# Area 2 Implementation Plan: GCP Cloud Architecture Hardening & Rollout

**Source Review:** [02_gcp_architecture_and_implementation_review.md](../reviews/02_gcp_architecture_and_implementation_review.md)  
**Companion Product Plan:** [01_researcher_workflow_and_scientific_ux_plan.md](01_researcher_workflow_and_scientific_ux_plan.md)  
**Live GCP Baseline (`gcp_dev_setup_progress.txt`):** Project `gen-lang-client-0463970986` (`europe-west4` / `europe-west4-a`) has **Steps 1–3 completed** (APIs enabled, custom VPC `eeg-agent-dev-vpc` + subnets + firewall rules created, Artifact Registry `eeg-agent` created, and `eeg-control-plane-sa` + `eeg-sandbox-vm-sa` provisioned at `$0` idle spend). **Steps 4–10 have not yet been executed.**

**Goal:** Resolve all P0/P1 cloud runtime, security, boot-persistence, and cold-start bugs in code **before** provisioning Steps 4–8, then execute a clean, zero-NAT, reproducible bring-up in `europe-west4` followed by Terraform codification.

---

## 1. Execution Sequence & Dependency Graph

All changes strictly enforce the guardrails in [AGENTS.md](../../AGENTS.md): **two-tier secret isolation** (zero LLM keys or `DATABASE_URL` on the VM), **no `--network host`**, **IPv4 + IPv6 `DOCKER-USER` metadata server drop (`169.254.169.254`)**, **Zip-Slip/Tar-Slip archive bounds**, **`STOPPING → TERMINATED` VM wake safety**, and **offline-runnable unit tests**.

```mermaid
flowchart TD
    subgraph PA["Phase A (P0 — Offline Code & Manifest Fixes Before GCP Step 4, ~2–3 Days)"]
        WA1["WS A.1: Repo Hygiene (.gitignore) &<br/>Git-SHA Image Tagging"]
        WA2["WS A.2: Containerize vm_daemon + COS cloud-init<br/>(Fixes /run tmpfs Wipe & Zero-NAT Catch-22)"]
        WA3["WS A.3: Declarative IAP in service.yaml +<br/>Cryptographic IAP JWT Verification"]
        WA4["WS A.4: Dual-Bucket Read-Only Dataset IAM,<br/>Signed-URL Size Cap & FUSE implicit-dirs"]
    end

    subgraph PB["Phase B (P1 — Cloud Run Resilience, Cold-Start & Ops, ~2–3 Days)"]
        WB1["WS B.1: Durable awaiting_hitl Across Scale-to-Zero<br/>& Graceful SIGTERM Stage-Out"]
        WB2["WS B.2: Single-Archive chroma_data.tar.gz Sync,<br/>LOG_TO_FILE=false & JSON Cloud Logging"]
        WB3["WS B.3: GCS -> Cloud SQL runs_index Recovery<br/>& Automated SQL Backups"]
    end

    subgraph PC["Phase C (Live GCP Dev Bring-Up: Steps 4–10, ~0.5–1 Day)"]
        WC1["Execute Hardened Steps 4–8 in europe-west4<br/>& Run End-to-End Smoke Verification"]
    end

    subgraph PD["Phase D (P2 — Production Infrastructure-as-Code, ~2–3 Days)"]
        WD1["WS D.1: Codify Steps 1–8 into Terraform (infra/terraform/)"]
        WD2["WS D.2 (Optional): Consolidate ChromaDB onto Cloud SQL pgvector"]
    end

    WA1 --> WC1
    WA2 --> WC1
    WA3 --> WC1
    WA4 --> WC1
    WB1 --> WC1
    WB2 --> WC1
    WB3 --> WC1
    WC1 --> WD1
    WD1 --> WD2
```

| Workstream | Review Findings Fixed | Why Critical | Est. Effort |
| :--- | :--- | :--- | :--- |
| **WS A.1** | Finding 2.10 | Protects `gcp_dev_setup_progress.txt` from accidental git commit; replaces mutable `:latest` image deploys with immutable Git SHA tags. | 0.25 day |
| **WS A.2** | Finding 2.3, 2.4, 2.5 | Fixes **P0 VM reboot failure** (`/run/eeg-sandbox/env` lost on `stop`/`start`), solves **Zero-NAT Debian APT Catch-22** via containerized `vm_daemon` on `cos-stable`, and adds Docker `--memory` cgroup limits. | 1.5 days |
| **WS A.3** | Finding 2.1 | Prevents `gcloud run services replace` from silently stripping `--iap` and adds cryptographic ES256 `X-Goog-IAP-JWT-Assertion` verification. | 0.75 day |
| **WS A.4** | Finding 2.6, 2.7 | Isolates raw `datasets` bucket as strictly read-only to the VM (`objectViewer` + Soft Delete), signs `x-goog-content-length-range`, and fixes GCS FUSE `implicit-dirs` + BIDS stat-storms. | 0.75 day |
| **WS B.1** | Finding 2.2 | Allows Cloud Run (`minScale: 0`) to scale to zero during researcher think-time without destroying `awaiting_hitl` plans, and flushes `/stage-out` on `SIGTERM`. | 1–1.5 days |
| **WS B.2** | Finding 2.8, 2.10 | Cuts cold starts from ~20–45s to ~2–3s via single-archive RAG download, eliminates 60 MB container file-log RAM leak, and emits structured GCP JSON logs. | 1 day |
| **WS B.3** | Finding 2.9 | Enables rebuilding `runs_index` in Cloud SQL directly from `gs://<output-bucket>/output/*/run_memory.json`. | 0.5 day |
| **Phase C** | Live Dev Bring-Up | Clean completion of Steps 4–10 in `gen-lang-client-0463970986` (`europe-west4`). | 0.5 day |
| **Phase D** | Finding 2.8, 2.10 | Reproducible `infra/terraform/` modules for staging/prod lab deployments + optional `pgvector` consolidation. | 2–3 days |

---

## 2. Phase A (P0): Offline Code & Manifest Fixes (Do Before GCP Step 4)

### Workstream A.1 — Repository Hygiene & Immutable Image Tagging

1. **Protect Local Setup Progress File (`.gitignore`):**
   * Append `gcp_dev_setup_progress.txt` (and `*.rendered.yaml`) to `.gitignore` so `git status` / `git add` never stages project numbers or personal emails.
2. **Default to Git-SHA Image Tags (`deploy/render_and_deploy.sh`, `deploy/cloudbuild.yaml`):**
   * In `deploy/render_and_deploy.sh:45`, replace `IMAGE_TAG="${IMAGE_TAG:-latest}"` with:
     ```bash
     DEFAULT_GIT_SHA="$(git -C "${SCRIPT_DIR}/.." rev-parse --short=12 HEAD 2>/dev/null || echo 'dev')"
     export IMAGE_TAG="${IMAGE_TAG:-${DEFAULT_GIT_SHA}}"
     ```
   * Pass `--substitutions=_REGION=${REGION},_AR_REPO=${AR_REPO},_IMAGE_TAG=${IMAGE_TAG}` in the Cloud Build invocation so every Cloud Run revision maps 1-to-1 to an auditable, rollback-safe Artifact Registry tag.

---

### Workstream A.2 — Containerize `vm_daemon` on Container-Optimized OS (`cos-stable`) & Fix Boot-Time `/run` Secret Materialization

#### Problem Recap
1. `/run/eeg-sandbox/env` is written once by `bootstrap_vm_host.sh` onto RAM-backed `tmpfs` and disappears as soon as the VM stops (`gcloud compute instances stop` or watchdog `poweroff`), breaking subsequent `instances.start` boots.
2. Raw `debian-12` with `--no-address` and zero Cloud NAT cannot reach `deb.debian.org` or `pypi.org` to install `docker` or `/opt/eeg_agent_gcp/.venv`.
3. `eeg-sandbox-container.service` lacks `--memory`, `--pids-limit`, `--cap-drop=ALL`, and VPC-IP port binding, and `vm_controller.py` prefers static `SANDBOX_VM_PRIVATE_IP` over live GCE API IP discovery.

#### Concrete Implementation Steps

1. **Package `vm_daemon` as an Artifact Registry Container (`docker/Dockerfile.vm_daemon` [new], `deploy/cloudbuild.yaml`):**
   * Create `docker/Dockerfile.vm_daemon`:
     ```dockerfile
     FROM python:3.12-slim
     WORKDIR /app
     RUN pip3 install --no-cache-dir --upgrade pip \
         && pip3 install --no-cache-dir fastapi uvicorn[standard] pydantic google-cloud-storage google-auth
     COPY src/__init__.py ./src/__init__.py
     COPY src/web/__init__.py ./src/web/__init__.py
     COPY src/web/storage.py ./src/web/storage.py
     COPY src/web/gcs_data.py ./src/web/gcs_data.py
     COPY vm_daemon/ ./vm_daemon/
     ENV PYTHONUNBUFFERED=1
     EXPOSE 8890
     CMD ["uvicorn", "vm_daemon.app:app", "--host", "0.0.0.0", "--port", "8890"]
     ```
   * Note on auto-poweroff from a containerized daemon (or systemd host daemon):
     * *Option 1 (Cleanest on `cos-stable` without giving any container root privileges):* Run `vm-daemon` container with `ENABLE_AUTO_POWEROFF=false` exposing `/health` (`watchdog.idle_seconds >= watchdog.idle_timeout_seconds`), and run a tiny **15-line host `systemd` timer (`eeg-poweroff-watcher.timer`)** on `cos-stable` that curls `127.0.0.1:8890/health` every 60s and executes `/sbin/poweroff` on the host when `should_poweroff: true`! That way **neither** container ever needs `sudo`, `--privileged`, or D-Bus socket access!
     * Expose `"should_poweroff": bool` in `IdleWatchdog.status()` (`vm_daemon/watchdog.py:136–152`) when `idle_seconds >= idle_timeout_seconds and not lease_active and busy_kernels == 0`.
   * Add `build-vm-daemon` step to `deploy/cloudbuild.yaml` pushing `${_REGION}-docker.pkg.dev/${PROJECT_ID}/${_AR_REPO}/vm-daemon:${_IMAGE_TAG}`.

2. **Add Boot-Time `Type=oneshot` Secret Fetcher & `cos-stable` `cloud-init` (`vm_daemon/deploy/cloud-init.cos.yaml` [new], `vm_daemon/deploy/eeg-sandbox-secrets.service` [new]):**
   * Create `vm_daemon/deploy/eeg-sandbox-secrets.service` (works identically on both `cos-stable` via `cloud-init` and Debian golden images!):
     * `Type=oneshot`, `RemainAfterExit=yes`, `After=network-online.target`, `Before=eeg-sandbox-container.service eeg-sandbox-daemon.service`.
     * Uses the VM's local GCE Metadata Server **from the host** (`http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token`) to obtain an OAuth token for `eeg-sandbox-vm-sa`, calls `https://secretmanager.googleapis.com/v1/projects/${PROJECT_ID}/secrets/eeg-kg-auth-token/versions/latest:access` and `eeg-sandbox-daemon-token/versions/latest:access` over **Private Google Access** (using standard `curl` + `python3` base64 decode—**zero `gcloud` SDK dependency on `cos-stable`!**), and atomically writes `/run/eeg-sandbox/env` (`chmod 0600`) on **every boot**.
   * Create `vm_daemon/deploy/cloud-init.cos.yaml` automating:
     1. Formatting (if unformatted) and mounting `/dev/disk/by-id/google-scratch` to `/scratch` (`ext4`, `nosuid,nodev,noexec`), creating `/scratch/{data,output,tmp}` owned by `1000:1000`.
     2. Boot-time `eeg-netfilter-hardening.service` (`Type=oneshot`, `After=docker.service`, `Before=eeg-sandbox-container.service`):
        ```bash
        # Block GCE Metadata Server (IPv4 + IPv6) from all bridged Docker containers
        iptables -C DOCKER-USER -d 169.254.169.254/32 -j DROP 2>/dev/null || \
          iptables -I DOCKER-USER -d 169.254.169.254/32 -j DROP
        ip6tables -C DOCKER-USER -d fe80::/10 -j DROP 2>/dev/null || \
          ip6tables -I DOCKER-USER -d fe80::/10 -j DROP
        # Block sandbox container bridge (docker0) from talking to host ports (:8890 daemon, :22 SSH)
        iptables -C INPUT -i docker0 -p tcp --dport 8890 -j DROP 2>/dev/null || \
          iptables -I INPUT -i docker0 -p tcp --dport 8890 -j DROP
        iptables -C INPUT -i docker0 -p tcp --dport 22 -j DROP 2>/dev/null || \
          iptables -I INPUT -i docker0 -p tcp --dport 22 -j DROP
        ```
     3. Configuring `docker-credential-gcr configure-docker --registries=${REGION}-docker.pkg.dev` on boot, pulling `sandbox:${IMAGE_TAG}` and `vm-daemon:${IMAGE_TAG}`, and starting both services.

3. **Add Cgroup Resource & Security Flags to `eeg-sandbox-container.service` (`vm_daemon/deploy/eeg-sandbox-container.service`):**
   * Update `ExecStart` in `eeg-sandbox-container.service` (and `cloud-init.cos.yaml`):
     ```ini
     ExecStart=/usr/bin/docker run --rm --name eeg-sandbox \
       --user 1000:1000 \
       --memory=${SANDBOX_CONTAINER_MEMORY} \
       --memory-swap=${SANDBOX_CONTAINER_MEMORY} \
       --shm-size=2g \
       --pids-limit=512 \
       --cap-drop=ALL \
       --security-opt=no-new-privileges \
       --sysctl net.ipv6.conf.all.disable_ipv6=1 \
       -p ${VM_BIND_IP}:8888:8888 \
       -e KG_AUTH_TOKEN=${KG_AUTH_TOKEN} \
       -e MPLBACKEND=Agg \
       -e MNE_DATA=/opt/mne_data \
       -v /scratch/data:/mnt/data:ro \
       -v /scratch/output:/output:rw \
       ${SANDBOX_IMAGE_URI}
     ```
     *(Default `SANDBOX_CONTAINER_MEMORY=26g` on 32 GB `e2-highmem-4` dev VM, or `54g` on 64 GB `n4-highmem-8` / `e2-highmem-8` prod VM, always reserving ≥ 6–10 GB for the Linux kernel, page cache, `dockerd`, and `vm-daemon` so a leaky MNE cell triggers an isolated container OOM rather than wedging the VM!)*

4. **Fix Private IP Discovery Precedence (`src/web/vm_controller.py:173–175`):**
   * Change `vm_ip = self.config.private_ip or discovered_ip` → `vm_ip = discovered_ip or self.config.private_ip` so live Compute Engine NIC discovery always wins if the dev VM is recreated with a new DHCP lease.

#### Verification
* Add unit tests in `tests/test_vm_daemon.py`, `tests/test_web/test_vm_controller.py`, and `tests/test_deploy_packaging.py` asserting:
  * `discovered_ip` overrides stale `private_ip` when `instances.get()` returns a valid NIC IP.
  * `eeg-sandbox-container.service` & `cloud-init.cos.yaml` include `--memory=`, `--cap-drop=ALL`, `--security-opt=no-new-privileges`, `169.254.169.254/32` DROP, and `eeg-sandbox-secrets.service` `Before=` ordering.

---

### Workstream A.3 — Declarative Direct IAP in `service.yaml` & Cryptographic `X-Goog-IAP-JWT-Assertion` Verification

#### Concrete Implementation Steps

1. **Pin Direct IAP Declaratively in `deploy/service.yaml` (`deploy/service.yaml:5–18`):**
   * Add `run.googleapis.com/iap-enabled: "true"` and `run.googleapis.com/ingress: all` to `metadata.annotations` in `deploy/service.yaml` (gated by `${IAP_ENABLED:-true}` in `deploy/render_and_deploy.sh`) so subsequent `gcloud run services replace` deployments **never strip Direct IAP**.
   * Add `IAP_EXPECTED_AUDIENCE` env var to the `backend` container in `deploy/service.yaml`:
     ```yaml
     - name: IAP_EXPECTED_AUDIENCE
       value: "/projects/${PROJECT_NUMBER}/locations/${REGION}/services/${SERVICE_NAME}"
     ```
     *(Include `PROJECT_NUMBER` in `REQUIRED_VARS` & `SUBST_LIST` in `deploy/render_and_deploy.sh`.)*

2. **Verify `X-Goog-IAP-JWT-Assertion` Cryptographically (`src/web/auth.py`, `src/web/server.py`):**
   * Implement `verify_iap_jwt_email(jwt_assertion: Optional[str], expected_audience: Optional[str] = None) -> Optional[str]` in `src/web/auth.py` using `google.oauth2.id_token.verify_token` (already available via `google-auth` in `requirements-web.txt`):
     ```python
     from google.auth.transport import requests as google_auth_requests
     from google.oauth2 import id_token

     IAP_CERTS_URL = "https://www.gstatic.com/iap/verify/public_key-jwk"
     _AUTH_REQUEST = None

     def verify_iap_jwt_email(
         jwt_assertion: Optional[str],
         expected_audience: Optional[str] = None,
     ) -> Optional[str]:
         aud = (expected_audience if expected_audience is not None else os.environ.get("IAP_EXPECTED_AUDIENCE", "")).strip()
         if not jwt_assertion or not jwt_assertion.strip() or not aud:
             return None
         ...
         claims = id_token.verify_token(
             jwt_assertion.strip(),
             _get_auth_request(),
             audience=aud,
             certs_url=IAP_CERTS_URL,
         )
         if claims.get("iss") != "https://cloud.google.com/iap":
             return None
         return extract_iap_user_email(claims.get("email"))
     ```
   * Add `resolve_authenticated_user(email_header: Optional[str], jwt_header: Optional[str]) -> Optional[str]` in `src/web/auth.py`:
     * When `IAP_EXPECTED_AUDIENCE` is configured (or `K_SERVICE` is set in production unless explicitly disabled for tests), **require a valid signed `X-Goog-IAP-JWT-Assertion`** and return the verified `claims["email"]`—rejecting forged plaintext `X-Goog-Authenticated-User-Email` headers!
     * When `IAP_EXPECTED_AUDIENCE` is unset (local dev / existing unit tests), fall back cleanly to `extract_iap_user_email(email_header)`.
   * Update `get_auth_config`, `create_run`, and `delete_run` in `src/web/server.py` to accept `x_goog_iap_jwt_assertion: Optional[str] = Header(None, alias="X-Goog-IAP-JWT-Assertion")` and call `resolve_authenticated_user(...)`.

#### Verification
* **Unit tests (`tests/test_web/test_auth.py`, `tests/test_web/test_server.py`):**
  * Test with `IAP_EXPECTED_AUDIENCE` set: forged `X-Goog-Authenticated-User-Email` without valid `X-Goog-IAP-JWT-Assertion` returns `None` (`403` on `DELETE /api/runs/{id}`), whereas a mock-verified ES256 JWT matching `aud` and `iss` succeeds.

---

### Workstream A.4 — Dual-Bucket Read-Only Dataset Isolation, Cryptographic Signed-URL Size Caps & GCS FUSE Tuning

#### Concrete Implementation Steps

1. **Dual-Bucket Least-Privilege Storage Topology (`deploy/service.yaml`, `deploy/render_and_deploy.sh`, `docs/dev_infrastructure_setup.md`):**
   * Because `src/web/server.py` and `deploy/service.yaml` **already separate `GCS_DATA_BUCKET` and `GCS_OUTPUT_BUCKET`**, use two regional buckets instead of one shared bucket:
     * **`${DATA_BUCKET_NAME}` (`${PROJECT_ID}-eeg-data-dev`):** Holds `datasets/...` (and `rag/...`).
       * `eeg-control-plane-sa`: `roles/storage.objectUser`
       * **`eeg-sandbox-vm-sa`: `roles/storage.objectViewer` (STRICTLY READ-ONLY!)**
       * Enable **14-day GCS Soft Delete** (`--soft-delete-duration=14d`) + CORS + 7-day `AbortIncompleteMultipartUpload`.
     * **`${OUTPUT_BUCKET_NAME}` (`${PROJECT_ID}-eeg-output-dev`):** Holds `output/{run_id}/...`.
       * `eeg-control-plane-sa`: `roles/storage.objectUser`
       * `eeg-sandbox-vm-sa`: `roles/storage.objectUser` (needed for `/stage-out`).
   * Even in a worst-case VM host compromise, raw lab datasets and the RAG knowledge base cannot be modified, poisoned, or deleted by the Sandbox VM!

2. **Bind `x-goog-content-length-range` into V4 Signed Upload URLs (`src/web/gcs_data.py:278–305`, `docs/dev_infrastructure_setup.md:235–244`):**
   * In `generate_upload_urls()` (`src/web/gcs_data.py`):
     * Construct `signed_headers = {"x-goog-content-length-range": f"0,{MAX_UPLOAD_FILE_BYTES}"}` (and `"x-goog-resumable": "start"` when `use_resumable` is `True`).
     * Pass `headers=signed_headers` to `blob.generate_signed_url(...)` and merge `signed_headers` into `required_headers` returned to the frontend.
     * Because `uploadBlobWithPut` (`ui/src/lib/api.ts:281`) and `uploadBlobResumable` (`ui/src/lib/api.ts:357`) already send every entry in `descriptor.required_headers`, the browser requires zero extra wiring—only add `"x-goog-content-length-range"` to `responseHeader` in `/tmp/eeg-gcs-cors.json` (`docs/dev_infrastructure_setup.md:235–244`)!

3. **Add `implicit-dirs` & Short Stat Cache to GCS FUSE + Parallelize `verify_consistency` (`deploy/service.yaml:29`, `src/tools/dataset_explorer.py:139–159`):**
   * In `deploy/service.yaml:29`, update `mountOptions` to:
     ```yaml
     mountOptions: "implicit-dirs,only-dir=datasets,metadata-cache:ttl-secs=10,stat-cache-max-size-mb=32"
     ```
     *Why this is safe and fast:* `/api/data/browse` uses the direct GCS List API (instant 0-second visibility after upload), while Phase 0–1 `os.walk` + MNE header peeks now see virtual BIDS directories without `dir/` placeholder blobs and reuse a 10-second stat cache instead of issuing 1,000+ redundant HTTPS RPCs!
   * In `src/tools/dataset_explorer.py:140–159`, wrap the per-file `mne.io.read_raw(f_path, preload=False)` loop inside `ThreadPoolExecutor(max_workers=min(8, len(files_to_check)))` (preserving `finally: raw.close()` inside the worker function), cutting 50-subject BIDS consistency checks over GCS FUSE by ~5–7×.

#### Verification
* Update `tests/test_web/test_gcs_data.py`, `tests/test_tools/test_dataset_explorer.py`, and `tests/test_deploy_packaging.py` to assert `x-goog-content-length-range` header signing, parallel consistency check determinism, and `implicit-dirs` presence in `deploy/service.yaml`.

---

## 3. Phase B (P1): Cloud Run Lifecycle Resilience, Cold-Start Speed & Observability

### Workstream B.1 — Preserve `awaiting_hitl` Across Cloud Run Scale-to-Zero & Graceful `SIGTERM` Flush

#### Concrete Implementation Steps

1. **Keep `awaiting_hitl` Durable Across Container Scale-to-Zero (`src/web/db.py:831–847`, `src/web/server.py`):**
   * In `mark_interrupted_runs()` (`src/web/db.py:835–838`), exclude `'awaiting_hitl'` when `is_postgres_target(db_path)` (or whenever checkpoint tables exist for that `run_id`):
     ```sql
     UPDATE runs_index
     SET status = 'failed', failure_reason = COALESCE(failure_reason, 'interrupted')
     WHERE status NOT IN ('completed', 'failed', 'awaiting_hitl')
     ```
   * Add `_rehydrate_hitl_run_if_needed(resolved_id: str) -> Optional[dict]` in `src/web/server.py`:
     * Called by `GET /api/runs/{run_id}/state`, `POST /api/runs/{run_id}/hitl`, and `WS /api/runs/{run_id}/stream` when `resolved_id` is not in memory (`active_runs`), `get_run_by_id(db_target, resolved_id)["status"] == "awaiting_hitl"`, and `PostgresSaver` / `SqliteSaver` holds a valid checkpoint snapshot at `approval_gate` (`state.next == ("approval_gate",)`).
     * Reconstructs the active run entry from `runs_index` + checkpoint `state.values` so clicking **Approve**, **Request Plan Revision**, or **Reject** hours later (after Cloud Run scaled to zero and cold-started fresh!) resumes Phase 1 revision or Phase 3 VM execution seamlessly!

2. **Graceful `SIGTERM` Shutdown Hook During Phase 3 (`src/web/server.py:449–461`):**
   * In `lifespan()` `finally:` block (invoked by Uvicorn on Cloud Run `SIGTERM` before the 10-second `SIGKILL` window):
     * If a run is actively in Phase 3 (`EXECUTING` / `REVIEWING`), immediately set `run["cancel_event"].set()`, flush `_persist_partial_run_artifacts()`, mark `failure_reason = "cloud_run_instance_shutdown"`, and issue a fast best-effort `vm_controller.stage_out(..., upload_outputs=True, release_lease=True)` (`timeout=6.0`) so intermediate outputs on `/scratch` are saved to GCS and the VM lease is released cleanly.
   * Document in `deploy/service.yaml` comments: keep `minScale: "0"` for dev (`$0` idle cost), and set `minScale: "1"` during active multi-hour batch cohort processing if researchers close browser tabs during 40+ minute runs.

---

### Workstream B.2 — Fast Single-Archive `chroma_data` Bootstrap, `LOG_TO_FILE=false` & Structured Cloud Logging

#### Concrete Implementation Steps

1. **Single-Archive RAG Snapshot Sync (`scripts/package_rag_archive.py` [new], `docker/entrypoint.backend.sh`, `deploy/service.yaml`):**
   * Add `scripts/package_rag_archive.py`: packages local `chroma_data/` (`chroma.sqlite3`, HNSW segment dirs, and `docstore/` KV files) into a deterministic, path-validated `chroma_data.tar.gz` and uploads it to `gs://${DATA_BUCKET_NAME}/rag/chroma_data.tar.gz`.
   * Extend `docker/entrypoint.backend.sh`:
     * Support `CHROMA_GCS_ARCHIVE_URI="gs://${DATA_BUCKET_NAME}/rag/chroma_data.tar.gz"`: streams the single object into `/tmp` and extracts via `vm_daemon/archive_guard.py:safe_extract_tar()` into staging before promoting `chroma.sqlite3` last (retaining `CHROMA_GCS_URI` multi-object fallback if the `.tar.gz` object is absent).
     * Result: replaces 2,000+ sequential/8-way small-object HTTPS GETs (~20–45s) with **one contiguous regional GCS stream (~1.5–2.5s)**.

2. **Eliminate Container File-Log RAM Leak & Emit Structured Cloud Logging JSON (`src/utils/logging_config.py`, `deploy/service.yaml`):**
   * In `src/utils/logging_config.py:28`:
     * Default `LOG_TO_FILE` to `"False"` automatically whenever `os.environ.get("K_SERVICE")` is non-empty (Cloud Run runtime detection), and also set `LOG_TO_FILE=false` explicitly in `deploy/service.yaml` (reclaiming up to 60 MB of container RAM).
     * When `STRUCTURED_JSON_LOGS=true` (or `K_SERVICE` is set), attach a lightweight JSON formatter outputting single-line records:
       ```json
       {"severity": "INFO", "message": "...", "logger": "eeg_agent.web", "logging.googleapis.com/sourceLocation": {"file": "server.py", "line": 1430}}
       ```
       preserving multi-line `exc_info` stack traces inside a single Cloud Logging entry.

---

### Workstream B.3 — Cloud SQL Disaster-Recovery Resync from GCS & Automated Backups

* **Target Files:** `src/web/db.py:745–829`, `src/web/server.py`, `docs/dev_infrastructure_setup.md`.
* **Implementation:**
  1. Add `sync_past_runs_from_artifact_store(db_path: str, store: RunArtifactStore) -> int` in `src/web/db.py`:
     * Lists `<prefix>/<run_id>/run_memory.json` blobs in `GcsArtifactStore` (using a prefix scan over `output/`) and upserts any missing `run_id` rows into `runs_index`.
  2. Call `sync_past_runs_from_artifact_store()` on `server.py` startup **only when `is_gcs_output_enabled()` is True AND `runs_index` has 0 rows** (fresh/restored Cloud SQL instance), plus expose an admin-authenticated endpoint `POST /api/admin/runs/resync` (`is_admin_authorized` required) for on-demand reconciliation.

---

## 4. Phase C: Hardened Resumption Runbook for `gen-lang-client-0463970986` (Steps 4–10)

Once Phase A & Phase B pass `.venv/bin/pytest -q` locally, resume directly from your saved state in `gcp_dev_setup_progress.txt`:

### Step 0 — Re-export Saved Environment Variables (`europe-west4`)

```bash
export PROJECT_ID="gen-lang-client-0463970986"
export PROJECT_NUMBER="878753419426"
export REGION="europe-west4"
export ZONE="${REGION}-a"

export VPC_NAME="eeg-agent-dev-vpc"
export CLOUDRUN_SUBNET="eeg-cloudrun-egress-subnet"
export CLOUDRUN_SUBNET_CIDR="10.10.1.0/24"
export VM_SUBNET="eeg-sandbox-vm-subnet"
export VM_SUBNET_CIDR="10.10.2.0/28"

export DATA_BUCKET_NAME="${PROJECT_ID}-eeg-data-dev"
export OUTPUT_BUCKET_NAME="${PROJECT_ID}-eeg-output-dev"
export AR_REPO="eeg-agent"
export SQL_INSTANCE="eeg-agent-dev-pg"
export VM_NAME="eeg-sandbox-dev"
export SERVICE_NAME="eeg-agent-dev"

export CONTROL_PLANE_SA="eeg-control-plane-sa"
export SANDBOX_VM_SA="eeg-sandbox-vm-sa"
export CONTROL_PLANE_EMAIL="${CONTROL_PLANE_SA}@${PROJECT_ID}.iam.gserviceaccount.com"
export SANDBOX_VM_EMAIL="${SANDBOX_VM_SA}@${PROJECT_ID}.iam.gserviceaccount.com"
export DEV_USER_EMAIL="adam.boncz@gmail.com"
```

### Step 4 (Hardened) — Provision Dual GCS Buckets (Read-Only Datasets + Soft Delete)

```bash
# 1. Raw Datasets & RAG Bucket (14-day Soft Delete enabled)
gcloud storage buckets create "gs://${DATA_BUCKET_NAME}" \
  --location="${REGION}" \
  --uniform-bucket-level-access \
  --public-access-prevention \
  --soft-delete-duration=14d

# 2. Run Outputs Bucket
gcloud storage buckets create "gs://${OUTPUT_BUCKET_NAME}" \
  --location="${REGION}" \
  --uniform-bucket-level-access \
  --public-access-prevention \
  --soft-delete-duration=7d

# 3. Least-privilege IAM: Sandbox VM gets STRICTLY READ-ONLY on DATA_BUCKET_NAME
gcloud storage buckets add-iam-policy-binding "gs://${DATA_BUCKET_NAME}" \
  --member="serviceAccount:${CONTROL_PLANE_EMAIL}" --role="roles/storage.objectUser"
gcloud storage buckets add-iam-policy-binding "gs://${DATA_BUCKET_NAME}" \
  --member="serviceAccount:${SANDBOX_VM_EMAIL}" --role="roles/storage.objectViewer"

gcloud storage buckets add-iam-policy-binding "gs://${OUTPUT_BUCKET_NAME}" \
  --member="serviceAccount:${CONTROL_PLANE_EMAIL}" --role="roles/storage.objectUser"
gcloud storage buckets add-iam-policy-binding "gs://${OUTPUT_BUCKET_NAME}" \
  --member="serviceAccount:${SANDBOX_VM_EMAIL}" --role="roles/storage.objectUser"
```
Apply CORS (including `x-goog-content-length-range` and `x-goog-resumable`) and 7-day incomplete multipart abort lifecycle rule to `gs://${DATA_BUCKET_NAME}`, then upload `chroma_data.tar.gz` to `gs://${DATA_BUCKET_NAME}/rag/chroma_data.tar.gz`.

### Step 5 & Step 6 (Hardened) — Secret Manager + Cloud SQL with Automated Backups

* Run Step 5 from `docs/dev_infrastructure_setup.md` unchanged (two-tier secret bindings are already least-privilege).
* Run Step 6 adding `--backup-start-time=03:00` and `--availability-type=ZONAL` on `db-f1-micro` (`eeg-agent-dev-pg`).

### Step 7 & Step 8 (Hardened) — Build All 5 Images, Provision `cos-stable` Private VM & Deploy Cloud Run + Direct IAP

1. **Build & Push Images (`ingress`, `frontend`, `backend`, `sandbox`, `vm-daemon`) via Cloud Build:**
   ```bash
   export IMAGE_TAG="$(git rev-parse --short=12 HEAD)"
   gcloud builds submit --config=deploy/cloudbuild.yaml \
     --substitutions="_REGION=${REGION},_AR_REPO=${AR_REPO},_IMAGE_TAG=${IMAGE_TAG}" .
   ```
2. **Reserve Static Private IP & Create `cos-stable` Sandbox VM (Zero Cloud NAT, Zero Manual SSH Bootstrap):**
   ```bash
   gcloud compute addresses create "${VM_NAME}-ip" \
     --region="${REGION}" --subnet="${VM_SUBNET}"
   export VM_PRIVATE_IP="$(gcloud compute addresses describe "${VM_NAME}-ip" --region="${REGION}" --format='value(address)')"

   # Render cloud-init.cos.yaml and boot cos-stable VM
   gcloud compute instances create "${VM_NAME}" \
     --zone="${ZONE}" \
     --machine-type="e2-highmem-4" \
     --subnet="${VM_SUBNET}" \
     --private-network-ip="${VM_PRIVATE_IP}" \
     --no-address \
     --tags="eeg-sandbox-vm" \
     --service-account="${SANDBOX_VM_EMAIL}" \
     --scopes="https://www.googleapis.com/auth/cloud-platform" \
     --metadata=block-project-ssh-keys=TRUE \
     --metadata-from-file=user-data=/tmp/cloud-init.rendered.yaml \
     --image-family=cos-stable \
     --image-project=cos-cloud \
     --boot-disk-size=30GB \
     --boot-disk-type=pd-ssd \
     --create-disk="name=${VM_NAME}-scratch,size=100GB,type=pd-ssd,device-name=scratch,auto-delete=yes"
   ```
3. **Verify Metadata Isolation & Reboot Persistence, Then Stop VM (`$0` Idle):**
   * SSH via IAP (`gcloud compute ssh "${VM_NAME}" --zone="${ZONE}" --tunnel-through-iap`), confirm `docker exec eeg-sandbox` cannot reach `169.254.169.254` or `host:8890`, stop the VM, start it once, and verify `/run/eeg-sandbox/env` + `:8890/health` come up automatically without human intervention; then `gcloud compute instances stop "${VM_NAME}" --zone="${ZONE}"`.
4. **Deploy Cloud Run Multi-Container Service & Bind Direct IAP:**
   * Run `./deploy/render_and_deploy.sh` (with `run.googleapis.com/iap-enabled: "true"` baked into `deploy/service.yaml`), bind `service-${PROJECT_NUMBER}@gcp-sa-iap.iam.gserviceaccount.com` as sole `roles/run.invoker`, and grant `user:${DEV_USER_EMAIL}` `roles/iap.secureWebAccessor`.

---

## 5. Phase D (P2): Production Infrastructure-as-Code (`infra/terraform/`) & Optional `pgvector`

Once the dev project passes full Tier-3 smoke tests, codify the infrastructure so staging and production research-lab deployments require zero manual `gcloud` commands:

1. **Modular Terraform Layout (`infra/terraform/`):**
   * `variables.tf` / `environments/dev.tfvars` / `environments/prod.tfvars` (`machine_type = "n4-highmem-8"`, `disk_type = "hyperdisk-balanced"`, `sql_tier = "db-custom-1-3840"`).
   * `network.tf` — Custom VPC, Direct VPC Egress `/24` subnet, Sandbox `/28` subnet with Private Google Access, static internal IP, `allow-cloudrun-to-eeg-sandbox` & `allow-iap-ssh` firewall rules.
   * `iam.tf` — `eeg-control-plane-sa`, `eeg-sandbox-vm-sa`, custom `eegSandboxStarter` role, self-scoped `serviceAccountTokenCreator`, per-secret `secretAccessor` bindings.
   * `storage.tf` — `data` & `output` regional buckets, Soft Delete, CORS locked to exact Cloud Run origin URL, `objectViewer` vs `objectUser` bindings.
   * `sql.tf` — Cloud SQL PostgreSQL 16 (`deletion_protection = true` in prod, daily backups).
   * `sandbox_vm.tf` — `google_compute_instance` (`cos-stable`, rendered `cloud-init`, `lifecycle { ignore_changes = [desired_status] }` so Terraform applies do not restart/wake a sleeping VM unnecessarily).
   * `cloud_run.tf` — `google_cloud_run_v2_service` (3 containers, GCS FUSE CSI volume, Direct VPC Egress, Cloud SQL volume, IAP enabled) + `google_iap_web_cloud_run_service_iam_member`.

2. **Optional Strategic Upgrade — Consolidate ChromaDB onto Cloud SQL `pgvector`:**
   * When moving production Cloud SQL from `db-f1-micro` (0.6 GB RAM) to `db-custom-1-3840` (3.75 GB RAM):
     * Enable `CREATE EXTENSION IF NOT EXISTS vector;` on Cloud SQL.
     * Add `PGVector` (`langchain-postgres`) adapter alongside `Chroma` in `src/tools/rag_search.py` and `scripts/ingest_rag_data.py` (selected via `RAG_BACKEND=pgvector|chroma`).
     * Benefits: drops Cloud Run backend memory limit from `3Gi` → `1.5Gi`, removes `CHROMA_GCS_ARCHIVE_URI` startup downloads completely (`<2s` cold starts), and allows updating the lab's literature corpus live without redeploying containers.
