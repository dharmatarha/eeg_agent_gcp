# Configuration & Secret Management Guide (`eeg_agent_gcp`)

`eeg_agent_gcp` loads non-secret runtime defaults from `config.json` (or `src/config.py` defaults) and overrides environment-specific endpoints, storage buckets, GCP target identifiers, and secrets through **Environment Variables** and **Google Cloud Secret Manager**.

---

## 1. Core LLM, Agent & RAG Settings (`config.json`)

| Key | Type | Default (`config.json`) | Description |
| :--- | :--- | :--- | :--- |
| `llm_provider` | `string` | `"gemini"` | Choices: `"gemini"`, `"vertexai"` (aliases `"vertex"`, `"google_vertexai"`), `"openrouter"`, `"dashscope"` (`"qwen"`), `"minimax"`, `"openai_compatible"`, or `"vllm"`. |
| `gemini_model` | `string` | `"gemini-3.5-flash"` | Default Gemini model when `llm_provider == "gemini"`. |
| `vertexai_model` | `string` | `"gemini-2.5-flash"` | Default model when `llm_provider == "vertexai"` (overridden by `VERTEX_AI_MODEL` or `agents.<role>.model`). |
| `vertexai_location` | `string` | `"us-central1"` | Default Vertex AI region (overridden by `VERTEX_AI_LOCATION`, `GCP_REGION`, or `GOOGLE_CLOUD_LOCATION`). |
| `openrouter_model` | `string` | `"qwen/qwen4-max"` | Default OpenRouter model (`"qwen/qwen4-max"`, `"minimax/minimax-m4"`, etc.). |
| `dashscope_model` | `string` | `"qwen4-max"` | Default Alibaba Cloud DashScope model. |
| `minimax_model` | `string` | `"MiniMax-M4"` | Default MiniMax OpenAI-compatible model. |
| `embedding_provider` | `string` | `"gemini"` | Choices: `"gemini"`, `"vertexai"`, `"local"`, or `"vllm"`. Kept strictly decoupled from `llm_provider`. |
| `embedding_model` | `string` | `"models/gemini-embedding-001"` | Embedding model identifier used for ChromaDB RAG queries and ingestion. |
| `retrieval.methods_k` | `int` | `5` | Number of scientific paper chunks retrieved for the Planner. |
| `retrieval.api_k` | `int` | `3` | Number of MNE API documentation chunks retrieved for Executor debugging. |
| `planner.temperature` | `float` | `0.0` | Sampling temperature for plan proposals (`temperature=None` passes config value to `get_llm`). |
| `executor.max_retries` | `int` | `5` | Maximum retries for both runtime execution recovery (`error_count`) and Critic rejections (`retry_count`). |
| `critic.max_images` | `int` | `8` | Maximum generated PNG plots forwarded to the Critic VLM per review turn. |
| `critic.max_image_bytes` | `int` | `1500000` | Byte threshold above which oversized plots are downscaled before VLM review. |
| `critic.max_image_dim` | `int` | `1600` | Maximum pixel width/height when downscaling oversized plots. |
| `sandbox.probe_on_plan` | `bool` | `true` *(cloud: `false`)* | Whether Phase 1 probes a live Jupyter Kernel Gateway; overridden by `SANDBOX_PROBE_ON_PLAN=false` in GCP. |
| `sandbox.timeout` | `int` | `300` | Execution timeout in seconds per sandbox cell (overridden by `SANDBOX_TIMEOUT`). |
| `sandbox.memory_limit` | `string` | `"24g"` *(cloud: `"48g"`)* | Sandbox memory ceiling surfaced to agent prompts (overridden by `SANDBOX_MEMORY_LIMIT`). |
| `sandbox.backend_memory_limit` | `string` | `"8g"` *(cloud: `"2g"`)* | Backend container memory ceiling surfaced to agent prompts (overridden by `BACKEND_MEMORY_LIMIT`). |
| `agents` | `object` | `{}` | Optional per-role overrides (`planner`, `executor`, `critic`, `summarizer`) supporting `provider`, `model`, `temperature`, `omit_temperature`, `extra_body`, `api_base`, `api_key_env`. |

> **Hard Requirement — Knowledge Base Compatibility:** The pre-built vector database in `chroma_data/` (`gs://<bucket>/rag/chroma_data/`) is indexed with `embedding_provider: "gemini"` and `embedding_model: "models/gemini-embedding-001"`. Keep Gemini embeddings and `GOOGLE_API_KEY` active on the Cloud Run control plane even if another provider runs chat/planning/coding, unless you perform a full RAG re-ingestion (`python scripts/ingest_rag_data.py --force`).

> **Multimodal Critic Requirement:** The Critic agent (`src/agents/critic.py`) evaluates PNG plots via `image_url` payloads. Any configured `critic` model must support vision inputs.

---

## 2. GCP Environment Variables & Secret Trust Tiers

Cloud deployment enforces a strict **two-tier trust boundary**:
* **Control-Plane-Only (Cloud Run Service Account `eeg-control-plane-sa`):** Holds all LLM API keys, database credentials, GCS admin/signing permissions, and Cloud IAP settings.
* **Shared-with-Sandbox-VM (`eeg-sandbox-vm-sa`):** Receives **only** sandbox kernel/daemon authentication tokens and scoped GCS bucket access—**never** LLM API keys or PostgreSQL credentials.

