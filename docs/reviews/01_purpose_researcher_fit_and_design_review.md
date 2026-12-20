# Part 1 Review: Project Rationale, Researcher Alignment & Critical Design Evaluation

**Project:** `eeg_agent_gcp` (EEG-ADK Multi-Agent System — GCP Cloud Edition)  
**Review Scope:** Core motivation, alignment between problem space and high-level system design, target researcher personas, and critical evaluation against real-world neuroimaging lab workflows.

---

## 1. Executive Assessment

`eeg_agent_gcp` addresses a genuine, high-friction bottleneck in academic cognitive neuroscience and clinical neurophysiology laboratories: **translating experimental EEG questions into memory-safe, reproducible MNE-Python analyses across shared multi-subject datasets without maintaining (or paying 24/7 for) dedicated high-RAM servers.**

At a conceptual level, the mapping between *why the project exists* and *how the system is structured* is remarkably thoughtful. Several design decisions show deep empathy for how empirical labs actually work rather than treating EEG analysis as generic "chat with data":
* Separating **zero-compute planning, header inspection, and literature lookup** from **on-demand high-RAM numerical execution** matches the bursty duty cycle and tight grant budgets of academic research groups.
* Requiring an explicit **Human-in-the-Loop (HITL) Analysis Plan review** before running code respects scientific "researcher degrees of freedom" (filtering, referencing, epoching, baseline choices).
* Implementing **Cross-Run Methodology Reuse, Protocol Templates, structured `methodology` extraction, and drift checking** directly mirrors laboratory Standard Operating Procedures (SOPs), where a pipeline validated on pilot subjects must be replicated faithfully across cohorts.

At the same time, a thorough inspection of the end-to-end codebase reveals **ten concrete design and workflow tensions** where the current implementation will surprise, block, or under-serve real researcher colleagues—most notably around **how clarifying questions interact with the HITL approval gate**, **team-wide lockout during plan review pauses**, **inability to download quantitative `.csv`/`.fif` tables or `analysis_pipeline.py` from the UI**, **lack of lightweight post-run follow-up turns**, **missing automated artifact-classification packages (`mne-icalabel`, `autoreject`, `pyprep`)**, and **human-subjects (IRB/GDPR) metadata governance**.

---

## 2. Why `eeg_agent_gcp` Exists: The Research Lab Problem Space

### 2.1 The Three Bottlenecks in Modern EEG Research Labs

1. **The GUI-to-Python Chasm:**  
   MNE-Python has become the *de facto* modern ecosystem for reproducible EEG/MEG analysis, BIDS integration (`mne-bids`), connectivity (`mne-connectivity`), and source estimation. Yet a large share of domain experts—experimental psychologists, cognitive neuroscientists, neurologists, trainees—were trained on MATLAB/GUI toolboxes (EEGLAB, BrainVision Analyzer, FieldTrip) or inherited brittle lab scripts. Writing memory-safe multi-subject MNE code (handling API changes like `psd_welch` → `compute_psd`, montage quirks, sidecar `.vmrk`/`.fdt` files, and Matplotlib memory leaks) consumes weeks of researcher time.

2. **Asymmetric, Bursty Compute Economics:**  
   Raw multi-subject EEG recordings (e.g., 30–80 BIDS subjects at 512–2048 Hz across 64–128 channels, time-frequency decompositions, or `ico-5` source spaces) routinely exceed the 8–16 GB RAM of researcher laptops. However:
   * Paying ~$250–$450/month for an always-on 64 GB cloud VM wastes grant funds because labs crunch data in sporadic bursts.
   * Sharing a single physical lab workstation creates SSH contention, Python environment drift, and remote-access headaches across collaborators.

3. **Undocumented Pipeline Drift ("Tribal Knowledge"):**  
   In many labs, preprocessing choices (0.1 Hz vs. 1.0 Hz high-pass, mastoid vs. average reference, epoch rejection thresholds, Welch window lengths) live in ad-hoc scripts scattered across student laptops. When a PI or collaborator asks *"Did we run the exact same alpha imaginary-coherence pipeline on Cohort B as Cohort A?"*, reconstructing provenance is painful.

### 2.2 Target Researcher Personas & Assumed Expectations

To evaluate the design fairly, we must consider three distinct colleagues who will log into `eeg_agent_gcp`:

| Persona | Profile & Coding Fluency | Primary Expectations from `eeg_agent_gcp` |
| :--- | :--- | :--- |
| **1. Domain Experimenter / Graduate Researcher** | Strong knowledge of paradigms (ERP, P300, N400, resting-state oscillations), artifacts (blinks, EMG, line noise), and hypotheses; low-to-moderate Python fluency. | Guided dialogue when prompts are underspecified; protection against silent signal-processing mistakes; clear visual QC of bad channels/epochs/ICA; downloadable **subject × condition `.csv` tables** ready for R / JASP / SPSS / Jamovi statistics; manuscript-ready Methods text. |
| **2. Computational Postdoc / Lab Methodologist** | High MNE-Python fluency; builds and validates lab pipelines; debugs edge-case datasets. | Fast exploratory prototyping on BIDS datasets; clean, standalone **`analysis_pipeline.py` (or `.ipynb`)** without dead code; exact library versions & random seeds; ability to pin a validated run as a **Protocol Template** for junior colleagues; quick iterative refinement (*"now re-plot with -200 to 0 ms baseline"*). |
| **3. Principal Investigator (PI) / External Collaborator** | Reviews study progress, validity, and cross-cohort consistency from laptop/tablet anywhere. | Zero-install browser sign-in (Google account); readable summaries, publication-quality figures, lineage badges (`Derived from: ...`), adaptation diff tables, and confidence that human-subjects data complies with IRB/GDPR rules. |

---

## 3. How the Problem Maps to the High-Level Architecture (Core Strengths)

### 3.1 Two-Tier Split: Always-On Cognitive Control Plane vs. Ephemeral Numerical Sandbox

Mapping **authentication, UI, dataset browsing, header inspection, RAG retrieval, planning, HITL review, and VLM critique** to **Cloud Run**, while isolating **MNE-Python array execution** onto an **on-demand private Compute Engine `highmem` VM**, is the single strongest architectural decision in the project:

* **Matches researcher workflow cadence:** Researchers spend far more wall-clock time uploading files, inspecting channel/trigger headers, reading plans, discussing parameters with colleagues, and reviewing past figures than running FFTs. Keeping Phases 0–2 and all historical browsing at **`$0` VM uptime** (via `SANDBOX_PROBE_ON_PLAN=false` in `src/graph/workflow.py` and `preload=False` header peeks over GCS FUSE in `src/tools/metadata_extractor.py`) makes an always-reachable lab web portal financially sustainable on an academic budget.
* **Eliminates Cloud Run's upload & RAM ceilings cleanly:** Direct browser-to-GCS V4 Signed URLs (including directory drag-and-drop for nested BIDS folders in `ui/src/components/data-intake-form.tsx` and `src/web/gcs_data.py`) sidestep Cloud Run's 32 MB HTTP request limit, while staging datasets onto block scratch (`/scratch`) on a 64 GB VM gives MNE local-disk I/O throughput during Phase 3.

### 3.2 Agent Topology Mirrors Scientific Practice (`Planner → HITL → Stateful Executor ⇄ VLM Critic`)

```mermaid
flowchart LR
    P["Lead Planner<br/>(Headers + BIDS Consistency + RAG)"] --> H{"HITL Gate<br/>(Researcher Review)"}
    H -->|"Revise"| P
    H -->|"Approve (Wakes VM)"| E["Executor<br/>(Stateful Jupyter + API RAG/Search)"]
    E --> C["Multimodal VLM Critic<br/>(Code + Logs + PNG Plots)"]
    C -->|"REJECT (up to max_retries)"| E
    C -->|"APPROVE"| F["Finalizer<br/>(Report + Pipeline + Methodology JSON)"]
```

* **Pre-Execution HITL Gate (`interrupt_before=["approval_gate"]`):** Crucial for scientific validity. Because EEG outcomes are sensitive to filter cutoffs, referencing, and epoch bounds, pausing before VM spin-up prevents both wasted cloud spend and unreviewed analytical assumptions.
* **Cross-File Consistency Checking During Planning (`dataset_explorer: verify_consistency`):** Real lab datasets are messy—Subject 07 was recorded at 1000 Hz instead of 500 Hz, or Subject 12 has 2 extra AUX channels. Giving the Planner `verify_consistency` (`src/tools/dataset_explorer.py:107–231`) *before* code generation catches the #1 cause of mid-loop BIDS crashes (`mne.grand_average` / concatenation shape mismatches).
* **Stateful Per-Run Jupyter Kernel (`stateful_jupyter_exec`):** Unlike stateless code-execution sandboxes that re-run the entire script on every error, keeping an isolated per-run IPython kernel allows the Executor to recover from a plotting or aggregation `ValueError` without re-filtering 20 subjects from scratch.
* **Dual-Collection RAG (`neuroimage_methods` + `neuroimage_api`):** Separating conceptual literature/textbook guidance from parent-child hierarchical MNE API docstrings (`src/tools/rag_search.py`) addresses both methodological justification and MNE's fast-moving function signatures.

