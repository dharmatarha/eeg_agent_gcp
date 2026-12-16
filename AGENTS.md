# EEG-ADK Multi-Agent System on GCP (`eeg_agent_gcp`): Agents & Engineering Guide

This document defines the multi-agent orchestration architecture for **EEG-ADK** running on **Google Cloud Platform (GCP)**, together with strict engineering guardrails for contributors and coding agents working in `eeg_agent_gcp`.

For the underlying GCP infrastructure topology and setup commands, see [Cloud Architecture on GCP](docs/cloud_architecture_gcp.md) and the [Development Infrastructure Setup Guide](docs/dev_infrastructure_setup.md).

---

## 1. Core Agents & Cloud Placement

All **LLM inference, prompt orchestration, web search, RAG retrieval, and Vision-Language QA run on the Cloud Run Control Plane** (`127.0.0.1:8000` inside the multi-container service). Only raw MNE-Python numerical execution touches the private Compute Engine Sandbox VM.

![Agent Roles and Orchestration](docs/images/agent_orchestration.png)

### Lead Planner (Strategist — Cloud Run, Zero VM Uptime)
* **Role:** Neuroinformatics & Workflow Design (`src/agents/planner.py`)
* **Cloud Runtime Behavior:** Runs entirely on Cloud Run during **Phase 0–2** while the Compute Engine sandbox VM remains powered off (`SANDBOX_PROBE_ON_PLAN=false` uses the static sandbox capabilities manifest in `src/utils/sandbox_env.py` rather than probing a sleeping VM).
* **Key Responsibilities:**
  * Reads pre-extracted `raw_metadata` (channels, triggers, sampling rates) obtained from read-only GCS FUSE header peeks (`preload=False`).
  * Queries the embedded writable ChromaDB knowledge base (`CHROMA_DATA_DIR=/tmp/chroma_data` or baked container layer) via `scientific_rag` to infer standard experimental cutoffs and epoch parameters.
  * Inspects prior `reference_run` artifacts stored in GCS (`gs://<bucket>/output/{ref_id}/`) when requested.
  * Produces a structured Analysis Plan for Human-in-the-Loop (HITL) review before any VM billing starts.

### Executor (Programmer — Cloud Run LLM ↔ Private Sandbox VM `:8888`)
* **Role:** Code Generation & Stateful Execution (`src/agents/executor.py`)
* **Cloud Runtime Behavior:** Runs LLM reasoning and `ddgs` web search on Cloud Run (using secrets held strictly by `eeg-control-plane-sa`), sending Python cells over **Direct VPC Egress (`private-ranges-only`)** to a **dedicated per-run Jupyter kernel** on `ws://<SANDBOX_VM_PRIVATE_IP>:8888` authenticated via `KG_AUTH_TOKEN`.
* **Key Responsibilities:**
  * Writes memory-safe MNE-Python code (`preload=False`, `MNE_MEMMAP_MIN_SIZE='10M'`, explicit `gc.collect()`, `plt.close('all')`) adhering to the VM memory limit (`SANDBOX_MEMORY_LIMIT`, e.g., `48g` on `highmem-8` or `24g` on `e2-highmem-4` dev) and `300s` per-cell timeout.
  * Operates on staged read-only inputs under `/mnt/data` (`/scratch/data` on the VM) and writes outputs to `/output` (`/scratch/output/{run_id}`).
  * Self-corrects runtime tracebacks via `scientific_rag` and `web_search` up to `executor.max_retries`.

