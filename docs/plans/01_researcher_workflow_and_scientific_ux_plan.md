# Area 1 Implementation Plan: Researcher Workflow, UX & Scientific Rigor

**Source Review:** [01_purpose_researcher_fit_and_design_review.md](../reviews/01_purpose_researcher_fit_and_design_review.md)  
**Companion Cloud Plan:** [02_gcp_architecture_hardening_and_rollout_plan.md](02_gcp_architecture_hardening_and_rollout_plan.md)  
**Goal:** Close the gap between an automated MNE-Python demo and a daily-driver neuroimaging lab studio that domain experimenters, computational postdocs, and PIs trust for exploratory analysis, multi-cohort SOP replication, and publication-ready outputs.

---

## 1. Execution Roadmap & Dependency Architecture

All changes preserve the mandatory guardrails in [AGENTS.md](../../AGENTS.md): **zero-VM Phase 0–2 planning** (`SANDBOX_PROBE_ON_PLAN=false`, `raw.close()` in `finally:`), **`os.path.realpath` + `os.path.commonpath` path confinement**, **no Base64 plot bloat in Postgres checkpoints**, and **100% offline-runnable `pytest` verification**.

```mermaid
flowchart TD
    subgraph P1["Phase 1 (P0 — Immediate Unblockers, ~3–4 Days)"]
        W11["WS 1.1: Separate Planner Clarification Q&A<br/>from HITL Plan Approval Gate"]
        W12["WS 1.2: Run Artifacts API, V4 Signed Downloads<br/>(.csv, .fif, .py) & .ipynb Export"]
    end

    subgraph P2["Phase 2 (P1 — Lab Collaboration & Headless EEG Stack, ~5–7 Days)"]
        W21["WS 2.1: Concurrent Zero-VM Planning +<br/>FIFO Phase 3 VM Queue & Ownership Auth"]
        W22["WS 2.2: Zero-VM Archive Peek (.zip/.tar.gz),<br/>BIDS TSV Sidecars & Expanded EEG Formats"]
        W23["WS 2.3: Pinned Headless EEG Stack (icalabel,<br/>autoreject, pyprep, specparam) & qc_summary.csv"]
        W24["WS 2.4: Critic Stage-Stratified Plot Sampling<br/>& Deterministic EEG Domain Linter"]
    end

    subgraph P3["Phase 3 (P2 — Iterative Science & IRB/GDPR Governance, ~4–6 Days)"]
        W31["WS 3.1: Canonical Single-Pipeline Synthesis<br/>for analysis_pipeline.py"]
        W32["WS 3.2: Derivative-Based Follow-Up Runs<br/>(/mnt/derivatives/{parent_id})"]
        W33["WS 3.3: IRB/GDPR PHI Header Scrubber,<br/>Vertex AI Default & Study Tags"]
    end

    W11 --> W21
    W12 --> W23
    W12 --> W31
    W21 --> W32
    W23 --> W24
    W22 --> W33
```

| Workstream | Reviews Addressed | Key User Outcome | Est. Effort |
| :--- | :--- | :--- | :--- |
| **WS 1.1** | Finding 1.1 | Clarifying questions render an answer form instead of an `✅ Approve` button that accidentally wakes the 64 GB VM. | 1–1.5 days |
| **WS 1.2** | Finding 1.3 | One-click browser download & preview of `.csv`/`.tsv` tables, `analysis_pipeline.py`, `analysis_notebook.ipynb`, and `.fif`/`.npz` derivatives. | 2 days |
| **WS 2.1** | Finding 1.2 & 1.10 | Multiple colleagues plan & hold HITL reviews simultaneously; Phase 3 VM jobs queue FIFO; only creator/admin can cancel or edit metadata. | 2 days |
| **WS 2.2** | Finding 1.6 | `.zip`/`.tar.gz` archives are inspectable in Phase 0; `participants.tsv` & `events.tsv` auto-summarized; `.cnt`, `.mff`, `.cdt`, `.xdf` supported. | 2 days |
| **WS 2.3** | Finding 1.5 & 1.7 | Headless automated ICA/bad-channel tools (`mne-icalabel`, `autoreject`, `pyprep`, `specparam`), pinned lockfile, version manifest, and `qc_summary.csv`. | 1.5 days |
| **WS 2.4** | Finding 1.8 | Critic sees early QC plots + late summary plots and checks AST/logs for filter-order, ICA-rank, and CV-leakage bugs. | 1 day |
| **WS 3.1** | Finding 1.7 | `analysis_pipeline.py` contains a clean canonical script without superseded Critic-rejected iterations concatenated ahead of it. | 1.5 days |
| **WS 3.2** | Finding 1.4 | Follow-up runs (*"re-plot Pz / export peak latencies"*) mount parent `/output/{ref_id}/` derivatives read-only and finish in seconds. | 1.5–2 days |
| **WS 3.3** | Finding 1.9 & 1.10 | EDF/BIDS `subject_info` PHI redacted before LLM prompts; study/project tags & raw-dataset overwrite guards protect shared lab buckets. | 1.5–2 days |