### 3.3 Cross-Run Methodology Reuse as Digital Lab SOPs

The methodology reuse subsystem (`docs/cross_run_methodology_reuse.md`, `src/web/finalize.py`, `src/tools/reference_run_reader.py`, `ui/src/components/data-intake-form.tsx`) stands out as genuinely tailored to research teams:
* Extracting a normalized **`methodology` JSON schema** (combining AST/regex heuristics with LLM refinement in `src/web/finalize.py:447–778`) prevents bulky channel lists in `raw_metadata` from crowding out filter/epoch/spectral parameters inside prompts.
* Supporting **`@mention` autocomplete**, **Pinned Protocol Templates**, **`strict_replicate` vs. `adapt_to_dataset`**, a mandatory **`Reference Methodology Reuse & Adaptation` diff table** in the plan, and **Critic drift auditing** directly supports multi-cohort replication studies.
* Splitting `final_report.md` into a **reader-first primary report** and a collapsible **`Detailed Audit & Provenance` appendix** (`src/web/finalize.py:79–134`, `ui/src/components/report-viewer.tsx`) serves both PIs (who want the summary and plots) and methodologists (who want every RAG query and failed/retried code block).

---

## 4. Critical Design Evaluation: Gaps Against Researcher Expectations

Despite the strong foundation, examining the actual execution paths in `src/` and `ui/` exposes several places where researcher expectations and system behavior diverge sharply.

### Finding 1.1 — Planner Clarifying Questions Collide with the HITL "Approve Plan" UX *(High Severity UX Bug)*

* **Where it happens:** `src/agents/planner.py:31–36, 68–69` vs. `src/web/server.py:1310–1411` vs. `ui/src/components/plan-review-card.tsx:55–160`.
* **What happens today:**  
  The Planner system prompt explicitly instructs the LLM:
  > *"If the user's instructions lack explicit directives... DO NOT generate a plan. Instead, output a structured, numbered list of clarifying questions for the user to answer..."*
  
  However, `planner_node()` writes whatever text the Planner outputs directly into `state["analysis_plan"]`, and `server.py` immediately transitions to `awaiting_hitl`, emitting `plan_ready` and `hitl_required`. In the UI, `PlanReviewCard` renders those clarifying questions inside a card titled **"📋 Analysis Plan — Awaiting Review"** with primary buttons **`✅ Approve`**, **`✏️ Edit`**, and **`❌ Reject`**.
* **Why this fails researchers:**
  1. If a researcher submits an exploratory prompt (*"Analyze resting-state alpha on ds004408"*) and receives 4 clarifying questions inside an "Analysis Plan" card, clicking **`✅ Approve`** (intending *"yes, proceed with your suggested defaults"*) sends empty feedback, sets `plan_approved = True`, **boots the 64 GB Compute Engine VM**, and hands *a numbered list of unanswered questions* to the Executor as `"Here is the Analysis Plan to execute"`!
  2. Even if the user realizes they must click `✏️ Edit` → type answers → click `🔄 Request Plan Revision`, framing Q&A dialogue as "editing a plan" is unintuitive.
* **How to improve:**  
  Have the Planner emit structured output (or a lightweight state flag/header such as `status: "needs_clarification" | "plan_ready"`). When `status == "needs_clarification"`, render a **Clarification Reply Card** (text box + *"Send Answers"* button, with **`✅ Approve` disabled/hidden** so the VM cannot be triggered prematurely). Only display `PlanReviewCard` with `Approve` once a concrete executable plan exists.

---

### Finding 1.2 — Global Single-Run Lock (`active_run`) Causes "Lab Lockout" During HITL Pauses *(High Severity Team Friction)*

