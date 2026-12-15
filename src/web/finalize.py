"""
Shared post-processing logic for completed EEG agent runs.

Extracts the finalization code from main.py into a reusable function
so both the CLI entry point and the web server can generate the same
output artifacts (final report, pipeline script, plots, run memory).
"""

import hashlib
import os
import re
import json
import logging
from datetime import datetime
from typing import Optional

from src import config as src_config
from src.utils.llm_output import normalize_llm_text
from src.web.storage import (
    GcsArtifactStore,
    LocalArtifactStore,
    RunArtifactStore,
    decode_base64_image,
    get_artifact_store,
    parse_plot_artifact_ref,
)

logger = logging.getLogger("eeg_agent.finalize")

AUDIT_APPENDIX_MARKER = "<!-- AUDIT_APPENDIX_START -->"
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
MAX_REPORT_LOG_CHARS = 20000


def _sanitize_docstring_text(text: str) -> str:
    """Escape backslashes and triple quotes so generated Python docstrings remain valid without warnings."""
    return str(text or "").replace("\\", "\\\\").replace('"""', '\\"\\"\\"')


def _format_fenced_block(content: str, lang: str = "") -> str:
    """Wrap `content` in a Markdown code fence longer than any backtick run inside `content`."""
    runs = re.findall(r"`+", content or "")
    fence_len = max([3, *(len(r) + 1 for r in runs)])
    fence = "`" * fence_len
    return f"{fence}{lang}\n{content}\n{fence}\n"


def _clean_report_logs(logs: str, max_chars: int = MAX_REPORT_LOG_CHARS) -> str:
    """Strip ANSI escape codes and bound verbose block logs written into final_report.md."""
    cleaned = _ANSI_ESCAPE_RE.sub("", logs or "").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    head_chars = max_chars // 2
    tail_chars = max(0, max_chars - head_chars)
    omitted = len(cleaned) - head_chars - tail_chars
    return (
        f"{cleaned[:head_chars]}\n"
        f"... [truncated {omitted} chars from report log] ...\n"
        f"{cleaned[-tail_chars:]}"
    )


