# Part 2 Review: High-Level GCP Cloud Architecture & Implementation Audit

**Project:** `eeg_agent_gcp` (EEG-ADK Multi-Agent System — GCP Cloud Edition)  
**Review Scope:** Evaluation of the high-level GCP service topology, security/cost/reliability trade-offs against GCP alternatives, and a deep line-by-line audit of the concrete cloud implementation (`deploy/`, `docker/`, `src/web/`, `src/tools/`, `vm_daemon/`, and `docs/dev_infrastructure_setup.md`).

---

## 1. Executive Architectural Verdict & Current Maturity Snapshot

### 1.1 Overall Assessment
`eeg_agent_gcp` is **far more mature than a typical in-development cloud migration prototype**:
* **Codebase Completeness:** All seven planned GCP adaptation layers—Cloud SQL PostgreSQL (`runs_index` + `PostgresSaver` checkpoint pruning), `GcsArtifactStore` streaming plot offload, direct GCS List browsing + keyless IAM `signBlob` V4 Signed URLs, Compute Engine `STOPPING → TERMINATED → RUNNING` lifecycle orchestration, the `:8890` VM Host Control Daemon (with hardened Zip-Slip/Tar-Slip archive guards and lease-aware `poweroff` watchdog), multi-container Cloud Run packaging, and optional Vertex AI ADC inference—are **already implemented and backed by 293 passing offline `pytest` tests (`5.7s` runtime)**.
* **Live GCP Provisioning Progress (`gcp_dev_setup_progress.txt`):** In dev project `gen-lang-client-0463970986` (`europe-west4`), Steps 1–3 (APIs, custom VPC/subnets/firewall rules, Artifact Registry, and least-privilege `eeg-control-plane-sa` + `eeg-sandbox-vm-sa` IAM roles) are complete, with Steps 4–10 (GCS bucket, Secret Manager, Cloud SQL, Sandbox VM, and Cloud Run + Direct IAP) queued next.

### 1.2 Why Performing This Audit *Right Now* Pays Off
Because live provisioning is paused right before **Steps 4–8**, auditing the code and deployment scripts revealed **several high-impact cloud runtime bugs that unit tests cannot catch**—including:
1. A **guaranteed VM boot failure after the first `stop`/`start` cycle** (`/run/eeg-sandbox/env` lives on volatile `tmpfs` and is not regenerated on reboot before `systemd` starts the container and daemon),
2. A **Zero-NAT Debian 12 provisioning Catch-22** in Step 7 (`--no-address` + no Cloud NAT prevents `apt-get` / `pip` installation on raw `debian-12`),
3. **`gcloud run services replace` potentially wiping imperative `--iap` settings** on subsequent deployments unless `run.googleapis.com/iap-enabled: "true"` is declared in `deploy/service.yaml`,
4. **Cloud Run `minScale: "0"` scaling down mid-run or mid-HITL** once browser tabs disconnect, and
5. **Missing Docker `--memory` cgroup limits** in `eeg-sandbox-container.service` and **missing explicit `implicit-dirs`** on GCS FUSE.

Fixing these before executing Steps 4–8 will make the upcoming cloud bring-up dramatically smoother and more secure.

---

## 2. High-Level GCP Topology Evaluation (Service Fit & Alternatives)

### 2.1 Why the Core Service Choices Are Right for Academic Neuroimaging