### Critic (Reviewer & QA — Cloud Run VLM)
* **Role:** Multimodal Quality Assurance (`src/agents/critic.py`)
* **Cloud Runtime Behavior:** Runs on Cloud Run while Cloud Run continues refreshing the VM Control Daemon's `:8890/lease` heartbeat so the VM never auto-terminates during long VLM review turns.
* **Key Responsibilities:**
  * Reviews `user_directive`, `analysis_plan`, optional `reference_run`, `executed_code_blocks`, `execution_logs`, and generated PNG plots (downscaled if exceeding `critic.max_image_bytes` / `critic.max_image_dim`, capped at `critic.max_images`).
  * Enforces plan adherence, `SANDBOX_PACKAGES` import allowlisting, memory safety, and visual SNR/artifact checks (ocular, muscle, bad channels).
  * Returns `REJECT` with actionable feedback (looping back to Executor within `executor.max_retries`) or `APPROVE`, synthesizing a manuscript-ready Methods & Results summary.

---

## 2. Agent Tools & GCP Runtime Mapping

| Tool | Execution Location | GCP Runtime Adaptation |
| :--- | :--- | :--- |
| **`metadata_extractor`** | Cloud Run (`:8000`) | Peeks `.fif`/`.edf`/`.bdf`/`.vhdr`/`.set` headers (`preload=False`) via read-only GCS FUSE mount (`/workspace/data`, `metadata-cache:ttl-secs=0`); zero VM uptime. |
| **`bids_inspector`** | Cloud Run (`:8000`) | Scans uploaded BIDS folder hierarchies in `/workspace/data` (ignoring `derivatives`/`tmp`), captures representative headers, and maps paths to sandbox `/mnt/data/...`. |
| **`dataset_explorer`** | Cloud Run (`:8000`) | Recursively inspects BIDS and nested non-BIDS directories, reads UTF-8 sidecars/READMEs with byte limits, and checks cross-file header consistency (`os.path.realpath` + `commonpath` confined). |
| **`scientific_rag`** | Cloud Run (`:8000`) | Queries embedded writable ChromaDB (`neuroimage_methods` + `neuroimage_api` + KV parent docstore) at `CHROMA_DATA_DIR`, keeping Gemini `models/gemini-embedding-001` compatible. |
| **`stateful_jupyter_exec`** | Cloud Run → Private VM (`:8888`) | Connects via Direct VPC Egress to `ws://<SANDBOX_VM_PRIVATE_IP>:8888` using `KG_AUTH_TOKEN`, creates/reuses an isolated per-run kernel, captures text/plots, and triggers `interrupt_kernel` + `delete_kernel` on timeout/cancel/completion. |
| **`web_search`** | Cloud Run (`:8000`) | Uses `ddgs` directly over Cloud Run managed egress (requiring zero Cloud NAT and zero public internet access from the Sandbox VM). |
| **`search_past_runs`** | Cloud Run (`:8000`) | Queries Cloud SQL / SQLite `runs_index` by partial name, ID, dataset, or summary (supporting `approved_only` and `templates_only` filters) so free-text directives can discover past protocols automatically. |
| **`read_reference_run_file`** | Cloud Run (`:8000`) | Resolves referenced Run ID or Run Name in Cloud SQL `runs_index` and reads `analysis_pipeline.py`, `final_report.md`, or `run_memory.json` from `GCS_OUTPUT_BUCKET` (`output/{ref_id}/`). |

---

## 3. Orchestration, Streaming & Cloud Persistence