| Variable | Trust Tier | Source in GCP | Description |
| :--- | :--- | :--- | :--- |
| `GCP_PROJECT_ID` | Control Plane | Cloud Run Env | GCP Project ID owning the VM, GCS bucket, and Cloud SQL instance. |
| `GCP_REGION` | Control Plane | Cloud Run Env | GCP region (`europe-west4`, `us-central1`, etc.)—co-locate Cloud Run, VM, Cloud SQL, and GCS in one region. |
| `GCP_ZONE` | Control Plane | Cloud Run Env | Compute Engine zone (e.g., `europe-west4-a`). |
| `SANDBOX_VM_NAME` | Control Plane | Cloud Run Env | Compute Engine sandbox instance name (e.g., `eeg-sandbox-dev`). |
| `SANDBOX_VM_ZONE` | Control Plane | Cloud Run Env | Zone hosting the sandbox VM. |
| `SANDBOX_VM_PRIVATE_IP` | Control Plane | Cloud Run Env / Discovery | Private RFC1918 IP in `eeg-sandbox-vm-subnet` (`10.10.2.0/28`). |
| `DATABASE_URL` | Control Plane Only | Secret Manager (`eeg-database-url`) | PostgreSQL connection URL (Cloud SQL Unix socket `/cloudsql/<conn>` on Cloud Run, or `127.0.0.1:5432` via `cloud-sql-proxy` locally). |
| `GCS_DATA_BUCKET` | Control Plane | Cloud Run Env | Regional GCS bucket storing `datasets/...` and mounted read-only via GCS FUSE at `/workspace/data`. |
| `GCS_OUTPUT_BUCKET` | Control Plane | Cloud Run Env | Regional GCS bucket storing `output/{run_id}/` reports, scripts, and `plot_*.png` artifacts. |
| `CHROMA_DATA_DIR` | Control Plane | Cloud Run Env | Writable directory for embedded ChromaDB (`/tmp/chroma_data` on Cloud Run, `./chroma_data` locally). |
| `SANDBOX_PROBE_ON_PLAN` | Control Plane | Cloud Run Env | Must be `false` in GCP so Phase 1 planning runs with `$0` VM uptime. |
| `GOOGLE_API_KEY` | Control Plane Only | Secret Manager (`eeg-google-api-key`) | Gemini AI Studio LLM & `models/gemini-embedding-001` API key (optional if both chat & embeddings use `vertexai` with ADC). |
| `VERTEX_AI_PROJECT` / `VERTEX_AI_LOCATION` / `VERTEX_AI_MODEL` | Control Plane | Cloud Run Env | Optional Vertex AI overrides when `llm_provider` or `embedding_provider` is `vertexai` (falls back to `GCP_PROJECT_ID` and `GCP_REGION`/`us-central1` via ADC; set `PLANNER_LLM_MODEL`/`EXECUTOR_LLM_MODEL`/`CRITIC_LLM_MODEL` if overriding `config.json`'s per-role Gemini model names). |
| `OPENROUTER_API_KEY` / `DASHSCOPE_API_KEY` / `MINIMAX_API_KEY` | Control Plane Only | Secret Manager (optional) | Optional alternative LLM provider keys. |
| `ADMIN_API_KEY` | Control Plane Only | Secret Manager (`eeg-admin-api-key`) | Optional shared secret requiring `X-Admin-Key` on destructive routes (`DELETE /api/runs/{run_id}`). |
| `IAP_ADMIN_EMAILS` | Control Plane Only | Cloud Run Env | Comma-separated allowlist of authenticated `X-Goog-Authenticated-User-Email` accounts permitted admin actions. |
| `NEXT_PUBLIC_API_URL` | Frontend Container | Build arg / Env (`"/"`) | Must be `"/"` (or `"same-origin"`) so Next.js routes REST and WS (`wss://<host>/api/...`) through the Cloud Run ingress proxy (`:8080`). |
| `CORS_ORIGINS` | Control Plane | Cloud Run Env | Allowed browser origins (mainly for local/hybrid dev on `http://localhost:3000`). |
| `KG_AUTH_TOKEN` | Shared (Control Plane + VM) | Secret Manager (`eeg-kg-auth-token`) | Bearer token for Jupyter Kernel Gateway (`--KernelGatewayApp.auth_token` on `:8888`). **Do not use `JUPYTER_TOKEN` alone.** |
| `SANDBOX_DAEMON_TOKEN` | Shared (Control Plane + VM) | Secret Manager (`eeg-sandbox-daemon-token`) | Bearer token authenticating `:8890` VM Control Daemon calls (`/health`, `/stage-in`, `/stage-out`, `/lease`). |
| `SANDBOX_IDLE_TIMEOUT_MINUTES` | Sandbox VM | VM Metadata / Daemon Env | Idle window (e.g., `25` minutes) with no busy kernel and no active `/lease` before the VM calls `poweroff`. |
| `SANDBOX_TIMEOUT` | Control Plane / Sandbox | Cloud Run & Sandbox Env | Per-cell execution timeout in seconds (default `300`). |
| `SANDBOX_MEMORY_LIMIT` | Control Plane | Cloud Run Env | Prompt memory hint for the sandbox (`"48g"` for `highmem-8`, `"24g"` for `highmem-4` dev VM). |
| `BACKEND_MEMORY_LIMIT` | Control Plane | Cloud Run Env | Backend sidecar RAM budget surfaced to prompts (`"2g"` leaving headroom inside the `3Gi` backend container for `/tmp/chroma_data`). |