```mermaid
flowchart TB
    User["Researcher Browser"] -->|"HTTPS + WebSocket"| IAP["Cloud Run Direct IAP (--iap)"]
    subgraph CR["Cloud Run Gen2 Multi-Container (maxScale=1, 2 vCPU / 4 GiB)"]
        Nginx["Ingress Proxy (:8080)<br/>nginx-unprivileged"]
        UI["Next.js Standalone (:3000)"]
        API["FastAPI + LangGraph (:8000)<br/>+ Embedded ChromaDB (/tmp)"]
        Nginx -->|"/*"| UI
        Nginx -->|"/api/* (REST + WS)"| API
    end
    IAP --> Nginx
    User -->|"V4 Signed PUT / Resumable Upload"| GCS[("Regional Cloud Storage<br/>datasets/ | output/ | rag/")]
    API -->|"Unix Socket Auth Proxy"| SQL[("Cloud SQL PostgreSQL 16<br/>runs_index + PostgresSaver")]
    API -->|"Read-Only GCS FUSE (preload=False)<br/>+ GCS List/Blob API"| GCS
    API -->|"Managed Cloud Run Egress"| LLM["Gemini / Vertex AI + DuckDuckGo"]
    API -->|"Direct VPC Egress (private-ranges-only)<br/>10.10.1.0/24 -> 10.10.2.0/28"| VM

    subgraph VPC["Private Sandbox Subnet (10.10.2.0/28, No Public IP, No Cloud NAT)"]
        subgraph VM["Compute Engine highmem VM (On-Demand)"]
            Daemon["VM Control Daemon (:8890)<br/>/health, /stage-in, /stage-out, /lease + Watchdog"]
            Sandbox["Docker Sandbox (:8888, UID 1000)<br/>Jupyter Kernel Gateway (KG_AUTH_TOKEN)"]
            Scratch[("Block Scratch Disk (/scratch)<br/>pd-ssd / Hyperdisk Balanced")]
            Daemon --> Scratch
            Sandbox --- Scratch
        end
    end
    Daemon -->|"Private Google Access"| GCS
```

Evaluating the chosen GCP services against alternative GCP patterns confirms that **the macro-architecture is very well matched to the workload**:

| Architectural Need | Chosen GCP Pattern | Alternative Considered | Verdict on Choice |
| :--- | :--- | :--- | :--- |
| **Global Auth & Same-Origin WebSockets** | **Cloud Run Direct IAP (`--iap`)** + **3-container pod** (`nginx :8080` → `nextjs :3000` + `fastapi :8000`) | Global External HTTPS Load Balancer + Serverless NEG + IAP (~$18–$25/mo fixed) | **Excellent.** Saves ~$220–$300/yr in fixed LB fees and avoids cross-origin IAP cookie/CORS failures on WebSocket upgrades (`Next.js` standalone `rewrites()` cannot reliably proxy long-lived WS frames). |
| **Private Control-to-Sandbox Link & Egress** | **Direct VPC Egress (`private-ranges-only`)** + **Private Google Access** on `--no-address` VM | Serverless VPC Access Connector + Cloud NAT (~$45–$65/mo fixed) | **Excellent.** Modern GCP best practice: lower latency, `$0` fixed NAT/connector cost, and physically prevents untrusted sandbox code from reaching the public internet. |
| **High-RAM Stateful MNE Execution** | **Stopped Compute Engine `highmem-8` VM (64 GB)** woken via `instances.start` + lease watchdog | **Cloud Run Jobs** (max 32 GiB RAM) or **Cloud Batch** | **Right choice.** Cloud Run Jobs cap at 32 GiB and are batch-only; Cloud Batch adds 90–180s scheduling overhead per job and cannot host an interactive multi-turn WebSocket Jupyter kernel across ReAct self-correction steps. A stopped GCE VM costs `$0/hr` for vCPU/RAM when `TERMINATED`, wakes in ~35–45s, and stays warm across back-to-back lab runs. |
| **Large Dataset Browser Uploads** | **Keyless V4 Signed URLs via IAM `signBlob`** (`PUT` < 32 MB, `RESUMABLE` ≥ 32 MB, folder batches) | Proxying multipart uploads through Cloud Run | **Essential.** Cloud Run HTTP/1.1 enforces a hard 32 MB request body limit; keyless `signBlob` avoids distributing static service-account JSON keys. |
| **Zero-VM Header Peeks vs. Instant File Tree** | **Hybrid:** GCS List API for `/api/data/browse` + read-only **GCS FUSE** for `mne.io.read_raw(..., preload=False)` | Pure GCS FUSE for everything, or downloading full files to Cloud Run | **Clever split.** Avoids FUSE directory-listing lag in the UI while letting MNE perform byte-range header reads without downloading multi-GB recordings into Cloud Run's 3 GiB RAM. |

---

## 3. Deep Technical Implementation Audit: Findings & Remediation

### 3.1 Ingress, Multi-Container Cloud Run & Cloud IAP (`deploy/`, `docker/ingress/`, `src/web/auth.py`)

#### Finding 2.1 — `gcloud run services replace` Risk of Stripping `--iap` & Unverified IAP JWT Headers *(High Security Priority)*