* **Where it happens:** `src/web/server.py:494–495, 1320–1330, 1852–1858, 2616–2623`.
* **What happens today:**  
  `eeg_agent_gcp` is designed as a shared lab workspace behind Cloud IAP (`--max-instances=1`). However, `active_run` is a single global mutex acquired at `POST /api/runs` (Phase 0) and held across **`await run["hitl_event"].wait()`** (Phase 2) with **no timeout**.
* **Why this fails researchers:**
  * Imagine Researcher A starts a run at 10:00 AM, receives a plan 25 seconds later, and steps into a seminar or lab meeting while leaving the browser tab at `Awaiting Review`. **Zero VM resources are running**, yet **every other researcher in the lab is blocked with `HTTP 409: A run is already active`** until Researcher A returns—or until Researcher B cancels Researcher A's session (note that `POST /api/runs/{run_id}/cancel` currently performs **no creator or admin check**, allowing any logged-in colleague to abort another colleague's active run).
* **How to improve:**
  1. **Decouple Planning Concurrency from VM Execution Serialization:** Phases 0–2 (`ingest`, `planner`, `awaiting_hitl`) are lightweight Cloud Run + Cloud SQL operations with `$0` VM usage. Allow multiple researchers to draft, revise, and hold plans in `awaiting_hitl` concurrently (keyed by `active_runs[run_id]` in memory + Cloud SQL status).
  2. **FIFO Execution Queue for Phase 3:** Gate only Phase 3–4 (actual Compute Engine VM usage) behind a single-VM execution semaphore/FIFO queue (showing *"Queued behind Run X by colleague@lab.edu — position #1"* in the UI), and enforce creator-or-admin authorization on `/cancel`.

---

### Finding 1.3 — Missing "Last Mile" of Scientific Output: Researchers Cannot Download `.csv` Tables, `.fif` Derivatives, or `analysis_pipeline.py` from the UI *(High Severity Research Gap)*

* **Where it happens:** `src/web/server.py:2513–2569`, `vm_daemon/staging.py:239–324`, `ui/src/app/run/[runId]/page.tsx`.
* **What happens today:**  
  During Phase 3, the Planner and Executor save quantitative outputs (subject-level ERP amplitude `.csv`s, PSD band-power tables, connectivity matrices `.npz`, intermediate evoked/epoch `.fif` files) into `/output/{run_id}/`, and `finalize_run()` writes `analysis_pipeline.py`. Phase 4 `/stage-out` faithfully uploads all of these files to `gs://<bucket>/output/{run_id}/`.  
  **However, the FastAPI server exposes only:**
  * `GET /api/runs/{run_id}/report` (`final_report.md`), and
  * `GET /api/runs/{run_id}/plots/{filename}`, which strictly rejects non-image extensions (`ALLOWED_PLOT_MEDIA_TYPES = {".png", ".jpg", ".jpeg", ".webp"}`).
* **Why this fails researchers:**  
  Neuroscientists almost never publish directly from PNG plots and an LLM prose summary alone. In 95% of studies, the researcher's immediate next step is downloading:
  1. **Tabular subject/trial metrics (`.csv`, `.tsv`, `.xlsx`)** to run linear mixed-effects models (`lme4` in R), repeated-measures ANOVAs (JASP/SPSS/Pingouin), or correlate EEG features with behavioral/clinical scores.
  2. **`analysis_pipeline.py` (and ideally an exported `.ipynb` notebook)** as a one-click file download for GitHub/OSF supplementary materials.
  3. **Cleaned derivatives (`.fif`, `.h5`, `.npz`)** without needing `gcloud storage cp` IAM permissions or CLI skills.
* **How to improve:**  
  Add an **Artifacts / Downloads drawer or tab** backed by `GET /api/runs/{run_id}/artifacts` (listing files, byte sizes, and types under `output/{run_id}/`) and `GET /api/runs/{run_id}/artifacts/{filename}` issuing short-lived **V4 `GET` Signed URLs** (`Content-Disposition: attachment`) so large `.fif`/`.csv` files download directly from GCS without buffering through Cloud Run RAM, plus a one-click **"Export as Jupyter `.ipynb`"** button alongside `analysis_pipeline.py`.

---

### Finding 1.4 — No Post-Run Conversational Follow-Up ("Tweak Plot / Run One More Contrast") Without Full Re-Execution *(Medium-High Severity Workflow Friction)*