---

## 2. Phase 1 (P0): Immediate Researcher UX & Output Unblockers

### Workstream 1.1 — Separate Planner Clarifying Questions from Executable Plan Approval

#### Problem Recap
When a user directive is underspecified, `get_planner_agent()` outputs numbered clarifying questions, which `planner_node()` stores in `analysis_plan` and `server.py` broadcasts as `hitl_required`. `PlanReviewCard` shows **`✅ Approve`**, allowing researchers to accidentally wake the Compute Engine VM and send unanswered questions to the Executor.

#### Concrete Implementation Steps

1. **Prompt Sentinel & Deterministic Classifier (`src/agents/planner.py`, `src/utils/llm_output.py`):**
   * Update `get_planner_agent()` system prompt (`src/agents/planner.py:31–36, 68–69`) to require a machine-parseable first line on every Planner response:
     * `[PLAN_STATUS: NEEDS_CLARIFICATION]` when asking clarifying questions (or disambiguating multiple `search_past_runs` matches), or
     * `[PLAN_STATUS: READY]` when outputting an executable Analysis Plan.
   * Add `classify_planner_output(raw_text: str) -> tuple[Literal["needs_clarification", "plan_ready"], str]` in `src/utils/llm_output.py`:
     * Strips reasoning blocks via `normalize_llm_text()`, parses and strips `[PLAN_STATUS: ...]` if present.
     * Fallback heuristic when the LLM omits the tag: classify as `"needs_clarification"` if the text lacks execution blueprint markers (e.g., no `## ` step headings / MNE step structure) and ends with or consists predominantly of numbered `?` lines.
   * Relax `planner_node()` minimum-length check (`src/graph/workflow.py:338`): keep `last_plan_len < 60` (down from `100`) when `plan_kind == "needs_clarification"` so concise 2-question clarifications are not rejected as malformed.

2. **Graph State & Server Gate Enforcement (`src/graph/state.py`, `src/graph/workflow.py`, `src/web/server.py`):**
   * Add `plan_kind: str` (`"plan_ready"` default vs `"needs_clarification"`) to `AgentState` (`src/graph/state.py`).
   * Return `"plan_kind": plan_kind` and stripped `"analysis_plan": clean_plan_md` from `planner_node()`.
   * Include `"plan_kind": plan_kind` in `plan_ready` and `hitl_required` WebSocket payloads (`src/web/server.py:1318, 1326`) and in `GET /api/runs/{run_id}/state` (`state_values["plan_kind"]`).
   * **Hard Backend Guard in `_accept_hitl_decision()` (`src/web/server.py:2571–2600`):**
     ```python
     if decision == "approve" and not clean_feedback and run.get("plan_kind") == "needs_clarification":
         return (
             False,
             409,
             "Planner requested clarification before creating a plan. Please provide answers in feedback (or specify 'use standard defaults').",
         )
     ```
     This guarantees the Compute Engine VM **can never be woken** on a clarification turn, even via direct REST API calls.

3. **Frontend Clarification UI (`ui/src/lib/types.ts`, `ui/src/lib/convert-message.ts`, `ui/src/components/plan-review-card.tsx`, `ui/src/providers/eeg-runtime.tsx`):**
   * Add optional `plan_kind?: "plan_ready" | "needs_clarification"` to `plan_ready` and `hitl_required` in `ServerEvent` (`ui/src/lib/types.ts`), pass `planKind` through `convertMessage` (`ui/src/lib/convert-message.ts:38–42`) and `buildHydratedMessages` (`ui/src/providers/eeg-runtime.tsx:140–151`).
   * Update `PlanReviewCard` (`ui/src/components/plan-review-card.tsx`):
     * When `planKind === "needs_clarification"`:
       * Header title: **`💬 Clarification Needed`** (badge: `Awaiting Answers`).
       * Open the answer `<textarea>` immediately (`placeholder="Answer the Planner's questions above (or click 'Use Recommended Literature Defaults')..."`).
       * Primary button: **`📨 Send Answers & Generate Plan`** (disabled until `trimmedFeedback.length > 0`, calls `approve(trimmedFeedback)`).
       * Secondary convenience button: **`✨ Use Standard Literature Defaults`** (calls `approve("Please proceed using standard RAG-supported literature defaults for any unspecified parameters and present the full Analysis Plan for my review.")`—which loops back through the Planner at `$0` VM cost to produce an actual reviewable plan!).
       * Hide **`✅ Approve`**.