1. **Declarative `replace` vs. Imperative `--iap` Drift (`deploy/service.yaml`, `deploy/render_and_deploy.sh:113`):**  
   In `docs/dev_infrastructure_setup.md` (Step 8.1 → Step 8.2), the service is deployed via `gcloud run services replace` (`deploy/render_and_deploy.sh:113`), and Direct IAP is enabled afterward via `gcloud beta run services update "${SERVICE_NAME}" --iap`.  
   Because `gcloud run services replace` performs a **full declarative replacement** of the Knative Service manifest, running `./deploy/render_and_deploy.sh` a second time to deploy a code update—while `deploy/service.yaml` omits the IAP annotation—risks overwriting service-level metadata annotations and silently disabling Direct IAP!
   * **Fix:** Declare `run.googleapis.com/iap-enabled: "true"` directly under `metadata.annotations` (alongside `run.googleapis.com/launch-stage: BETA` and `run.googleapis.com/ingress: all`) inside `deploy/service.yaml` so IAP protection is idempotent across every redeploy.

2. **Plaintext Header Trust Without `X-Goog-IAP-JWT-Assertion` Signature Verification (`src/web/auth.py:8–40`, `docker/ingress/nginx.conf:56–58`):**  
   `nginx.conf` forwards both `X-Goog-Authenticated-User-Email` and `X-Goog-IAP-JWT-Assertion` to FastAPI, **but `src/web/auth.py` only parses the plaintext `X-Goog-Authenticated-User-Email` string** (`accounts.google.com:user@domain`) and never cryptographically verifies `X-Goog-IAP-JWT-Assertion`!  
   Because `is_admin_authorized()` grants `DELETE /api/runs/{id}` access whenever the parsed email matches `IAP_ADMIN_EMAILS`, **any accidental IAM misconfiguration** (e.g., `allUsers` invoker during debugging, VPC-internal traffic, or accidental removal of `--iap`) allows trivial header spoofing (`curl -H "X-Goog-Authenticated-User-Email: accounts.google.com:admin@..."`).
   * **Fix:** Verify `X-Goog-IAP-JWT-Assertion` using `google.oauth2.id_token.verify_token(..., certs_url="https://www.gstatic.com/iap/verify/public_key-jwk")` against the expected Cloud Run IAP audience (`IAP_EXPECTED_AUDIENCE` env var) whenever running in cloud mode (`K_SERVICE` set), falling back to plaintext/open mode only in local unit tests.

---

### 3.2 Cloud Run Lifecycle, Scale-to-Zero & Stateful Orchestration (`deploy/service.yaml`, `src/web/server.py`)

#### Finding 2.2 — `minScale: "0"` Can Kill Disconnected Background Runs & Discards Persisted HITL Plans *(High Reliability Bug)*

* **Where it happens:** `deploy/service.yaml:12–14`, `src/web/server.py:449–456, 1196–1335`.
* **Two subtle interactions with Cloud Run Gen2 lifecycle:**
  1. **Scale-to-Zero During Long Disconnected Phase 3 Runs:**  
     `deploy/service.yaml` sets `autoscaling.knative.dev/minScale: "0"` and `run.googleapis.com/cpu-throttling: "false"`. While `cpu-throttling: "false"` keeps CPU allocated between requests *while an instance exists*, **Cloud Run still scales `minScale: 0` instances down (`SIGTERM` → `SIGKILL`) ~15 minutes after the last open HTTP request or WebSocket disconnects!**  
     If a researcher approves a 40-minute 50-subject BIDS run and closes their laptop, `stream_run` disconnects, leaving zero active requests on `:8080`. When Cloud Run scales the instance to zero:
     * The in-process `run_execution_loop` `asyncio.Task` is killed mid-run.
     * `/stage-out` never executes, so intermediate files on `/scratch/output/{run_id}` are never synced to GCS before the VM's 25-minute idle watchdog powers the VM off.
     * On the next browser visit, `lifespan()` calls `mark_interrupted_runs()` (`src/web/server.py:455`), marking the run permanently `failed (interrupted)`.
  2. **Scale-to-Zero Destroys `awaiting_hitl` Plans Even Though `PostgresSaver` Already Saved Them:**  
     If a researcher generates a plan, goes to a 30-minute meeting (closing or sleeping their laptop), and Cloud Run scales to zero, reopening the run URL triggers a cold start whose `mark_interrupted_runs()` (`src/web/db.py:831–842`) executes:
     ```sql
     UPDATE runs_index SET status = 'failed', failure_reason = COALESCE(failure_reason, 'interrupted')
     WHERE status NOT IN ('completed', 'failed')
     ```
     This **destroys runs in `status = 'awaiting_hitl'`**, even though Phase 1 had already finished cleanly, zero VM was running, and the full LangGraph checkpoint (`interrupt_before=["approval_gate"]`) is sitting safely in Cloud SQL PostgreSQL!