* **Where it happens:** `src/web/server.py:1646–1666` (`_cleanup_sandbox_kernel` + `vm_controller.stage_out(..., cleanup_scratch=True)` immediately upon Critic approval).
* **What happens today:**  
  As soon as the Critic outputs `APPROVE`, the run immediately tears down the Jupyter kernel, wipes `/scratch/data` and `/scratch/output/{run_id}` on the VM, and transitions permanently to `completed`.
* **Why this fails researchers:**  
  Real data exploration is iterative *after* seeing the first valid results. When a 15-minute, 30-subject BIDS preprocessing + epoching run finishes, a researcher routinely wants quick follow-ups:
  * *"Re-plot the Grand Average ERP at Pz with y-axis inverted (negative up) and shade 300–500 ms."*
  * *"Export a CSV of mean alpha power per subject and condition."*
  * *"Exclude `sub-14` (noisy) from the grand average and re-compute."*  
  Today, clicking **Use as Reference Run** starts a brand-new run from Phase 0 that re-stages the entire raw dataset and **re-runs every subject's FIR filtering and epoching from scratch** just to adjust a figure or export a CSV.
* **How to improve:**  
  Two complementary options:
  1. **Derivative Reuse Mode:** Since `/stage-out` already uploads `/scratch/output/{run_id}/` (including saved per-subject `-ave.fif` / `-epo.fif` / `.npz` intermediates) to `gs://<bucket>/output/{ref_id}/`, allow a follow-up run to **stage-in parent derivatives from `output/{ref_id}/`** instead of re-processing raw continuous recordings.
  2. **Optional Warm Follow-Up Window:** Offer a *"Continue / Refine in Notebook (VM warm for 20 min)"* action before final scratch wipe so quick plotting/table tweaks reuse live kernel state.

---

### Finding 1.5 — EEG Signal-Processing Ecosystem Gaps in Headless Artifact Rejection & QC *(Medium-High Domain Gap)*

* **Where it happens:** `docker/Dockerfile.sandbox:15–20` and `src/utils/sandbox_env.py:13–28`.
* **What happens today:**  
  The sandbox pre-installs `mne`, `mne-bids`, `mne-connectivity`, `mne-bids-pipeline`, `nibabel`, `nilearn`, `scipy`, `scikit-learn`, `pandas`, and `matplotlib`. Notably absent are standard automated EEG artifact & spectral packages:
  * **`mne-icalabel`** (automated ICLabel neural-network classification of brain vs. eye, muscle, heart, line-noise, and channel-noise ICA components),
  * **`autoreject`** (automated cross-validated bad-sensor interpolation and trial-wise peak-to-peak rejection thresholds),
  * **`pyprep`** (PREP pipeline robust RANSAC bad-channel detection prior to average referencing),
  * **`specparam` (formerly `fooof`)** (separating periodic oscillatory peaks from 1/f aperiodic background activity—standard in modern spectral EEG studies),
  * **`statsmodels` / `pingouin`** (mixed-effects models, repeated-measures ANOVA, effect sizes, FDR/multiple-comparison tables).
* **Why this fails researchers:**  
  In a **headless, non-interactive** sandbox (`MPLBACKEND=Agg`), the Executor *cannot* rely on human visual clicking to mark bad channels (`raw.plot()`) or pick noisy ICA components (`ica.plot_components()`). Without `mne-icalabel`, `autoreject`, or `pyprep`:
  * If a recording lacks dedicated EOG/ECG channels (very common in 32/64-channel caps), `ica.find_bads_eog()` either fails or requires brittle frontal-channel heuristics, while EMG/channel-pop components go undetected.
  * Fixed peak-to-peak rejection thresholds (e.g., `reject=dict(eeg=100e-6)`) frequently drop 80–100% of trials on high-impedance subjects or 0% on heavily filtered data, without surfacing a **per-subject QC attrition table** (`n_bad_channels`, `% epochs dropped per condition`, `ICA components excluded`).
* **How to improve:**  
  Bake **pinned versions** of `mne-icalabel` (with lightweight ONNX runtime, no heavy PyTorch GPU needed), `autoreject`, `pyprep`, `specparam`, and `statsmodels`/`pingouin` into `Dockerfile.sandbox`, and require group plans in `planner.py` to always emit a **Subject-Level QC Summary Table (`qc_summary.csv`)** reporting bad channels interpolated, ICA components removed, and retained epoch counts per condition.