#### Verification
* **Unit tests (`tests/test_llm_output.py`, `tests/test_graph/test_workflow.py`, `tests/test_web/test_server.py`):**
  * Verify `classify_planner_output` with sentinel tags and untagged question lists.
  * Verify `POST /api/runs/{id}/hitl` with `{"decision": "approve"}` (empty feedback) returns `HTTP 409` when `plan_kind == "needs_clarification"`, and succeeds (`200`, routing back to `planner`, VM untouched) when `feedback` is provided.
* **UI verification:** `cd ui && npm run lint && npx tsc --noEmit && npm run build`.

---

### Workstream 1.2 — Downloadable Run Artifacts (`.csv`, `.tsv`, `.fif`, `.npz`, `.py`), Table Previews & `.ipynb` Notebook Export

#### Problem Recap
`/stage-out` syncs all files written to `/output/{run_id}/` into `gs://<bucket>/output/{run_id}/`, and `finalize_run()` writes `analysis_pipeline.py`, yet FastAPI only exposes `final_report.md` and image plots. Researchers cannot download statistical CSV tables, scripts, notebooks, or cleaned MNE `.fif` derivatives.

#### Concrete Implementation Steps

1. **Extend `RunArtifactStore` Metadata & Signed Download URLs (`src/web/storage.py`):**
   * Add a helper `classify_artifact_category(filename: str) -> str`:
     * `.csv`, `.tsv`, `.xlsx`, `.parquet` → `"table"`
     * `.py`, `.ipynb` → `"code"`
     * `.fif`, `.fif.gz`, `.set`, `.fdt`, `.edf`, `.bdf`, `.npz`, `.npy`, `.h5`, `.hdf5`, `.stc` → `"derivative"`
     * `.png`, `.jpg`, `.jpeg`, `.webp`, `.svg`, `.pdf` → `"plot"`
     * `.md`, `.txt`, `.log` → `"report"`
     * else → `"other"`
   * Add two methods to `RunArtifactStore` (`LocalArtifactStore` & `GcsArtifactStore`):
     * `list_artifacts(self, run_id: str) -> list[dict[str, Any]]`: returns `[{ "filename": rel, "size_bytes": size, "content_type": ct, "category": cat }]` (single `list_blobs` call on GCS reading `blob.size` and `blob.content_type`—zero extra per-file RPCs!).
     * `generate_download_url(self, run_id: str, filename: str, expiration_seconds: int = 300) -> Optional[str]`:
       * `LocalArtifactStore`: returns `None` (FastAPI serves via `FileResponse`).
       * `GcsArtifactStore`: validates `_blob_name(run_id, filename)`, reuses `_resolve_signing_kwargs()` (`src/web/gcs_data.py`), and calls:
         ```python
         blob.generate_signed_url(
             version="v4",
             expiration=timedelta(seconds=expiration_seconds),
             method="GET",
             response_disposition=f'attachment; filename="{posixpath.basename(clean_rel)}"',
             **signing_kwargs,
         )
         ```
         This streams 500 MB `.fif` derivatives straight from GCS to the researcher's browser with **zero Cloud Run RAM buffering and bypassing any response-size ceiling**.

2. **Generate `analysis_notebook.ipynb` Automatically at Finalization (`src/web/finalize.py`):**
   * Add `build_analysis_notebook_json(thread_id: str, directive: str, analysis_plan: str, successful_blocks: list[dict], summary: str) -> str` in `src/web/finalize.py`:
     * Emits a valid **nbformat v4.5 JSON** document (`"nbformat": 4, "nbformat_minor": 5`, Python 3 kernelspec) containing:
       1. Markdown title cell (Run ID, Directive, Executive Summary),
       2. Markdown cell with the approved Analysis Plan,
       3. Setup code cell (`import mne; mne.set_config('MNE_MEMMAP_MIN_SIZE', '10M')`),
       4. One code cell per successful execution block (including captured `stdout` text output in cell `outputs`!).
     * Write `analysis_notebook.ipynb` via `store.write_text(thread_id, "analysis_notebook.ipynb", nb_json, content_type="application/x-ipynb+json")` inside `finalize_run()` and include `"notebook": f"output/{thread_id}/analysis_notebook.ipynb"` in `run_memory["artifacts"]`.

3. **FastAPI Artifact Listing, Preview & Download Endpoints (`src/web/server.py`):**
   * `GET /api/runs/{run_id}/artifacts`:
     * Resolves `run_id`, validates `_resolve_safe_run_dir(resolved_id)`, calls `store.list_artifacts(resolved_id)`, filters out internal `run_memory.json` by default (`include_internal: bool = False`), and returns `{"run_id": resolved_id, "artifacts": [...]}`.
   * `GET /api/runs/{run_id}/artifacts/{artifact_path:path}`:
     * Validates `artifact_path` with `_validate_rel_path(artifact_path)` (blocking `..`, leading `/`, backslashes, NUL bytes) and blocks `run_memory.json` unless `include_internal` / safe.
     * Supports optional `preview: bool = Query(False)`: for `.csv`/`.tsv`/`.py`/`.md` files, reads at most the first `65536` bytes (`64 KiB`) and returns JSON `{"filename": ..., "preview_text": ..., "truncated": size > 65536}` so the UI can render an instant tabular preview of `qc_summary.csv` or `erp_amplitudes.csv`!
     * When `preview=False` (file download):
       * On `GcsArtifactStore`: generates a 5-minute V4 `GET` Signed URL and returns `RedirectResponse(url=signed_url, status_code=307)` (falling back to direct `Response` with `Content-Disposition: attachment` if local emulator credentials lack signing support).
       * On `LocalArtifactStore`: verifies `os.path.realpath` + `os.path.commonpath` containment under `run_dir` and returns `FileResponse(..., filename=os.path.basename(filepath))`.