1. **Same-Origin Ingress & Identity:** Cloud Run exposes port `:8080` behind **Direct Cloud IAP (`--iap`)**. Nginx/Caddy forwards `/*` to Next.js (`127.0.0.1:3000`, built with `NEXT_PUBLIC_API_URL=/`) and `/api/*` (including WebSocket upgrades) to FastAPI (`127.0.0.1:8000`). FastAPI reads `X-Goog-Authenticated-User-Email` to populate `created_by` in Cloud SQL `runs_index`.
2. **Single-Tenant Coordinator:** Cloud Run runs with `--max-instances=1`, `--no-cpu-throttling`, `--timeout=3600`, `asyncio.Lock` around `active_run` creation, and Uvicorn `--ws-ping-interval=25 --ws-ping-timeout=25`.
3. **Resilient HITL & Replay:** Plans pause at `awaiting_hitl` for **Approve**, **Request Plan Revision**, or **Reject**. Clients accept either WebSocket actions or `POST /api/runs/{run_id}/hitl`, and reconnect with `?last_seq=<n>` without replaying stale frames.
4. **Cloud SQL PostgreSQL + GCS Persistence:**
   * `runs_index` (including `created_by`, `reference_run_id`, `reference_run_ids`, and `is_template` columns) and LangGraph checkpoints (`langgraph-checkpoint-postgres`) live in Cloud SQL PostgreSQL via Cloud SQL Auth Proxy (`/cloudsql/...`). Intermediate checkpoints are pruned on finalization.
   * Large Base64 `plot_*.png` payloads are streamed directly to `gs://<bucket>/output/{run_id}/` and referenced by object path/URL rather than bloated into Postgres checkpoints or backend RAM.
   * Finalized outputs (`final_report.md` with `<!-- AUDIT_APPENDIX_START -->`, `analysis_pipeline.py`, and `run_memory.json` with `reuse_mode`, `methodology`, lineage IDs, and `is_template`) are written to GCS so History, Summary, Reference Preview (`GET /api/runs/{run_id}/memory`), Template Pinning (`PATCH /api/runs/{run_id}`), Final Report, and Reference Runs work with the VM off.
5. **LLM Factory & Decoupled Embeddings:** `src/agents/llm_factory.py` supports Gemini (default), OpenRouter, DashScope, MiniMax, OpenAI-compatible/vLLM, and planned Vertex AI ADC (`vertexai`), while `get_embeddings()` stays decoupled on `models/gemini-embedding-001`.

---

## 4. Repository Engineering Guardrails (Mandatory)

All code, IaC, Dockerfiles, and agent changes added to `eeg_agent_gcp` **must** obey these rules:

1. **Strict Two-Tier Secret Isolation:** Never pass `GOOGLE_API_KEY`, alternative LLM keys, `DATABASE_URL`, or `ADMIN_API_KEY` to the Sandbox VM environment, VM metadata, or `eeg-sandbox-vm-sa`.
2. **Sandbox Network & Metadata Hardening:** Never run the sandbox container with `--network host`. Keep host `iptables` `DOCKER-USER` rules dropping `169.254.169.254/32` (and `metadata.google.internal`), run Jupyter Kernel Gateway as non-root UID `1000`, and authenticate via `KG_AUTH_TOKEN` (`--KernelGatewayApp.auth_token`), not `JUPYTER_TOKEN` alone.
3. **Never Bypass Path & Archive Guards:** Preserve `os.path.realpath` + `os.path.commonpath` containment on all `DATA_DIR`, `OUTPUT_DIR`, and GCS object key operations. Every archive extractor in `:8890/stage-in` must reject `..` traversal, absolute paths, symlinks, special device nodes, and uncompressed sizes exceeding the configured byte cap.
4. **VM Wake/Stop Race & Lease Safety:** Always check Compute Engine instance status and wait out `STOPPING` → `TERMINATED` before calling `instances.start`. Keep `/lease` heartbeats alive throughout Phase 3 (including Critic VLM turns) and Phase 4 `/stage-out`.
5. **Zero-VM Planning Invariant:** Phase 0–2 paths (`metadata_extractor`, `bids_inspector`, `dataset_explorer`, `planner_node`) must never require a running sandbox VM; keep `SANDBOX_PROBE_ON_PLAN=false` in cloud manifests and always close MNE `raw` handles in `finally:` blocks.
6. **Avoid Checkpoint & RAM Bloat:** Persist plots to `GCS_OUTPUT_BUCKET` immediately rather than storing multi-MB Base64 strings inside LangGraph PostgreSQL checkpoint blobs.
7. **Always Run Verification Locally Before Pushing:** Do not commit credentials, `.env` files, Terraform state, or service-account JSON keys. Keep pure unit tests runnable offline (`pytest`) without requiring live GCP billing.