---

### Finding 1.6 — Data Intake Blind Spots: Archives in Phase 0, Behavioral TSV Sidecars, and Lab File Formats *(Medium Severity)*

* **Where it happens:** `src/web/server.py:901–918, 1244–1266, 1464–1486`, `vm_daemon/staging.py:131–158`, `src/tools/bids_inspector.py`.
* **Three concrete friction points uncovered in code:**
  1. **`.zip` / `.tar.gz` Archive Phase 0 Blindness:**  
     The UI explicitly lets users upload and select `.zip` / `.tar.gz` archives (`SELECTABLE_ARCHIVE_EXTENSIONS` in `data-intake-form.tsx:101`). However, archive extraction *only happens on the Compute Engine VM during Phase 3 `/stage-in`* (`vm_daemon/staging.py:132`). During Phase 0 on Cloud Run, `_extract_metadata()` passes the raw `.zip` path over GCS FUSE to `metadata_extractor` (`mne.io.read_raw("...zip")`), which returns `{"error": "Failed to extract metadata..."}` without failing the run. Consequently, **the Planner plans completely blind** (no channel names, no sampling rate, no BIDS subject count, no trigger codes), and generates a plan referencing `/mnt/data/study.zip`—even though Phase 3 `/stage-in` later rewrites `state["data_path"]` to `/mnt/data/study` *after* the plan was already written!
  2. **Under-Surfaced BIDS Behavioral & Experimental Design Sidecars (`participants.tsv`, `*_events.tsv`):**  
     Phase 0 `bids_inspector` (`src/tools/bids_inspector.py`) extracts subject/task/session lists and one representative signal header, but **does not summarize `participants.tsv` columns** (e.g., `group`, `age`, `diagnosis`, `handedness`) or **`*_events.tsv` `trial_type` counts** unless the Planner proactively calls `dataset_explorer(action='read')`. Researchers asking *"Compare P300 amplitude between patients and controls"* depend on those tabular sidecars being front-and-center during planning.
  3. **Missing Common EEG Hardware Formats:**  
     `EEG_EXTENSIONS` currently covers `.fif`, `.set`, `.edf`, `.bdf`, and `.vhdr`. Many labs record in **Neuroscan / ANT Neuro (`.cnt`)**, **EGI Geodesic (`.mff` bundle directories / `.raw`)**, **Curry (`.cdt`)**, **Nihon Kohden (`.eeg`)**, or **LabStreamingLayer (`.xdf` via `pyxdf`)**.
* **How to improve:**
  * Either inspect archive tables-of-contents / extract lightweight headers safely during upload/Phase 0, or unpack uploaded `.zip`/`.tar.gz` datasets into `gs://<bucket>/datasets/<stem>/` upon upload so Phase 0–2 zero-VM inspection works identically to folder uploads.
  * Enrich `bids_inspector` to include `participants.tsv` column schemas/value counts and representative `*_events.tsv` `trial_type` histograms automatically.
  * Expand `EEG_EXTENSIONS` + sandbox readers (`pyxdf` for LSL `.xdf`, MNE native `.cnt`/`.mff`/`.cdt`).

---

### Finding 1.7 — Scientific Reproducibility Hygiene: Unpinned Dependencies, Random Seeds, and Multi-Iteration `analysis_pipeline.py` Concatenation *(Medium Severity)*

* **Where it happens:** `docker/Dockerfile.sandbox:15–20` and `src/web/finalize.py:900–941`.
* **What happens today:**
  1. **Unpinned `pip install` in `Dockerfile.sandbox`:** Rebuilding the sandbox image 3 months apart silently upgrades `mne`, `scipy`, or `scikit-learn`, potentially altering default filter parameters or breaking stored protocol templates, and `run_memory.json` records neither package versions (`mne.__version__`) nor container image digests.
  2. **Non-deterministic ICA / Decoding without `random_state`:** Prompts do not enforce deterministic seeding (`random_state=42` in `ICA(...)`, `train_test_split`, permutation tests).
  3. **`analysis_pipeline.py` Concatenates Superseded Iterations:** `finalize_run()` (`src/web/finalize.py:905–917`) appends *every* code block across *all* iterations where `error == False`. If Iteration 1 ran without Python exceptions (`error=False`) using a 1–30 Hz filter, was **REJECTED by the Critic**, and Iteration 2 re-ran from raw data with a 0.1–30 Hz filter and was **APPROVED**, `analysis_pipeline.py` stitches Iteration 1 and Iteration 2 together into one script that runs both the rejected and approved pipelines back-to-back!