4. **Frontend Artifacts Panel & Quick-Download Pills (`ui/src/lib/types.ts`, `ui/src/lib/api.ts`, `ui/src/components/artifacts-panel.tsx`, `ui/src/app/run/[runId]/page.tsx`, `ui/src/components/run-summary-card.tsx`):**
   * Add `RunArtifactItem` type and `listRunArtifacts(runId)`, `getArtifactPreview(runId, filename)`, `getArtifactDownloadUrl(runId, filename)` in `ui/src/lib/api.ts`.
   * Create `ui/src/components/artifacts-panel.tsx`:
     * Groups files by category (**Statistical Tables (`.csv`/`.tsv`)**, **Reproducible Pipeline (`.py` / `.ipynb`)**, **Neuroimaging Derivatives (`.fif` / `.npz`)**, **Report & Figures**).
     * Provides an expandable inline table preview (`<table>` parsed safely from CSV/TSV preview rows) for `.csv`/`.tsv` files.
     * Adds one-click download buttons for `analysis_pipeline.py` and `analysis_notebook.ipynb` both in `ArtifactsPanel`, `CodeTrace` header, and `RunSummaryCard`.
   * Add a **`Files (N)`** tab in `ui/src/app/run/[runId]/page.tsx` alongside `Summary`, `Chat`, `Code`, `Plots`, and `Report`.

#### Verification
* **Unit tests (`tests/test_web/test_finalize.py`, `tests/test_web/test_storage.py`, `tests/test_web/test_server.py`):**
  * Validate `analysis_notebook.ipynb` JSON schema (`nbformat == 4`, cells count, valid docstrings/outputs).
  * Test traversal attempts (`/api/runs/{id}/artifacts/../../etc/passwd`, `%2e%2e`, symlink escapes) return `400`.
  * Test `.csv` preview truncation at 64 KiB and `GcsArtifactStore` V4 `GET` Signed URL `307` redirect.

---

## 3. Phase 2 (P1): Team Collaboration, Rich Intake & Scientific EEG Stack

### Workstream 2.1 — Concurrent Zero-VM Planning, FIFO Phase 3 VM Queue & Ownership Authorization

> **Synergy Note:** Coordinate this workstream directly with **Workstream B.1** in [02_gcp_architecture_hardening_and_rollout_plan.md](02_gcp_architecture_hardening_and_rollout_plan.md) so `active_runs` registry + `PostgresSaver` HITL rehydration share one clean state machine.

#### Concrete Implementation Steps

1. **Multi-Session Phase 0–2 Registry + FIFO Phase 3 Execution Queue (`src/web/server.py`):**
   * Replace `active_run: Optional[dict] = None` with:
     * `active_runs: dict[str, dict] = {}` protected by `_active_runs_lock = asyncio.Lock()`.
     * Cap simultaneous in-memory Phase 0–1 active LLM planning tasks via `_planning_semaphore = asyncio.Semaphore(4)` and cap total open `awaiting_hitl` in-memory sessions (or evict idle `awaiting_hitl` sessions after 15 min since they rehydrate from Cloud SQL on `POST /api/runs/{id}/hitl`!).
     * Introduce `_vm_execution_queue: list[str] = []` + `_vm_execution_lock = asyncio.Lock()`:
       * Add `QUEUED = "queued"` to `RunPhase`.
       * When a researcher clicks **Approve** on `run_id`, if another run is currently in Phase 3–4 (`EXECUTING` / `REVIEWING` / `FINALIZING`), transition `run_id` to `RunPhase.QUEUED`, update `runs_index.status = 'queued'`, and broadcast `{"type": "status", "phase": "queued", "message": "Queued for Sandbox Compute VM (position #1 behind run by colleague@lab.edu)..."}` whenever queue position changes.
       * Bonus efficiency: when Run B dequeues immediately after Run A finishes `/stage-out`, the Compute Engine VM is **already `RUNNING` and warm**, skipping the 40-second VM boot wait completely!