* **Fixes:**
  1. **Preserve `awaiting_hitl` Across Restarts:** Exclude `status = 'awaiting_hitl'` from `mark_interrupted_runs()`! In `POST /api/runs/{run_id}/hitl` (and `WS /stream`), if `run_id` is in `awaiting_hitl` in Cloud SQL but not in memory, **rehydrate the graph directly from `PostgresSaver` (`thread_id = run_id`)** and spawn Phase 3! This unlocks true `$0` scale-to-zero during human think-time.
  2. **Protect Active Phase 3 Runs:** Add a `SIGTERM` handler in `lifespan()` that gracefully flushes partial state/stage-out on shutdown, and either document `minScale: "1"` during active lab hours or keep a lightweight self-lease / Cloud Scheduler ping (or Cloud Run Worker Pool / Job handoff) while a Phase 3 run is in `executing`/`critic`.

---

### 3.3 Private Compute Engine VM, Host Bootstrap & Control Daemon (`vm_daemon/`, `src/web/vm_controller.py`)

#### Finding 2.3 — Critical Boot Failure After First VM Shutdown (`/run/eeg-sandbox/env` Lives on Volatile `tmpfs`) *(P0 Blocker for Step 7)*

* **Where it happens:** `vm_daemon/deploy/bootstrap_vm_host.sh:27–38`, `vm_daemon/deploy/eeg-sandbox-container.service:8`, `vm_daemon/deploy/eeg-sandbox-daemon.service:9`.
* **What happens:**  
  `bootstrap_vm_host.sh` fetches `KG_AUTH_TOKEN` and `SANDBOX_DAEMON_TOKEN` from Secret Manager and writes `/run/eeg-sandbox/env`. Both `eeg-sandbox-container.service` and `eeg-sandbox-daemon.service` specify `EnvironmentFile=/run/eeg-sandbox/env`.  
  **On Linux, `/run` is an ephemeral in-memory `tmpfs` cleared on every reboot / poweroff!**  
  As soon as Step 7 concludes with `gcloud compute instances stop "${VM_NAME}"` (or the idle watchdog runs `sudo systemctl poweroff`), `/run/eeg-sandbox/env` vanishes. On the very first real run when Cloud Run calls `instances.start`, **both systemd units fail immediately at boot** (`Failed to load environment files: No such file or directory`), and Cloud Run's `wait_for_daemon_healthy()` times out after 180 seconds!
* **Fix:**  
  Keep `/run/eeg-sandbox/env` in volatile RAM (good security practice—never write tokens to persistent disk!), **but generate it on every boot via a `Type=oneshot` systemd unit (`eeg-sandbox-secrets.service`)** ordered `Before=eeg-sandbox-container.service eeg-sandbox-daemon.service` and `After=network-online.target`, pulling `latest` from Secret Manager over Private Google Access. Bonus: rotating secrets in Secret Manager automatically takes effect on the next VM wake-up!

---

#### Finding 2.4 — Zero-NAT Debian 12 Provisioning Catch-22 vs. Containerized Daemon on `cos-stable` *(High DevOps Blocker for Step 7)*

* **Where it happens:** `docs/dev_infrastructure_setup.md:366–410`, `vm_daemon/deploy/eeg-sandbox-daemon.service:10`, `deploy/cloudbuild.yaml`.
* **What happens:**  
  Step 7.2 creates the VM with `--image-family=debian-12 --no-address` inside a VPC with **no Cloud NAT**. While Step 7.3 includes a warning note about external APT mirrors being unreachable, `eeg-sandbox-daemon.service` hardcodes `/opt/eeg_agent_gcp/.venv/bin/uvicorn vm_daemon.app:app`, which requires `docker.io`, `python3-venv`, and PyPI wheels (`fastapi`, `uvicorn`, `google-cloud-storage`) to be installed on an offline host—forcing manual Packer/temp-IP workarounds and creating a "snowflake VM" whenever `vm_daemon/` code changes.