* **How to improve:**
  * Pin exact versions (`requirements-sandbox.lock`) and log `{python, mne, scipy, numpy, image_digest}` into `run_memory.json` and the Audit Appendix of `final_report.md`.
  * Instruct Executor/Critic to enforce explicit `random_state` seeds on stochastic steps (ICA, cross-validation, bootstrap/permutation tests).
  * In `finalize_run()`, synthesize or validate a **clean canonical `analysis_pipeline.py`** (or retain only the final self-contained iteration / collapse superseded blocks, while keeping the full chronological trace in the Audit Appendix).

---

### Finding 1.8 — Epistemic Calibration of the Multimodal VLM Critic (`QA Approved` Badge vs. Subtle Neuroimaging Pitfalls) *(Medium Severity)*

* **Where it happens:** `src/agents/critic.py:121–205`, `ui/src/components/run-summary-card.tsx:107–117`.
* **What happens today:**  
  The Critic reviews bounded code/logs plus **at most the last 8 plots** (`selected_plots[-max_images:]` in `src/agents/critic.py:198–204`), and its `APPROVE` verdict surfaces a bright green **`QA Approved`** pill in the UI.
* **Why researchers will scrutinize this:**
  1. **Recency Bias in Plot Truncation:** In a multi-step pipeline, early plots are usually **diagnostic QC plots** (raw PSD showing 50 Hz line noise, bad-channel variance, ICA component topomaps), while final plots are **summary Grand Averages**. Taking `selected_plots[-8:]` drops the diagnostic QC plots right when a script produces >8 figures!
  2. **Silent Methodological Bugs Invisible in Static PNGs:** A VLM looking at a clean-looking smooth ERP curve cannot reliably verify that:
     * filtering was performed on continuous data *before* epoching (rather than creating edge artifacts on short epochs),
     * data rank was properly handled (`rank='info'` or `n_components`) before ICA after bad-channel interpolation and average referencing,
     * MVPA feature scaling/PCA occurred *inside* `sklearn.pipeline.Pipeline` cross-validation folds (preventing train/test leakage), or
     * condition trigger codes weren't swapped relative to `events.tsv`.
* **How to improve:**
  * Sample plots across stages (or encourage multi-panel diagnostic figures) rather than purely tail-slicing `[-8:]`.
  * Pair the VLM Critic with **deterministic domain lint/assertion checks** in the Critic prompt or post-exec hook (e.g., checking continuous-before-epoch filtering, `random_state` presence, trial count parity/attrition reporting, `Pipeline` usage in `sklearn`), and label the UI badge **"Automated QA Passed"** with a structured checklist rather than an unqualified scientific endorsement.

---

### Finding 1.9 — Human-Subjects Privacy & Institutional Ethics Compliance (IRB / GDPR / HIPAA) *(Medium-High Institutional Barrier)*

* **Where it happens:** `config.json`, `docs/configuration.md`, `src/tools/metadata_extractor.py`, `src/tools/dataset_explorer.py`.
* **What happens today:**  
  While raw waveform arrays stay inside GCP (`GCS` + private `Compute Engine` VM with zero outbound internet), **file headers (`raw_metadata`), sidecar text files (`participants.tsv`, clinical notes read via `dataset_explorer`), stdout logs, and plots are transmitted from Cloud Run to the configured LLM API**. By default (`config.json`), `llm_provider` is `"gemini"` via Google AI Studio (`GOOGLE_API_KEY`), with optional OpenRouter, DashScope, and MiniMax integrations.
* **Why this matters to researchers:**  
  Raw clinical and academic `.edf`/`.bdf` headers routinely contain unredacted `PatientID` / `RecordingID` fields and exact recording timestamps; `participants.tsv` may contain rare diagnoses or exact ages. Most European university Data Protection Officers (GDPR) and US hospital/university IRBs **prohibit sending human-subjects metadata to consumer/studio endpoints or non-DPA third-party model routers**, whereas **regional GCP Vertex AI (`europe-west4` / `us-central1`) covered under the institution's Google Cloud Data Processing Addendum with zero data retention** *is* approvable.