2. **Context-Scoped Per-Run Jupyter Kernel State (`src/tools/jupyter_exec.py`):**
   * Replace module-global `kernel_id = None` (`src/tools/jupyter_exec.py:47`) with:
     * `CURRENT_RUN_ID: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("current_run_id", default=None)`
     * `_kernels_by_run: dict[str, str] = {}` (falling back to `"__default__"` key for CLI / legacy unit tests).
   * Bind `CURRENT_RUN_ID.set(run_id)` around Phase 3 execution in `server.py` so `reset_run_kernel()`, `stateful_jupyter_exec()`, `interrupt_kernel()`, and `delete_kernel()` operate strictly on that run's kernel ID.

3. **Creator-or-Admin Ownership Checks (`src/web/auth.py`, `src/web/server.py`, `ui/`):**
   * Add `is_owner_or_admin(resource_creator: Optional[str], iap_email: Optional[str], admin_key_header: Optional[str]) -> tuple[bool, str]` in `src/web/auth.py`:
     * Returns `True` when `resource_creator` is `None` (local single-user mode without IAP), when `extract_iap_user_email(iap_email) == resource_creator.lower()`, or when `is_admin_authorized(iap_email, admin_key_header)[0]` is `True`.
   * Enforce `is_owner_or_admin` on:
     * `POST /api/runs/{run_id}/cancel` (`HTTP 403` if Researcher B tries to cancel Researcher A's active/queued run),
     * `PATCH /api/runs/{run_id}` (`name` rename; restrict `is_template` pinning/unpinning to creator or admin).
   * Disable/hide `Cancel`, `Rename`, and `Pin as Template` in `ui/src/app/run/[runId]/page.tsx` and `ui/src/components/run-summary-card.tsx` when `currentUserEmail` is present and neither matches `runCreatedBy` nor `isAdmin`.

#### Verification
* **Unit tests (`tests/test_web/test_auth.py`, `tests/test_web/test_server.py`):**
  * Start Run A (reaches `awaiting_hitl`); start Run B concurrently → verify `POST /api/runs` returns `200` (not `409`!).
  * Approve Run A and Run B simultaneously → verify Run B transitions cleanly through `queued` → `executor` → `completed`.
  * Verify `userB@lab.org` receives `403` attempting to `/cancel` or rename `userA@lab.org`'s run, while `admin@lab.org` succeeds.

---

### Workstream 2.2 — Zero-VM Archive Inspection (`.zip`/`.tar.gz`), Rich BIDS TSV Sidecars & Expanded EEG Formats

#### Concrete Implementation Steps

1. **Zero-VM Archive Header Inspection (`src/utils/archive_peek.py` [new], `src/web/server.py`, `src/utils/path_resolver.py`):**
   * Create `src/utils/archive_peek.py` reusing `vm_daemon/archive_guard.py`'s member path validator (`_validate_member_rel_path`, `archive_stem`, `is_supported_archive`):
     * Inspects `.zip` (central directory via random-access `zipfile.ZipFile` over FUSE/local file—reads only KB of directory table, not the multi-GB payload!) and `.tar.gz`/`.tgz` entries:
       * Lists contained relative paths (up to 200), detects BIDS structure (`dataset_description.json`, `sub-*`), and extracts **only lightweight text descriptors (`dataset_description.json`, `README*`, `participants.tsv`, representative `*_events.tsv`, ≤ 64 KiB each) plus at most 1 representative header file** (if ≤ 256 MiB or `.vhdr`/`.set` header) into a temporary directory `/tmp/eeg_peek_<run_id>/` wiped in a `finally:` block.
     * **Crucial Path Consistency Fix:** Maps all paths in `raw_metadata` and `initial_state["data_path"]` immediately in Phase 0 to `/mnt/data/<archive_stem>` (matching `vm_daemon/staging.py:152`!), while preserving `dataset_rel_path = "<archive_file>.zip"` for `/stage-in`! That way the Planner writes `/mnt/data/my_study/sub-01/...` in Phase 1 and Phase 3 `/stage-in` extracts into `/mnt/data/my_study/sub-01/...` with zero path mismatch.

2. **Enrich `bids_inspector` with Experimental Design Sidecars (`src/tools/bids_inspector.py`):**
   * Parse top-level `participants.tsv` (and optional `participants.json` data dictionary) up to 2,000 rows using `csv.DictReader`:
     * Emit `"participants_summary": { "n_rows": ..., "columns": { col: {"type": "categorical"|"numeric", "values": top_counts_or_min_median_max} } }` (skipping free-text notes/IDs; see WS 3.3 PHI scrubber).
   * Parse representative `sub-*/.../sub-*_events.tsv`:
     * Emit `"events_tsv_summary": { "columns": [...], "trial_type_counts": {...}, "sample_rows": first_5_rows }`.
   * Parse representative `sub-*/.../sub-*_channels.tsv`:
     * Emit `"channels_tsv_summary": { "status_counts": {"good": 62, "bad": 2}, "types": {...} }`.

3. **Expand EEG Hardware Formats (`src/utils/path_resolver.py`, `src/web/server.py`, `src/web/gcs_data.py`, `vm_daemon/staging.py`, `ui/src/components/data-intake-form.tsx`):**
   * Add `.cnt` (Neuroscan / ANT Neuro), `.cdt` (Curry, plus `_SIBLING_SIDECAR_EXTENSIONS[".cdt"] = (".cdt.dpa", ".cdt.cef", ".dpa", ".cef")`), `.xdf` (LabStreamingLayer via `pyxdf` + custom MNE `RawArray` loader note in `sandbox_env.py`), and `.mff` directory bundles (detect `.mff` directories containing `info.xml` / `signal1.bin` as selectable EEG bundle nodes in `_build_file_tree` and `list_gcs_data_tree`).

#### Verification
* **Unit tests (`tests/test_tools/test_bids_inspector.py`, `tests/test_web/test_server.py`, `tests/test_archive_peek.py`):**
  * Build a synthetic BIDS `.zip` fixture with `participants.tsv`, `sub-01_events.tsv`, and a tiny `.edf`/`.fif` file; verify Phase 0 extracts full BIDS + TSV summary without a VM and sets `container_data_path == "/mnt/data/<stem>"`.

---

### Workstream 2.3 — Pinned Headless EEG Stack, Environment Provenance & Mandatory `qc_summary.csv`

#### Concrete Implementation Steps

1. **Pin & Expand Sandbox Neuroimaging Dependencies (`docker/requirements-sandbox.txt` [new], `docker/Dockerfile.sandbox`, `src/utils/sandbox_env.py`, `scripts/verify_sandbox.py`):**
   * Create version-pinned `docker/requirements-sandbox.txt` adding:
     * `mne-icalabel` + `onnxruntime` (CPU-lightweight ONNX backend for ICLabel neural network classification of ocular/muscle/cardiac/line-noise ICA components—avoids multi-GB PyTorch bloat!),
     * `autoreject` (automated sensor repair and trial-wise rejection thresholds),
     * `pyprep` (PREP pipeline RANSAC bad-channel detection prior to average referencing),
     * `specparam` (aperiodic 1/f vs. oscillatory peak parameterization),
     * `pingouin` and `statsmodels` (mixed-effects models, repeated-measures ANOVA, FDR correction, effect sizes),
     * `pyxdf` (LabStreamingLayer `.xdf` import).
   * Document each new package and its headless usage pattern in `SANDBOX_PACKAGES` (`src/utils/sandbox_env.py:13–28`) so Planner, Executor, and Critic prompts automatically stay synchronized.

2. **Record Runtime Versions & Deterministic Seeds (`src/graph/workflow.py`, `src/web/finalize.py`, `src/agents/executor.py`):**
   * In `executor_node()` (`src/graph/workflow.py:445`), persist `runtime_info` (package versions, Python version, CPU/RAM cgroup from `probe_sandbox_environment()`) into `AgentState["runtime_env"]: dict`.
   * Write `runtime_env` into `run_memory.json` and render a compact **Software & Environment Versions** table inside the `Detailed Audit & Provenance` appendix of `final_report.md`.
   * Add explicit deterministic seed rules (`RANDOM_SEED = 42` passed to `ICA(..., random_state=42)`, `AutoReject(..., random_state=42)`, `sklearn` CV splitters, and `np.random.default_rng(42)`) to `executor.py` and `critic.py`.

3. **Mandate `qc_summary.csv` & Expand `methodology` Schema v2 (`src/agents/planner.py`, `src/web/finalize.py`):**
   * Update `planner.py` Section 3 (Group / ERP / ICA Processing): mandate saving `{output_path}/qc_summary.csv` recording per-subject/recording QC metrics (`subject`, `sfreq_hz`, `n_bad_channels`, `bad_channels`, `ica_components_excluded`, `n_epochs_initial`, `n_epochs_retained`, `drop_pct`).
   * Bump `METHODOLOGY_SCHEMA_VERSION = 2` in `src/web/finalize.py` (preserving backward compatibility for `v1`), adding `"statistics"` (`test`, `contrasts`, `multiple_comparison_correction`) and `"qc_artifact_file"` detection (`qc_summary.csv` presence).

#### Verification
* Update `tests/test_sandbox_env.py`, `tests/test_deploy_packaging.py`, and `tests/test_web/test_finalize.py` to assert lockfile pinning, `SANDBOX_PACKAGES` sync, and `runtime_env` serialization.

---

### Workstream 2.4 — Epistemic Calibration of the Multimodal Critic (Stratified Plot Sampling & Domain Linter)

#### Concrete Implementation Steps

1. **Stage-Stratified Plot Selection (`src/agents/critic.py:197–205`):**
   * Replace tail-only truncation `selected_plots = selected_plots[-max_images:]` with `_select_stratified_plots(plots: list[str], max_images: int) -> tuple[list[tuple[int, str]], list[int]]`:
     * Always retains the **first 2 plots** (early raw PSD / bad-channel / ICA diagnostic plots), **evenly spaced intermediate indices**, and the **final summary plots** up to `max_images`, labeling each attached image with its chronological figure index (`Plot 1 of 14`, `Plot 14 of 14`) so the VLM understands pipeline progression.

2. **Deterministic EEG Static & Log Linter (`src/utils/eeg_linter.py` [new], `src/agents/critic.py`):**
   * Implement `lint_eeg_execution(executed_code_blocks: list[dict], execution_logs: list[str]) -> list[str]` checking AST & stdout patterns on successful blocks:
     * **Epoch-before-filter warning:** `.filter(` invoked on an `Epochs` variable without prior continuous filtering (risk of filter edge ringing on short epochs).
     * **Unseeded stochastic step:** `ICA(` or `AutoReject(` or `KFold(` / `StratifiedKFold(` called without `random_state`.
     * **ICA low-frequency drift risk:** `ICA(` fitted on raw data filtered below `1.0 Hz` (`l_freq < 1.0` without separate 1 Hz high-pass copy for ICA fitting).
     * **Potential MVPA data leakage:** `StandardScaler().fit_transform(` or `PCA().fit_transform(` called outside `sklearn.pipeline.Pipeline` when `cross_val_score` / `cross_validate` is present.
     * **Extreme epoch attrition:** log patterns indicating `> 50%` epochs dropped or `0` epochs remaining.
   * Inject any triggered lints as an `AUTOMATED STATIC DOMAIN CHECKS:` section in `invoke_critic()` (`src/agents/critic.py`) so the Critic deterministically catches non-visual methodological bugs.

3. **Calibrated UI Badge Copy (`ui/src/components/run-summary-card.tsx`, `ui/src/components/critic-verdict.tsx`):**
   * Update badge label from `"QA Approved"` to **`"Automated QA Passed"`** (with a `title` tooltip: *"Code, memory safety, static DSP checks, and visual plots passed automated review. Always inspect qc_summary.csv and figures prior to publication."*).

#### Verification
* **Unit tests (`tests/test_eeg_linter.py`, `tests/test_agents/test_agents.py`):**
  * Test each of the 5 AST/log lint detectors on positive and clean MNE code samples.
  * Test `_select_stratified_plots` on a 14-plot list with `max_images=8` (verifies indices `[0, 1, ..., 12, 13]` are retained rather than `[6..13]`).

---

## 4. Phase 3 (P2): Iterative Science, Canonical Scripts & Institutional Governance

### Workstream 3.1 — Clean Canonical `analysis_pipeline.py` Synthesis

* **Target File:** `src/web/finalize.py:900–942`.
* **Design:**
  * Group `executed_code_blocks` by `iteration` (`1..K`).
  * Implement `_select_canonical_code_blocks(executed_code_blocks: list[dict]) -> list[dict]`:
    * Walk backward from the final iteration `K`: parse each successful block's AST (`ast.parse`) to collect **assigned top-level names** vs. **loaded top-level names** (`Name` in `Load` context).
    * If Iteration `K` is self-contained (all loaded variables/imports are defined within Iteration `K`, e.g., because Iteration `K` re-imported modules and re-ran `read_raw_*` after a Critic rejection), emit **only Iteration `K`'s blocks**!
    * If Iteration `K` depends on variables computed in an earlier iteration `j < K` (stateful Jupyter continuation where Iteration `K` only re-ran the plotting cell), automatically retain the minimal upstream dependency blocks from `1..K-1` while pruning any earlier block whose defined variables are completely overwritten before use in `K`!
  * Keep the full unpruned multi-iteration log inside `final_report.md`'s `Detailed Audit & Provenance` appendix so zero audit history is lost.

---

### Workstream 3.2 — Derivative-Based Follow-Up Runs ("Re-Plot or Add Contrast in Seconds")

* **Target Files:** `vm_daemon/app.py`, `vm_daemon/staging.py`, `vm_daemon/deploy/eeg-sandbox-container.service`, `src/web/vm_controller.py`, `src/web/server.py`, `src/agents/planner.py`, `ui/src/components/run-summary-card.tsx`, `ui/src/components/data-intake-form.tsx`.
* **Design:**
  1. Add `/scratch/derivatives:/mnt/derivatives:ro` read-only volume mount to the sandbox container (`eeg-sandbox-container.service`).
  2. Extend `StageInRequest` (`vm_daemon/app.py`) and `stage_in_dataset()` (`vm_daemon/staging.py`) with `reference_derivative_run_ids: list[str] = []` (capped at 3, validated with `_validate_run_id`). When provided, `stage_in_dataset` downloads `gs://<output_bucket>/output/{ref_id}/*` (skipping `.png`/`.md`) into `/scratch/derivatives/{ref_id}/`—and adds `skip_raw_dataset: bool = False` option when only precomputed `.fif`/`.npz`/`.csv` derivatives are needed!
  3. Add `"followup_derivatives"` to `ReuseMode` (`"adapt_to_dataset" | "strict_replicate" | "followup_derivatives"`).
  4. Add a **`⚡ Follow-Up / Refine`** button on `RunSummaryCard` (`/?ref=<runId>&mode=followup_derivatives`) that pre-loads the parent run's artifact manifest (`.fif`, `.npz`, `.csv` filenames under `/mnt/derivatives/<ref_id>/`) into the Planner prompt so the Planner generates a lightweight 1-cell follow-up script loading `/mnt/derivatives/<ref_id>/...` directly instead of reprocessing raw continuous BIDS recordings.

---

### Workstream 3.3 — IRB / GDPR Enterprise Privacy Mode & Study/Project Governance

* **Target Files:** `src/utils/phi_scrubber.py` [new], `src/tools/metadata_extractor.py`, `src/tools/bids_inspector.py`, `src/web/db.py`, `src/web/gcs_data.py`, `src/web/server.py`, `deploy/service.yaml`, `ui/`.
* **Design:**
  1. **Automated Header PHI Scrubber (`src/utils/phi_scrubber.py`):**
     * Inspect `raw.info.get("subject_info")` and `raw.info.get("meas_date")` during `metadata_extractor` and `bids_inspector`:
       * Detect non-empty identifying fields (`first_name`, `middle_name`, `last_name`, `birthday`, un-anonymized `his_id` containing spaces/names, or recent clinical `meas_date` > year 1930 when BIDS date-shifting wasn't applied).
       * **Never include raw `subject_info` PII strings in `raw_metadata` JSON sent to LLMs**; instead emit `"privacy_notice": {"phi_fields_redacted": [...], "date_shifted": bool}` and render an amber **IRB / De-identification Warning Banner** in the UI when un-anonymized headers are detected.
     * In `bids_inspector` `participants.tsv` summarization (WS 2.2), automatically skip/redact columns matching PII patterns (`name`, `dob`, `birth`, `email`, `phone`, `address`, `mrn`, `date`, `notes`, `comment`).
  2. **Vertex AI Enterprise Default Option (`deploy/service.yaml`, `docs/dev_infrastructure_setup.md`):**
     * Provide a ready-to-toggle `VERTEX_AI_ENTERPRISE_MODE` template block in `deploy/service.yaml` (`LLM_PROVIDER=vertexai`, `EMBEDDING_PROVIDER=vertexai`, `VERTEX_AI_LOCATION=${REGION}`) + `scripts/ingest_rag_data.py --provider vertexai` documentation so EU/hospital labs can run 100% under their regional GCP Data Processing Addendum with **zero external AI Studio or third-party API egress**.
  3. **Study / Project Tags & Raw-Dataset Overwrite Protection (`src/web/db.py`, `src/web/gcs_data.py`, `ui/`):**
     * Add `study_tag TEXT` column via idempotent migration in `init_db()` (`src/web/db.py`), expose `?study_tag=` filtering on `GET /api/runs` and `RunHistory` sidebar pills.
     * Add `allow_overwrite: bool = False` to `UploadUrlsRequest` (`src/web/gcs_data.py` / `src/web/server.py`): before signing upload URLs, check whether target dataset prefix/blobs already exist; if so and `allow_overwrite == False`, return `HTTP 409` with conflicting paths so the UI prompts `"Dataset 'ds004408' already exists. Overwrite existing files?"` instead of silently clobbering shared lab recordings.

---

## 5. End-to-End Verification Checklist for Area 1

```bash
# 1. Run full offline Python test suite (must remain 100% offline & green)
.venv/bin/pytest -q

# 2. Run frontend linter, strict TypeScript check, and production standalone build
cd ui && npm run lint && npx tsc --noEmit && npm run build
```

**Manual Researcher Acceptance Walkthrough (Local or Cloud):**
1. Submit vague prompt *"Analyze resting data"* on a BIDS `.zip` dataset → confirm Phase 0 inspects BIDS + `participants.tsv` inside the `.zip` with VM `TERMINATED`, and Planner presents **Clarification Card** with **`✅ Approve` hidden**.
2. Click **`✨ Use Standard Literature Defaults`** (or type answers) → confirm Planner produces an executable Analysis Plan with `qc_summary.csv` and `✅ Approve` appears.
3. Start a second run in another browser tab while Tab 1 sits at `Awaiting Review` → confirm Tab 2 plans concurrently without `HTTP 409`.
4. Approve run → confirm execution produces `qc_summary.csv`, `analysis_pipeline.py`, and `analysis_notebook.ipynb`, all previewable/downloadable from the **`Files`** tab.
5. Click **`⚡ Follow-Up / Refine`** on the completed run → confirm follow-up plot/table tweak loads `/mnt/derivatives/{parent_id}/` and finishes without re-filtering raw data.