def _clean_html_details(md: str) -> str:
    """Convert raw <details>/<summary> wrappers to clean Markdown subheadings."""
    cleaned = re.sub(
        r"<details>\s*<summary>(.*?)</summary>",
        r"#### \1",
        md,
        flags=re.DOTALL | re.IGNORECASE,
    )
    cleaned = re.sub(r"</details>", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def split_report_sections(
    report_md: str,
    summary: Optional[str] = None,
) -> tuple[str, str]:
    """
    Split a final_report.md into (primary_report, audit_details).

    Supports both the reader-first format (delimited by AUDIT_APPENDIX_MARKER or
    '## Detailed Audit & Provenance') and legacy reports where sections 1-4
    precede '## 5. Critic Feedback & Quality Assurance'.
    """
    if not report_md:
        return "", ""

    if AUDIT_APPENDIX_MARKER in report_md:
        primary, audit = report_md.split(AUDIT_APPENDIX_MARKER, 1)
        primary = re.sub(r"\n+---\s*$", "", primary.strip()).strip()
        return primary, _clean_html_details(audit)

    appendix_heading = "\n## Detailed Audit & Provenance"
    if appendix_heading in report_md:
        primary, audit_body = report_md.split(appendix_heading, 1)
        primary = re.sub(r"\n+---\s*$", "", primary.strip()).strip()
        audit = "## Detailed Audit & Provenance" + audit_body
        return primary, _clean_html_details(audit)

    legacy_critic_match = re.search(
        r"^## 5\. Critic Feedback.*$", report_md, flags=re.MULTILINE
    )
    if legacy_critic_match:
        before_critic = report_md[: legacy_critic_match.start()].strip()
        from_critic = report_md[legacy_critic_match.start() :].strip()

        title_match = re.match(r"^(# [^\n]+)\n*", before_critic)
        title_line = title_match.group(1).strip() if title_match else ""
        audit_body = (
            before_critic[title_match.end() :].strip() if title_match else before_critic
        )

        primary_parts = []
        if title_line:
            primary_parts.append(title_line)
        if summary and summary.strip():
            primary_parts.append(f"## Executive Summary\n{summary.strip()}")
        primary_parts.append(from_critic)
        primary = "\n\n".join(primary_parts).strip()

        audit = (
            f"## Detailed Audit & Provenance\n\n{_clean_html_details(audit_body)}"
            if audit_body
            else ""
        )
        return primary, audit

    return report_md.strip(), ""


def _normalize_summary_text(content) -> str:
    """Normalize LLM response content to a clean single-paragraph string."""
    return normalize_llm_text(content)


def build_fallback_summary(
    directive: str,
    data_path: str,
    is_approved: Optional[bool],
    code_count: int,
    plot_count: int,
    critic_feedback: str = "",
) -> str:
    """Build a concise deterministic summary when an LLM summary is unavailable."""
    dataset_label = os.path.basename((data_path or "").rstrip("/")) or (data_path or "unknown dataset")
    clean_directive = " ".join((directive or "").split())
    if len(clean_directive) > 160:
        clean_directive = clean_directive[:157] + "..."

    if is_approved is True:
        verdict_phrase = "approved by QA"
    elif is_approved is False:
        verdict_phrase = "not approved by QA"
    else:
        verdict_phrase = "incomplete/interrupted"

    parts = [f"Analysis on {dataset_label}"]
    if clean_directive:
        parts[0] += f" for directive: \"{clean_directive}\"."
    else:
        parts[0] += "."
    parts.append(
        f"Executed {code_count} successful code block(s) and generated {plot_count} plot(s); run status is {verdict_phrase}."
    )
    if critic_feedback and not is_approved:
        snippet = " ".join(critic_feedback.split())[:140]
        if snippet:
            parts.append(f"Latest note: {snippet}")
    return " ".join(parts)


def generate_run_summary(
    directive: str,
    data_path: str,
    analysis_plan: str,
    critic_feedback: str,
    is_approved: Optional[bool],
    code_count: int,
    plot_count: int,
    use_llm: bool = True,
) -> str:
    """Generate a short 2-4 sentence summary for a run, falling back deterministically."""
    if use_llm:
        try:
            from langchain_core.messages import HumanMessage
            from src.agents.llm_factory import get_llm

            llm = get_llm(agent_type="text", temperature=0.0, role="summarizer")
            prompt = (
                "Summarize this EEG analysis run in 2 to 4 concise, plain-text sentences "
                "(no markdown headings or bullet lists). Cover the dataset, methods/steps applied, "
                "and the key outcome or QA verdict.\n\n"
                f"Dataset: {data_path}\n"
                f"User Directive: {directive}\n"
                f"Approved by Critic: {is_approved}\n"
                f"Successful Code Blocks: {code_count}, Generated Plots: {plot_count}\n\n"
                f"Analysis Plan (excerpt):\n{(analysis_plan or '')[:2000]}\n\n"
                f"Critic Feedback (excerpt):\n{(critic_feedback or '')[:2000]}\n"
            )
            response = llm.invoke([HumanMessage(content=prompt)])
            summary = _normalize_summary_text(getattr(response, "content", response))
            if summary:
                return summary
        except Exception as e:
            logger.warning("LLM summary generation failed, using fallback summary: %s", e)

    return build_fallback_summary(
        directive=directive,
        data_path=data_path,
        is_approved=is_approved,
        code_count=code_count,
        plot_count=plot_count,
        critic_feedback=critic_feedback,
    )


def finalize_run(
    app,
    config: dict,
    thread_id: str,
    directive: str,
    output_base_dir: Optional[str] = None,
    run_name: Optional[str] = None,
    use_llm_summary: Optional[bool] = None,
    created_by: Optional[str] = None,
    artifact_store: Optional[RunArtifactStore] = None,
) -> dict:
    """
    Generate all output artifacts for a completed graph run.

    Args:
        app: The compiled LangGraph application (used to read final state).
        config: The LangGraph config dict (with thread_id in configurable).
        thread_id: The unique run identifier (e.g., "run_20260704_123456_abc12345").
        directive: The original user directive string.
        output_base_dir: Base directory for local outputs. Defaults to <project_root>/output.
        run_name: Optional human-readable name for the run.
        use_llm_summary: Override whether an LLM summarizes the run.
        created_by: Optional normalized creator identity (e.g. from Cloud IAP).
        artifact_store: Optional `RunArtifactStore` override (defaults to `get_artifact_store`).

    Returns:
        A dict with:
        - output_dir: Path or `gs://` prefix to the run output location.
        - report_path: Path or `gs://` URI to final_report.md.
        - pipeline_path: Path or `gs://` URI to analysis_pipeline.py (or None).
        - plot_files: List of saved plot filenames.
        - memory_path: Path or `gs://` URI to run_memory.json.
    """
    if output_base_dir is None:
        project_root = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..")
        )
        output_base_dir = os.path.join(project_root, "output")

    store = artifact_store or get_artifact_store(output_base_dir)
    is_local = isinstance(store, LocalArtifactStore)
    if is_local:
        output_dir = os.path.join(output_base_dir, thread_id)
        os.makedirs(output_dir, exist_ok=True)
    elif isinstance(store, GcsArtifactStore):
        output_dir = (
            f"gs://{store.bucket_name}/{store.prefix}/{thread_id}"
            if store.prefix
            else f"gs://{store.bucket_name}/{thread_id}"
        )
    else:
        output_dir = f"{thread_id}"

    state_data = app.get_state(config).values

    # --- Persist Base64 plots or keep already-stored artifact references ---
    generated_plots = state_data.get("generated_plots", [])
    plot_files: list[str] = []
    seen_plot_files: set[str] = set()
    seen_hashes: set[str] = set()
    for idx, img_item in enumerate(generated_plots):
        try:
            ref_filename = parse_plot_artifact_ref(img_item)
            if ref_filename is not None:
                if not store.exists(thread_id, ref_filename):
                    logger.warning(
                        "Offloaded plot artifact %r missing from store for run %s; omitting from report.",
                        ref_filename,
                        thread_id,
                    )
                    continue
                if ref_filename not in seen_plot_files:
                    plot_files.append(ref_filename)
                    seen_plot_files.add(ref_filename)
                    try:
                        seen_hashes.add(
                            hashlib.sha256(store.read_bytes(thread_id, ref_filename)).hexdigest()
                        )
                    except Exception:
                        pass
                continue

            img_data = decode_base64_image(str(img_item))
            candidate = f"plot_{idx + 1}.png"
            suffix = 1
            while candidate in seen_plot_files:
                candidate = f"plot_{idx + 1}_{suffix}.png"
                suffix += 1
            saved_ref = store.write_bytes(
                thread_id, candidate, img_data, content_type="image/png"
            )
            plot_files.append(candidate)
            seen_plot_files.add(candidate)
            seen_hashes.add(hashlib.sha256(img_data).hexdigest())
            logger.info("Saved generated plot: %s", saved_ref)
        except Exception as e:
            logger.error("Failed to save plot %d: %s", idx, e)

    # Sweep extra image artifacts saved directly to output dir / GCS run prefix (e.g. fig.savefig)
    allowed_plot_exts = {".png", ".jpg", ".jpeg", ".webp"}
    try:
        stored_files = store.list_files(thread_id)
    except Exception as e:
        logger.debug("Skipping stored plot sweep for %s: %s", thread_id, e)
        stored_files = []
    for rel_name in stored_files:
        if "/" in rel_name or rel_name in seen_plot_files:
            continue
        if os.path.splitext(rel_name.lower())[1] not in allowed_plot_exts:
            continue
        try:
            digest = hashlib.sha256(store.read_bytes(thread_id, rel_name)).hexdigest()
            if digest not in seen_hashes:
                seen_hashes.add(digest)
                seen_plot_files.add(rel_name)
                plot_files.append(rel_name)
                logger.info("Included stored plot artifact for %s: %s", thread_id, rel_name)
        except Exception as e:
            logger.warning("Could not read swept plot artifact %s for %s: %s", rel_name, thread_id, e)

    # --- Compile successful code blocks into analysis_pipeline.py ---
    executed_code_blocks = state_data.get("executed_code_blocks", [])
    successful_code = []
    prev_code = None

    for idx, block in enumerate(executed_code_blocks):
        if not block.get("error", False):
            code = block.get("code", "").strip()
            if code and code != prev_code:
                prev_code = code
                iteration = block.get("iteration")
                header = (
                    f"# --- Iteration {iteration}, Code Block {idx + 1} ---"
                    if iteration
                    else f"# --- Code Block {idx + 1} ---"
                )
                successful_code.append(f"{header}\n{code}\n")

    pipeline_path = None
    if successful_code:
        pipeline_parts = [
            "#!/usr/bin/env python\n",
            '"""\nGenerated EEG Analysis Pipeline\n',
            f"Session Thread ID: {_sanitize_docstring_text(thread_id)}\n",
            f"User Directive: {_sanitize_docstring_text(directive)}\n",
        ]
        if state_data.get("retry_count", 0) > 0:
            pipeline_parts.append(
                "Note: Earlier iterations' non-duplicate successful blocks are retained for stateful variable continuity.\n"
            )
        pipeline_parts.extend([
            '"""\n\n',
            "import mne\n",
            "mne.set_config('MNE_MEMMAP_MIN_SIZE', '10M')\n\n",
            "\n".join(successful_code),
        ])
        pipeline_path = store.write_text(
            thread_id,
            "analysis_pipeline.py",
            "".join(pipeline_parts),
        )
        logger.info("Saved successful analysis pipeline script to %s", pipeline_path)

    clean_name = run_name.strip() if isinstance(run_name, str) and run_name.strip() else None
    clean_creator = created_by.strip() if isinstance(created_by, str) and created_by.strip() else None
    should_use_llm = (not src_config.is_testing) if use_llm_summary is None else use_llm_summary
    summary = generate_run_summary(
        directive=directive,
        data_path=state_data.get("data_path", ""),
        analysis_plan=state_data.get("analysis_plan", ""),
        critic_feedback=state_data.get("critic_feedback", ""),
        is_approved=state_data.get("is_approved", False),
        code_count=len(successful_code),
        plot_count=len(plot_files),
        use_llm=should_use_llm,
    )

    # --- Generate final_report.md (primary results first, audit appendix second) ---
    report_title = clean_name if clean_name else f"Session `{thread_id}`"
    rag_history = state_data.get("rag_history", [])
    report_parts: list[str] = [f"# Final Analysis Report - {report_title}\n\n"]
    if clean_name:
        report_parts.append(f"**Session:** `{thread_id}`\n\n")

    report_parts.append("## Executive Summary\n")
    report_parts.append(summary)
    report_parts.append("\n\n")

    report_parts.append("## Methods, Results & Quality Assurance\n")
    report_parts.append(state_data.get("critic_feedback", "No critic feedback registered."))

    if plot_files:
        report_parts.append("\n\n## Visual Artifacts\n")
        for filename in plot_files:
            report_parts.append(f"![{filename}]({filename})\n\n")

    report_parts.append(f"\n---\n\n{AUDIT_APPENDIX_MARKER}\n\n")
    report_parts.append("## Detailed Audit & Provenance\n\n")

    report_parts.append("### 1. User Directive & Raw Metadata\n")
    report_parts.append(f"**Directive:** {directive}\n\n")
    report_parts.append("#### Extracted Metadata:\n")
    report_parts.append(_format_fenced_block(state_data.get("raw_metadata", "{}"), "json"))
    report_parts.append("\n")

    report_parts.append("### 2. Analysis Plan Executed\n")
    report_parts.append(state_data.get("analysis_plan", "No plan generated."))
    report_parts.append("\n\n")

    if rag_history:
        report_parts.append("### 3. RAG Retrieval Audit Log\n")
        report_parts.append(
            "The following scientific findings and API references were "
            "retrieved during the session:\n\n"
        )
        for idx, item in enumerate(rag_history):
            report_parts.append(f"#### Query {idx + 1}: `{item.get('query', '')}`\n")
            report_parts.append(f"- **Paradigm**: {item.get('paradigm', 'N/A')}\n")
            report_parts.append(f"- **Target Collection**: {item.get('target', 'both')}\n\n")
            report_parts.append(
                "<details>\n<summary>Click to view retrieved reference text"
                "</summary>\n\n"
            )
            report_parts.append(item.get("results", "No results returned."))
            report_parts.append("\n\n</details>\n\n")

    if executed_code_blocks:
        report_parts.append("### 4. Code Execution Trace\n")
        report_parts.append(
            "Below is the sequence of Python scripts executed inside "
            "the Docker Sandbox:\n\n"
        )
        for idx, block in enumerate(executed_code_blocks):
            status_str = (
                "❌ Failed" if block.get("error", False) else "✅ Success"
            )
            iteration = block.get("iteration")
            iter_suffix = f" [Iteration {iteration}]" if iteration else ""
            report_parts.append(f"#### Block {idx + 1}{iter_suffix} ({status_str})\n")
            report_parts.append(_format_fenced_block(block.get("code", ""), "python"))
            report_parts.append("##### Output logs:\n")
            cleaned_logs = _clean_report_logs(block.get("logs", "")) or "No output."
            report_parts.append(_format_fenced_block(cleaned_logs))
            report_parts.append("\n")

    report_path = store.write_text(thread_id, "final_report.md", "".join(report_parts))
    logger.info("Report saved to %s", report_path)

    # --- Save structured run memory ---
    memory_path: Optional[str] = (
        os.path.join(output_dir, "run_memory.json") if is_local else None
    )
    try:
        try:
            raw_meta_parsed = json.loads(state_data.get("raw_metadata", "{}"))
        except Exception:
            raw_meta_parsed = state_data.get("raw_metadata", "")

        container_data_path = state_data.get("data_path", "")
        run_memory = {
            "thread_id": thread_id,
            "name": clean_name,
            "created_by": clean_creator,
            "summary": summary,
            "timestamp": datetime.now().isoformat(),
            "user_directive": directive,
            "data_path": container_data_path,
            "raw_metadata": raw_meta_parsed,
            "analysis_plan": state_data.get("analysis_plan", ""),
            "is_approved": state_data.get("is_approved", False),
            "error_count": state_data.get("error_count", 0),
            "retry_count": state_data.get("retry_count", 0),
            "code_block_count": len(successful_code),
            "critic_feedback": state_data.get("critic_feedback", ""),
            "artifacts": {
                "pipeline_script": (
                    f"output/{thread_id}/analysis_pipeline.py"
                    if successful_code
                    else None
                ),
                "report": f"output/{thread_id}/final_report.md",
                "plots": [f"output/{thread_id}/{fn}" for fn in plot_files],
            },
        }
        memory_path = store.write_text(
            thread_id,
            "run_memory.json",
            json.dumps(run_memory, indent=2),
        )
        logger.info("Saved run memory to %s", memory_path)
    except Exception as e:
        logger.error("Failed to save run memory: %s", e)

    return {
        "output_dir": output_dir,
        "report_path": report_path,
        "pipeline_path": pipeline_path,
        "plot_files": plot_files,
        "memory_path": memory_path,
        "name": clean_name,
        "created_by": clean_creator,
        "summary": summary,
        "is_approved": state_data.get("is_approved", False),
    }