* **Clean Cloud-Native Solution:**
  1. Add a lightweight `docker/Dockerfile.vm_daemon` (building `vm_daemon/` + `src/web/storage.py` + `src/web/gcs_data.py` into `${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/vm-daemon:${IMAGE_TAG}`) as a 5th parallel build target in `deploy/cloudbuild.yaml`.
  2. Provision the Sandbox VM with **Google Container-Optimized OS (`--image-family=cos-stable --image-project=cos-cloud`)** and a declarative **`--metadata-from-file=user-data=cloud-init.yaml`**.
  3. Because `cos-stable` ships with Docker, `iptables`, and Artifact Registry auth helpers pre-installed, the VM boots with **zero external internet / zero Cloud NAT / zero Packer builds**, pulls both `sandbox` and `vm-daemon` images from regional Artifact Registry over Private Google Access, and updates cleanly on reboot!

---

#### Finding 2.5 — Missing Container Cgroup `--memory` Limits & Bridge-to-Host Hardening on the VM *(High Reliability & Security)*

* **Where it happens:** `vm_daemon/deploy/eeg-sandbox-container.service:10–18` and `vm_daemon/deploy/bootstrap_vm_host.sh:19–22`.
* **Three gaps between architecture docs and systemd manifests:**
  1. **No `--memory` Limit Passed to `docker run`:**  
     `AGENTS.md` and `src/agents/critic.py` assume a container memory ceiling (`48g` on a 64 GB `highmem-8` VM, or `24g` on a 32 GB `e2-highmem-4` dev VM). However, `eeg-sandbox-container.service` runs `docker run` **without `--memory`, `--memory-swap`, `--shm-size`, or `--pids-limit`**. If LLM-generated MNE code accidentally preloads a huge array or fork-bombs, it exhausts 100% of host RAM and triggers the **host Linux kernel OOM killer**, potentially killing `vm_daemon` (`:8890`), `dockerd`, or `sshd` and wedging the VM in `RUNNING` state forever!
     * *Fix:* Pass `--memory="${SANDBOX_CONTAINER_MEMORY:-26g}" --memory-swap="${SANDBOX_CONTAINER_MEMORY:-26g}" --pids-limit=512 --shm-size=2g --cap-drop=ALL --security-opt=no-new-privileges` in `eeg-sandbox-container.service`.
  2. **Container-to-Host Daemon Reachability (`172.17.0.1:8890`) & IPv6 Metadata:**  
     `eeg-sandbox-daemon.service` binds `--host 0.0.0.0 --port 8890`, which listens on the Docker bridge gateway (`172.17.0.1:8890`) as well as the VPC NIC (`10.10.2.x:8890`). Meanwhile `DOCKER-USER` only drops IPv4 `169.254.169.254/32`.
     * *Fix:* Bind `vm_daemon` (and `-p <VM_PRIVATE_IP>:8888:8888`) strictly to the VM's primary VPC IP rather than `0.0.0.0`, add an `iptables` rule dropping `docker0` ingress to host ports (`8890`, `22`), and add an `ip6tables` `DOCKER-USER` drop rule (or `--sysctl net.ipv6.conf.all.disable_ipv6=1` on the sandbox container).
  3. **Stale `SANDBOX_VM_PRIVATE_IP` Precedence (`src/web/vm_controller.py:174`):**  
     `vm_ip = self.config.private_ip or discovered_ip` prefers the static env var over the live IP returned by Compute Engine `instances.get()`. Flip this to `discovered_ip or self.config.private_ip` (and/or reserve a static internal IP in Step 7.2) so recreating the dev VM never breaks Cloud Run connectivity.

---

### 3.4 Data Plane: GCS IAM Blast Radius, Signed URLs & GCS FUSE (`src/web/gcs_data.py`, `deploy/service.yaml`)