* **How to improve:**
  * Make **regional `vertexai` (via Cloud Run ADC, zero API keys)** the recommended first-class production default in GCP deployments (including supporting Vertex AI embeddings for RAG ingestion so `GOOGLE_API_KEY` is completely optional).
  * Add an **automated PHI / De-Identification Header Check** during upload or Phase 0 (`mne.io` `subject_info`, `meas_date`, EDF `patient` fields) that warns researchers—or redacts `subject_info` fields before LLM prompt injection—if non-anonymized participant identifiers are detected.

---

### Finding 1.10 — Shared Lab Governance: Flat Namespace & Lack of Study/Project Organization *(Low-Medium Team Scalability Gap)*

* **Where it happens:** `src/web/server.py`, `src/web/db.py`, `ui/src/components/run-history.tsx`, `ui/src/components/data-intake-form.tsx`.
* **What happens today:**  
  All IAP-authenticated lab members share a single flat `/mnt/data` tree and a single flat Run History list. Any colleague can overwrite files under `datasets/` via signed upload URLs, rename any run, unpin a lab Protocol Template, or cancel the active run; only `DELETE /api/runs/{id}` checks admin privileges.
* **How to improve:**
  * Add lightweight **`project` / `study` tags** (e.g., `Study: N400-Aging`, `Study: Resting-Alpha-Pilot`) filterable in the sidebar and dataset browser.
  * Prevent accidental overwrites of existing raw datasets in GCS during browser upload (prompt or require explicit overwrite flag).
  * Restrict `Cancel`, `Rename`, and `Pin as Protocol Template` to the run's `created_by` user or `IAP_ADMIN_EMAILS`.

---

## 5. Prioritized Recommendations for Maximizing Researcher Value

| Priority | Recommendation | Target Personas Helped | Effort |
| :--- | :--- | :--- | :--- |
| **P0 (Immediate)** | **Separate Planner Clarification Q&A from Plan Approval:** Detect clarification-only planner outputs so `PlanReviewCard` requires answers instead of offering `✅ Approve` (preventing accidental VM wake-up on unanswered questions). | Experimenter, Trainee | Small |
| **P0 (Immediate)** | **Add Downloadable Run Artifacts UI & Signed-URL Endpoint:** Let researchers list and download `.csv`/`.tsv` tables, `analysis_pipeline.py` (plus `.ipynb` export), and `.fif`/`.npz` derivatives directly from `gs://<bucket>/output/{run_id}/`. | All 3 Personas | Small–Med |
| **P1 (Near-Term)** | **Concurrent Zero-VM Planning + Phase 3 VM Execution Queue:** Allow multiple colleagues to plan and pause at `awaiting_hitl` simultaneously; serialize/queue only Phase 3–4 VM jobs, and add creator/admin checks on `/cancel`. | Whole Lab Team | Medium |
| **P1 (Near-Term)** | **Fix `.zip`/`.tar.gz` Phase 0 Inspection & Enrich `bids_inspector`:** Unpack or inspect archive headers at upload/Phase 0 so planning isn't blind, and auto-summarize `participants.tsv` + `*_events.tsv` trial counts. | Experimenter, Postdoc | Medium |
| **P1 (Near-Term)** | **Expand Headless EEG Stack & Mandatory QC Attrition Table:** Pin all sandbox packages (`requirements-sandbox.lock`), add `mne-icalabel`, `autoreject`, `pyprep`, `specparam`, `pingouin`/`statsmodels`, record versions/seeds in `run_memory.json`, and emit per-subject `qc_summary.csv`. | Experimenter, Postdoc, PI | Small–Med |
| **P2 (Strategic)** | **Clean Canonical `analysis_pipeline.py` & Derivative-Based Follow-Up Runs:** Avoid concatenating Critic-rejected iterations into `analysis_pipeline.py`, and allow follow-up runs to load parent `/output/{ref_id}/` derivatives for fast re-plotting/contrasts. | Postdoc, Experimenter | Medium |
| **P2 (Strategic)** | **IRB/GDPR Enterprise Mode:** Default GCP deployments to regional `vertexai` (chat + embeddings via ADC), scrub EDF/BIDS `subject_info` before LLM prompt injection, and add Study/Project grouping + raw-dataset overwrite guards. | PI, Clinical Collaborators | Medium |
