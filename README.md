# EEG-ADK Multi-Agent System — GCP Cloud Edition (`eeg_agent_gcp`)

**`eeg_agent_gcp`** is the cloud-native Google Cloud Platform (GCP) edition of the [**EEG-ADK Multi-Agent System**](https://github.com/dharmatarha/eeg_agent), designed to give neuroimaging research teams a **worldwide-accessible, IAP-authenticated web workspace** for automated MNE-Python EEG processing—without paying 24/7 for high-memory compute.

The system splits orchestration and compute cleanly across two tiers:
* **Always-Reachable Control Plane (`Cloud Run + Direct IAP`):** Hosts the same-origin reverse proxy (`:8080`), Next.js studio (`127.0.0.1:3000`), FastAPI/LangGraph orchestrator (`127.0.0.1:8000`), embedded writable ChromaDB, Cloud SQL PostgreSQL persistence, and GCS dataset/output integration. Researchers sign in via Google Identity-Aware Proxy, upload datasets directly to Cloud Storage, browse headers, and review plans (**Phases 0–2**) with **`$0` VM spend**.
* **On-Demand Compute Sandbox (`Private Compute Engine highmem VM`):** Holds **no public IP**, **no Cloud NAT**, and **no LLM API keys**. Wakes only after Human-in-the-Loop (HITL) plan approval, stages the target dataset onto fast block scratch (`/scratch`), runs MNE-Python inside an isolated non-root Jupyter Kernel Gateway (`KG_AUTH_TOKEN`) with per-run kernels and host `iptables` metadata-server blocking, stages results back to GCS, and automatically powers down after idle lease expiration.

---

## High-Level Cloud Architecture

![GCP Cloud Architecture](docs/images/cloud_architecture_gcp.png)

### Core Platform Layers

| Layer | GCP Service | Primary Role | Availability & Billing |
| :--- | :--- | :--- | :--- |
| **Auth & Attribution** | Cloud Run Direct IAP (`--iap`) *(or HTTPS LB + IAP)* | Global researcher login, allowlist, and `X-Goog-Authenticated-User-Email` run attribution | Always on (`$0` LB cost with Direct IAP; optional LB ~$18–25/mo for custom domain/WAF) |
| **Control Plane & UI** | Cloud Run Multi-Container (`max-instances=1`, `--no-cpu-throttling`, `2 vCPU / 4 GiB`, `--timeout=3600`) | Ingress proxy (`:8080`), Next.js (`127.0.0.1:3000`, `NEXT_PUBLIC_API_URL=/`), FastAPI/LangGraph (`127.0.0.1:8000`), writable ChromaDB, GCS FUSE header peeks | Always reachable; `min-instances=0` (scale-to-zero) or `1` warm instance |
| **State & Run History** | Cloud SQL PostgreSQL (`db-f1-micro` dev / `db-custom-1-3840` prod) | `runs_index` metadata (incl. `created_by`, `reference_run_id`, `reference_run_ids`, `is_template`), pruned LangGraph checkpoints via Unix socket Auth Proxy | Small managed instance (~$8–$35/mo) |
| **Datasets & Artifacts** | Google Cloud Storage (Regional) | Direct browser V4 Signed URL uploads, GCS List browsing, `output/{run_id}/` reports, scripts, `run_memory.json` (incl. `methodology` & `reuse_mode`), & streamed `plot_*.png` | Always persisted (~$0.02/GB-month) |
| **Compute Sandbox** | Compute Engine (`n4-highmem-8` + Hyperdisk Balanced, `e2-highmem-8` + `pd-ssd`, or `e2-highmem-4` dev, Private IP) | Isolated non-root Jupyter Kernel Gateway (`KG_AUTH_TOKEN`, `:8888`) + `:8890` VM Control Daemon (`/stage-in`, `/stage-out`, `/lease`) | Wakes on demand for Phase 3; `$0` vCPU/RAM when `TERMINATED` |
| **Networking & Secrets** | Direct VPC Egress (`private-ranges-only`) + Private Google Access + Secret Manager | Private RFC1918 link (`10.10.1.0/24` → `10.10.2.0/28`), `$0` NAT access to Artifact Registry & GCS, two-tier secret isolation | No Cloud NAT required |

---

## End-to-End Request & Execution Flow

![GCP Cloud Sequence Flow](docs/images/cloud_sequence_gcp.png)

1. **Sign In & Browse (VM Off):** Researcher logs in via Direct Cloud IAP. Cloud Run serves the UI, searches `runs_index` in Cloud SQL (with `@mention` autocomplete, protocol template filters, multi-run reference selection up to 3, `reuse_mode` selection, and `GET /api/runs/{run_id}/memory` methodology previews), lists `datasets/` directly via the GCS Objects API (bypassing FUSE cache lag), and loads past reports/plots/lineage from GCS.
2. **Direct Browser-to-GCS Upload (VM Off):** Single `.fif`/`.edf`/`.bdf`/`.vhdr`/`.set` files, multi-file pairs, archives, and entire BIDS directories (`ds*/sub-*/eeg/*`) stream straight from browser to `gs://<bucket>/datasets/...` via keyless V4 Signed URLs (IAM `signBlob`), bypassing Cloud Run's 32 MB body limit.
3. **Phase 0–2 Header Peek, Planning & HITL (VM Off):** `metadata_extractor` / `bids_inspector` / `dataset_explorer` peek headers over read-only GCS FUSE (`preload=False`), while `SANDBOX_PROBE_ON_PLAN=false` keeps the Planner from contacting a sleeping VM and `search_past_runs` / `read_reference_run_file` enable free-text reference methodology discovery. Researcher approves, revises, or rejects over WebSocket or `POST /api/runs/{run_id}/hitl`.
4. **On-Demand Wake-Up & Stage-In:** Approval checks VM state (waiting out `STOPPING` if needed), starts the private sandbox VM, polls `:8890/health`, stages only the selected dataset onto `/scratch/data` (enforcing Zip-Slip/Tar-Slip & byte-cap guards), and creates an isolated per-run Jupyter kernel (`KG_AUTH_TOKEN`).
5. **Phase 3 Stateful Execution & Critic Review:** LangGraph drives `:8888` over Direct VPC Egress while refreshing `:8890/lease`, running LLM inference + `ddgs` search on Cloud Run, offloading PNG plots to GCS, and maintaining 25s WebSocket heartbeats (`?last_seq=<n>` reconnect resume).
6. **Phase 4 Stage-Out & Auto-Shutdown:** Cloud Run interrupts/deletes the run kernel, calls `/stage-out` to sync `/scratch/output/{run_id}/` to GCS and wipe scratch, writes `final_report.md` / `analysis_pipeline.py` / `run_memory.json` to GCS, prunes intermediate Cloud SQL checkpoints, and lets the VM's lease-aware watchdog `poweroff` cleanly.

---

## RAG Knowledge Base Architecture

Embedded ChromaDB (`chroma_data/`, ~419 MB) and the parent-child KV docstore run inside the Cloud Run backend container (`CHROMA_DATA_DIR=/tmp/chroma_data` or baked writable layer) using `models/gemini-embedding-001`.

![RAG Database Architecture](docs/images/rag_architecture.png)

---

## Security & Isolation Highlights

* **Zero Public IP & Zero LLM Secrets on Compute VM:** `GOOGLE_API_KEY`, alternative LLM keys, and `DATABASE_URL` stay strictly inside `eeg-control-plane-sa` on Cloud Run. The Sandbox VM (`eeg-sandbox-vm-sa`) receives only `KG_AUTH_TOKEN`, `SANDBOX_DAEMON_TOKEN`, Artifact Registry read access, and scoped GCS access.
* **Metadata Server Hardening (`169.254.169.254`):** Host `iptables` (`DOCKER-USER` chain) drops container egress to `169.254.169.254` (and `metadata.google.internal`) so untrusted LLM-generated code cannot steal the VM Service Account token. Sandbox containers never use `--network host` and run as non-root UID `1000`.
* **Per-Run Kernel & Scratch Isolation:** Dedicated Jupyter kernels per `run_id`, explicit interrupt/delete on cancel/timeout/completion, read-only `/mnt/data:ro`, Zip-Slip/Tar-Slip archive rejection, and `os.path.realpath` + `os.path.commonpath` path confinement.

---

## Documentation Index

| Document | Purpose |
| :--- | :--- |
| [**Cloud Architecture Specification**](docs/cloud_architecture_gcp.md) | Detailed GCP design, component boundaries, security controls, and upstream migration status |
| [**Development Infrastructure Setup Guide**](docs/dev_infrastructure_setup.md) | Step-by-step `gcloud` provisioning (VPC, IAM, GCS CORS, Secret Manager, Cloud SQL, hardened VM, Cloud Run multi-container YAML, Direct IAP) and 3-tier dev workflow |
| [**Agent & Engineering Guide (`AGENTS.md`)**](AGENTS.md) | Planner / Executor / Critic roles, 7 tools in GCP runtime, and strict engineering guardrails |
| [**Configuration & Secrets Reference**](docs/configuration.md) | `config.json` parameters, Gemini embedding compatibility, and Secret Manager trust-tier mapping |
| **Environment Template (`.env.example`)** | Placeholder template for local and hybrid (`cloud-sql-proxy`) development |

---

## Getting Started (Development Bootstrap)

1. **Review the Architecture & Guardrails:** Read [Cloud Architecture](docs/cloud_architecture_gcp.md) and [AGENTS.md](AGENTS.md).
2. **Provision Dev GCP Infrastructure:** Follow [Development Infrastructure Setup Guide](docs/dev_infrastructure_setup.md) in a dedicated GCP development project (using `db-f1-micro`, `e2-highmem-4` dev VM stopped when idle, and Direct IAP).
3. **Configure Local/Hybrid Environment:** Copy `.env.example` to `.env`, launch `cloud-sql-proxy`, and impersonate `eeg-control-plane-sa` via ADC to test Cloud SQL + keyless GCS V4 Signed URLs from your workstation.

---

## Implementation Status & Roadmap

Upstream [`dharmatarha/eeg_agent`](https://github.com/dharmatarha/eeg_agent) already implements `KG_AUTH_TOKEN` non-root sandboxes, per-run kernel interrupt/delete, `asyncio.Lock` active-run serialization, cooperative cancellation, `SANDBOX_PROBE_ON_PLAN`, `CHROMA_DATA_DIR`, same-origin `NEXT_PUBLIC_API_URL=/`, `?last_seq=<n>` WS resume, `POST /api/runs/{run_id}/hitl`, and `commonpath` path confinement.

Key GCP-native modules planned for implementation in this repository:
- [x] Cloud SQL PostgreSQL persistence adapter (`DATABASE_URL` + `created_by` IAP attribution + `langgraph-checkpoint-postgres`, plus `RunArtifactStore` interface in `src/web/storage.py`)
- [x] `GCS_OUTPUT_BUCKET` full finalization & streaming `plot_*.png` adapter (`src/web/finalize.py`, `src/web/server.py`, `src/graph/workflow.py`, `src/agents/critic.py`, `src/tools/reference_run_reader.py`)
- [x] Direct GCS List Objects `/api/data/browse` + `POST /api/data/upload-urls` (V4 Signed URL / Resumable / BIDS batch uploads + UI in `src/web/gcs_data.py` & `ui/`)
- [x] Compute Engine VM lifecycle orchestrator (`STOPPING` wait, `instances.start`, `:8890` health/stage-in/lease/stage-out) (`src/web/vm_controller.py`, `src/tools/jupyter_exec.py`, `src/web/server.py`)
- [x] VM Host Control Daemon (`:8890` systemd service + Zip-Slip archive guard + lease-aware `poweroff` watchdog) (`vm_daemon/`)
- [x] Multi-container Cloud Run packaging (`docker/ingress` Nginx `:8080`, `docker/entrypoint.backend.sh`, `deploy/service.yaml`, `deploy/cloudbuild.yaml`, `deploy/render_and_deploy.sh`; Terraform remains optional)
- [x] Optional Vertex AI Gemini LLM & embeddings provider (`vertexai` via ADC in `src/agents/llm_factory.py`)

---

## License

MIT License — see [LICENSE](LICENSE).