#### Finding 2.6 — Single-Bucket `roles/storage.objectUser` Blast Radius & Unbounded Signed-URL Upload Size *(Medium-High Security)*

1. **Over-Broad Bucket Permissions on `eeg-sandbox-vm-sa` (`docs/dev_infrastructure_setup.md:220–223`):**  
   Putting `datasets/`, `output/`, and `rag/chroma_data/` in one bucket and granting `eeg-sandbox-vm-sa` bucket-wide `roles/storage.objectUser` gives the VM identity delete/overwrite rights over raw lab datasets, all historical runs, and the RAG corpus (`rag/chroma_data/`—which Cloud Run downloads and executes/parses at startup). Moreover, Step 4 does not enable **GCS Soft Delete** or **Object Versioning**.
   * **Fix:** Enable **GCS Soft Delete (e.g., 14-day retention)** on the bucket, and either split raw `datasets/` into a separate bucket where `eeg-sandbox-vm-sa` holds read-only **`roles/storage.objectViewer`**, or attach IAM Conditions / Managed Folder policies restricting `eeg-sandbox-vm-sa` to read-only on `datasets/` and write-only on `output/`.
2. **V4 Signed URL Does Not Cryptographically Enforce `MAX_UPLOAD_FILE_BYTES` (`src/web/gcs_data.py:247–293`):**  
   `generate_upload_urls()` checks `spec.get("size_bytes") <= 10 GiB` in FastAPI request validation, **but does not sign `x-goog-content-length-range` (or `Content-Length`) into the V4 signature headers**. A client passing `size_bytes: 100` can upload an arbitrarily huge object to the returned signed URL, inflating GCS storage bills.
   * **Fix:** Include `"x-goog-content-length-range": f"0,{MAX_UPLOAD_FILE_BYTES}"` in `headers` passed to `blob.generate_signed_url(...)` and `required_headers` returned to the browser.

---

#### Finding 2.7 — GCS FUSE Missing `implicit-dirs` & `ttl-secs=0` Stat-Storms on Multi-Subject BIDS Folders *(Medium-High Performance/Correctness Bug)*

* **Where it happens:** `deploy/service.yaml:28–29`, `src/tools/bids_inspector.py:48`, `src/tools/dataset_explorer.py:115, 145`.
* **What happens:**  
  `deploy/service.yaml` configures GCS FUSE with:
  ```yaml
  mountOptions: "only-dir=datasets,metadata-cache:ttl-secs=0"
  ```
  1. **Implicit Directories:** When the browser uploads a BIDS folder (`datasets/ds004408/sub-01/eeg/sub-01_eeg.edf`) via V4 Signed URLs, **no zero-byte `dir/` placeholder objects exist in GCS**. Without explicitly passing **`implicit-dirs`** in `mountOptions`, GCS FUSE configurations that do not default to implicit directories fail to surface intermediate directories (`ds004408/`, `sub-01/`) to POSIX `os.listdir()` / `os.walk()`!
  2. **Uncached Sequential Stat Storms:** Because `/api/data/browse` *already* queries the GCS List Objects API directly (so UI uploads appear in 0 ms without touching FUSE!), setting `metadata-cache:ttl-secs=0` on the FUSE mount is unnecessarily aggressive: during Phase 0–1, `os.walk()` across a 50-subject BIDS tree followed by 50 sequential `mne.io.read_raw(..., preload=False)` calls in `dataset_explorer(action="verify_consistency")` triggers **hundreds to thousands of synchronous uncached HTTPS metadata RPCs**, turning a 2-second header check into a 30–60 second stall.
* **Fix:**  
  Change `mountOptions` in `deploy/service.yaml` to:
  ```yaml
  mountOptions: "implicit-dirs,only-dir=datasets,metadata-cache:ttl-secs=10,stat-cache-max-size-mb=32"
  ```
  and parallelize `verify_consistency` header peeks in `src/tools/dataset_explorer.py` using `ThreadPoolExecutor(max_workers=8)`.

---

### 3.5 Persistence & Vector Store: Cloud SQL & `/tmp/chroma_data` (`src/web/db.py`, `docker/entrypoint.backend.sh`)

#### Finding 2.8 — Cold-Start Latency & tmpfs RAM Pressure from Multi-File `CHROMA_GCS_URI` Sync + Duplicate File Logging *(Medium-High Efficiency)*

* **Where it happens:** `docker/entrypoint.backend.sh:20–105`, `deploy/service.yaml:120–122, 160–162`, `src/utils/logging_config.py:28–43`.
* **What happens on Cloud Run Gen2:**  
  On Cloud Run, `/tmp` and container overlay writes live in **container RAM** (counted against `backend`'s `3Gi` limit):
  1. `entrypoint.backend.sh` lists and downloads every individual file under `gs://${BUCKET_NAME}/rag/chroma_data/` (including potentially thousands of small KV files in `chroma_data/docstore/` created by `LocalFileStore`) into `/tmp/chroma_data` (~419 MB) *before* starting `uvicorn`. Thousands of small-blob HTTPS GETs add **15–45s to every cold start**, while permanently consuming ~450 MB of the 3 GiB RAM limit.
  2. Simultaneously, `src/utils/logging_config.py:28` defaults `LOG_TO_FILE=True` (not overridden in `deploy/service.yaml`), writing up to **60 MB** (`10 MB × 6` rotated files) into `/workspace/logs/eeg_agent.log` in container RAM—duplicating stdout logs already captured by Cloud Logging!
* **Fixes:**
  * **Quick Win (Zero Architecture Change):**  
    1. Set `LOG_TO_FILE=false` in `deploy/service.yaml` (saves up to 60 MB RAM immediately).  
    2. Package `chroma_data/` in GCS as a **single `.tar.zst` or `.tar` archive** (`gs://${BUCKET_NAME}/rag/chroma_data.tar.zst`) and extract it in one streaming pass in `entrypoint.backend.sh` (~1.5–2.5s cold start instead of thousands of small-file HTTP requests!).
  * **Strategic Simplification (`pgvector` on Existing Cloud SQL):**  
    Because Cloud SQL PostgreSQL 16 is **already running 24/7** in this architecture, migrating `neuroimage_methods`, `neuroimage_api`, and the parent `docstore` table into **`pgvector` on Cloud SQL** (if upgrading dev `db-f1-micro` → `db-g1-small` / `db-custom-1-3840`) eliminates `/tmp/chroma_data` completely—dropping Cloud Run backend RAM requirements from `3Gi` to `1.5Gi`, cutting cold starts to `<3s`, and allowing live RAG document ingestion without restarting containers.

---

#### Finding 2.9 — Cloud SQL Disaster Recovery & `db-f1-micro` Operational Guardrails *(Low-Medium Operational Risk)*

* **Where it happens:** `src/web/server.py:453–454`, `src/web/db.py:644–668`, `docs/dev_infrastructure_setup.md:323–328`.
* **Observations:**
  * **Cross-DB Implementation Quality:** `src/web/db.py` is very cleanly written—parameterized queries throughout, partial case-insensitive unique index on `lower(name)`, and JSONB lateral-join garbage collection of unreferenced `checkpoint_blobs` (`db.py:645–667`) preventing PostgreSQL storage bloat.
  * **Missing GCS → Cloud SQL Index Rebuild (`sync_past_runs`):** On startup (`server.py:453`), `sync_past_runs()` only runs for local disk (`if not is_gcs_output_enabled():`). If the dev Cloud SQL instance is ever recreated or reset while `gs://<bucket>/output/*/run_memory.json` objects remain intact in GCS, historical runs vanish from the UI. Adding a GCS-backed `sync_past_runs_from_artifact_store()` (triggered via admin endpoint or startup when `runs_index` is empty) makes GCS a resilient source-of-truth backup.
  * **Cloud SQL Backups:** Add `--backup-start-time=03:00` (automated daily backups) to Step 6's `gcloud sql instances create` command before storing real team research history.

---

### 3.6 DevOps, Observability & Repository Hygiene

#### Finding 2.10 — Mutable `:latest` Image Tags, Plaintext Multi-Line Logs & `.gitignore` Gap *(Low-Medium Hygiene)*

1. **`.gitignore` Missing `gcp_dev_setup_progress.txt`:**  
   `gcp_dev_setup_progress.txt` contains live project identifiers (`gen-lang-client-0463970986`, project number, and developer email) and notes `DO NOT COMMIT this file to the repository`, **yet it is not listed in `.gitignore`**. Add `gcp_dev_setup_progress.txt` to `.gitignore` immediately to prevent an accidental `git add .`.
2. **Mutable `:latest` Tags in `cloudbuild.yaml` / `render_and_deploy.sh`:**  
   Defaulting `IMAGE_TAG=latest` makes rollbacks difficult and can cause Cloud Run revision caching surprises if tags are overwritten. Default `IMAGE_TAG` in `render_and_deploy.sh` and `cloudbuild.yaml` to `$(git rev-parse --short HEAD)` (or pin `@sha256:...` digests).
3. **Structured JSON Cloud Logging:**  
   Formatting stdout logs as single-line JSON (`{"severity": ..., "message": ..., "run_id": ...}`) when `K_SERVICE` is present in `os.environ` prevents Cloud Logging from splitting Python stack traces across dozens of ungrouped log lines and allows filtering logs by `jsonPayload.run_id`.
4. **Terraform / OpenTofu Migration Path:**  
   Once Steps 4–8 are validated manually in `gen-lang-client-0463970986`, codifying the 8 `gcloud` setup steps into a compact `infra/terraform/` module will prevent IAM/CORS/firewall drift when deploying a production lab project.

---

## 4. Concrete Action Plan Before Resuming Steps 4–10 in GCP

Because your dev environment (`gen-lang-client-0463970986`) is cleanly paused at **Step 4** (`$0` active spend), here is the recommended sequence to address the critical findings before/during Steps 4–8:

| Order | Action Item | Files Affected | Why Before Live Rollout |
| :--- | :--- | :--- | :--- |
| **1** | Add `gcp_dev_setup_progress.txt` to `.gitignore`. | `.gitignore` | Prevents accidental commit of GCP project ID/email. |
| **2** | **Fix VM reboot `/run` tmpfs secret loss & containerize `vm_daemon` (or add `eeg-sandbox-secrets.service`):** Ensure secrets are fetched from Secret Manager on *every* VM boot before starting `:8888` and `:8890`, and consider `cos-stable` + `Dockerfile.vm_daemon` to avoid offline Debian APT issues. | `vm_daemon/deploy/*`, `deploy/cloudbuild.yaml`, `docs/dev_infrastructure_setup.md` | **Unblocks Step 7** (`--no-address` + zero Cloud NAT + `stop`/`start` survival). |
| **3** | **Add Docker cgroup `--memory` limit & tighten VM host bindings:** Add `--memory=24g --memory-swap=24g --pids-limit=512 --cap-drop=ALL --security-opt=no-new-privileges` to `eeg-sandbox-container.service`; bind `:8890` to VPC IP; flip `discovered_ip or self.config.private_ip`. | `vm_daemon/deploy/eeg-sandbox-container.service`, `src/web/vm_controller.py` | Prevents runaway MNE scripts from OOM-freezing the Linux VM host. |
| **4** | **Harden `deploy/service.yaml`:** Add `run.googleapis.com/iap-enabled: "true"`, `implicit-dirs` + `metadata-cache:ttl-secs=10` on GCS FUSE, and `LOG_TO_FILE=false`; verify `X-Goog-IAP-JWT-Assertion` in `src/web/auth.py`. | `deploy/service.yaml`, `src/web/auth.py` | Prevents `gcloud run services replace` from dropping `--iap`, fixes BIDS FUSE directory visibility, and blocks header spoofing. |
| **5** | **Harden GCS Bucket & Signed URLs (Step 4):** Enable Soft Delete, sign `x-goog-content-length-range` in `gcs_data.py`, and restrict `eeg-sandbox-vm-sa` to read-only on `datasets/`. | `src/web/gcs_data.py`, `docs/dev_infrastructure_setup.md` | Protects raw research datasets and caps upload sizes cryptographically. |
| **6** | **Make `awaiting_hitl` Survive Cloud Run Scale-to-Zero & Bundle ChromaDB Tarball:** Exclude `awaiting_hitl` from `mark_interrupted_runs()`, rehydrate from `PostgresSaver` on `/hitl`, and sync `chroma_data.tar.zst` as a single archive. | `src/web/db.py`, `src/web/server.py`, `docker/entrypoint.backend.sh` | Cuts cold starts from ~30s to ~3s and prevents lost plans when researchers pause to think. |
