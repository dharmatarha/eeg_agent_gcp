"""
Shared post-processing logic for completed EEG agent runs.

Extracts the finalization code from main.py into a reusable function
so both the CLI entry point and the web server can generate the same
output artifacts (final report, pipeline script, plots, run memory).
"""

import ast
import hashlib
import io
import os
import re
import json
import logging
import tokenize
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
METHODOLOGY_SCHEMA_VERSION = 2


def _extract_ast_load_store(code: str) -> tuple[set[str], set[str], bool]:
    """
    Return `(stored_names, loaded_names, is_restart)` via Python AST inspection.

    `is_restart` is True when a block re-reads a raw EEG dataset (`read_raw*` or
    `read_raw_bids`), indicating a fresh pipeline branch when appearing in a later iteration.
    """
    tree = ast.parse(code)
    stored: set[str] = set()
    loaded: set[str] = set()
    is_restart = False

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                stored.add((alias.asname or alias.name.split(".")[0]).strip())
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    stored.add((alias.asname or alias.name).strip())
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            stored.add(node.name)
        elif isinstance(node, ast.Name):
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                stored.add(node.id)
            elif isinstance(node.ctx, ast.Load):
                loaded.add(node.id)
        elif isinstance(node, ast.Call):
            fname = ""
            if isinstance(node.func, ast.Name):
                fname = node.func.id
            elif isinstance(node.func, ast.Attribute):
                fname = node.func.attr
            if fname.startswith("read_raw"):
                is_restart = True

    # Exclude names that are only defined and used locally within this same block
    external_loads = loaded - stored
    return stored, external_loads, is_restart


def _select_canonical_code_blocks(executed_code_blocks: list[dict]) -> list[tuple[int, dict]]:
    """
    Select the clean canonical sequence of `(orig_index_1based, block)` entries
    for `analysis_pipeline.py` and `analysis_notebook.ipynb`.

    Prunes failed blocks, consecutive duplicates, and superseded Critic-rejected
    iterations when a later iteration restarts independently (using AST Load/Store
    dependency tracking to keep any earlier setup/helper blocks still referenced).
    """
    ok_entries: list[tuple[int, dict]] = []
    prev_code: Optional[str] = None
    for idx, block in enumerate(executed_code_blocks or []):
        if block.get("error", False):
            continue
        code = str(block.get("code") or "").strip()
        if not code or code == prev_code:
            continue
        prev_code = code
        ok_entries.append((idx + 1, block))

    if len(ok_entries) <= 1:
        return ok_entries

    # Parse AST metadata conservatively (unparseable blocks are always retained)
    parsed: list[tuple[set[str], set[str], bool, bool]] = []
    for _, block in ok_entries:
        code = str(block.get("code") or "").strip()
        try:
            stored, loaded, is_restart = _extract_ast_load_store(code)
            parsed.append((stored, loaded, is_restart, True))
        except SyntaxError:
            parsed.append((set(), set(), False, False))

    iterations = [b.get("iteration") for _, b in ok_entries]
    has_multiple_iters = len({it for it in iterations if it is not None}) > 1
    max_iter = max((it for it in iterations if it is not None), default=None)

    if not has_multiple_iters or max_iter is None:
        return ok_entries

    # Check whether the final iteration contains an independent pipeline restart (`read_raw*`)
    final_indices = [i for i, (_, b) in enumerate(ok_entries) if b.get("iteration") == max_iter]
    if not final_indices:
        return ok_entries
    final_restarts = any(parsed[i][2] for i in final_indices)
    if not final_restarts:
        # Later iteration builds incrementally on earlier stateful kernel variables
        return ok_entries

    kept_flags = [False] * len(ok_entries)
    needed_names: set[str] = set()
    final_set = set(final_indices)

    # Walk backwards tracking live symbols so a redefined symbol in Iteration 2
    # (e.g. `raw = read_raw_fif(...)`) satisfies later blocks without pulling in Iteration 1.
    for i in range(len(ok_entries) - 1, -1, -1):
        stored, loaded, _, parse_ok = parsed[i]
        if i in final_set:
            kept_flags[i] = True
            needed_names -= stored
            needed_names.update(loaded)
        elif not parse_ok or (stored & needed_names):
            kept_flags[i] = True
            needed_names -= stored
            needed_names.update(loaded)

    selected = [ok_entries[i] for i, keep in enumerate(kept_flags) if keep]
    return selected or ok_entries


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


def _extract_call_args(text: str, func_pattern: str) -> list[str]:
    """Return balanced inner argument strings for calls matching `func_pattern(`."""
    results: list[str] = []
    for match in re.finditer(rf"{func_pattern}\s*\(", text):
        start = match.end()
        depth = 1
        idx = start
        in_quote: Optional[str] = None
        escaped = False
        while idx < len(text) and depth > 0:
            ch = text[idx]
            if escaped:
                escaped = False
            elif in_quote:
                if ch == "\\":
                    escaped = True
                elif ch == in_quote:
                    in_quote = None
            else:
                if ch in ("'", '"'):
                    in_quote = ch
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        results.append(text[start:idx])
                        break
            idx += 1
    return results


def _split_top_level_args(args_str: str) -> list[str]:
    """Split top-level comma-separated call arguments without splitting brackets or quotes."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_quote: Optional[str] = None
    escaped = False
    for ch in args_str:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if in_quote:
            buf.append(ch)
            if ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"'):
            in_quote = ch
            buf.append(ch)
        elif ch in "([{":
            depth += 1
            buf.append(ch)
        elif ch in ")]}":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and depth == 0:
            item = "".join(buf).strip()
            if item:
                parts.append(item)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_scalar_token(raw: str):
    """Parse simple numeric/string/bool literals safely without eval."""
    val = raw.strip()
    if not val:
        return None
    if (val.startswith("'") and val.endswith("'")) or (val.startswith('"') and val.endswith('"')):
        return val[1:-1]
    if val == "None":
        return None
    if val == "True":
        return True
    if val == "False":
        return False
    try:
        if "." in val or "e" in val.lower():
            return float(val)
        return int(val)
    except ValueError:
        return None


def _parse_call_kwargs(args_str: str) -> tuple[list[str], dict[str, str]]:
    positional: list[str] = []
    kwargs: dict[str, str] = {}
    for token in _split_top_level_args(args_str):
        eq_idx = -1
        depth = 0
        in_quote: Optional[str] = None
        escaped = False
        for i, ch in enumerate(token):
            if escaped:
                escaped = False
            elif in_quote:
                if ch == "\\":
                    escaped = True
                elif ch == in_quote:
                    in_quote = None
            elif ch in ("'", '"'):
                in_quote = ch
            elif ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth = max(0, depth - 1)
            elif ch == "=" and depth == 0:
                if i + 1 < len(token) and token[i + 1] == "=":
                    break
                eq_idx = i
                break
        if eq_idx > 0:
            key = token[:eq_idx].strip()
            if key.isidentifier():
                kwargs[key] = token[eq_idx + 1 :].strip()
                continue
        positional.append(token)
    return positional, kwargs


def _to_float_or_none(raw: Optional[str]) -> Optional[float]:
    if raw is None:
        return None
    parsed = _parse_scalar_token(raw)
    if isinstance(parsed, (int, float)) and not isinstance(parsed, bool):
        return float(parsed)
    return None


def _to_float_list(raw: Optional[str]) -> Optional[list[float]]:
    if not raw:
        return None
    stripped = raw.strip()
    if stripped.startswith(("[", "(")) and stripped.endswith(("]", ")")):
        vals = [_to_float_or_none(item) for item in _split_top_level_args(stripped[1:-1])]
        nums = [v for v in vals if v is not None]
        return nums or None
    single = _to_float_or_none(stripped)
    return [single] if single is not None else None


def _strip_python_comments(code: str) -> str:
    """Remove Python `# ...` comments outside string literals, preserving code formatting."""
    if not code:
        return ""
    lines = code.splitlines(keepends=True)
    comment_spans: list[tuple[int, int]] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(code).readline):
            if tok.type == tokenize.COMMENT:
                comment_spans.append(tok.start)
    except (tokenize.TokenError, IndentationError):
        return "\n".join(
            line for line in code.splitlines() if not line.lstrip().startswith("#")
        )

    for row, col in reversed(comment_spans):
        idx = row - 1
        if 0 <= idx < len(lines):
            line = lines[idx]
            ending = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
            lines[idx] = line[:col] + ending
    return "".join(lines)


def _extract_imported_modules(code: str, pkg_map: dict[str, str]) -> list[str]:
    """Collect canonical third-party package names imported in `code` via AST with regex fallback."""
    imported: set[str] = set()
    try:
        tree = ast.parse(code)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = (alias.name or "").split(".", 1)[0]
                    if top in pkg_map:
                        imported.add(pkg_map[top])
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".", 1)[0]
                if top in pkg_map:
                    imported.add(pkg_map[top])
        return sorted(imported)
    except SyntaxError:
        for match in re.finditer(r"^\s*(?:import|from)\s+([^\n;#]+)", code, flags=re.MULTILINE):
            stmt = match.group(1)
            for item in stmt.split(","):
                mod = item.strip().split()[0].split(".")[0] if item.strip() else ""
                if mod in pkg_map:
                    imported.add(pkg_map[mod])
        return sorted(imported)


def _to_literal_list_or_str(raw: Optional[str]):
    """Parse quoted strings or tuple/list literals of scalars safely without eval."""
    if not raw:
        return None
    stripped = raw.strip()
    if stripped.startswith(("[", "(")) and stripped.endswith(("]", ")")):
        items = _split_top_level_args(stripped[1:-1])
        parsed_items = []
        for item in items:
            item_s = item.strip()
            if item_s == "None":
                parsed_items.append(None)
                continue
            val = _parse_scalar_token(item_s)
            if val is None:
                return None
            parsed_items.append(val)
        return parsed_items
    parsed = _parse_scalar_token(stripped)
    if isinstance(parsed, (str, int, float)) and not isinstance(parsed, bool):
        return parsed
    return None


def _extract_methodology_heuristic(code_text: str, analysis_plan: str = "") -> dict:
    """Deterministically extract structured EEG analysis parameters from executed code and plan."""
    code = _strip_python_comments(code_text or "")
    plan = analysis_plan or ""

    preprocessing: dict = {
        "resample_hz": None,
        "bandpass_hz": None,
        "fir_design": None,
        "notch_hz": None,
        "reference": None,
        "montage": None,
        "bad_channels_handling": None,
        "ica": {
            "enabled": False,
            "method": None,
            "n_components": None,
            "excluded_labels": [],
        },
    }
    epoching: dict = {
        "mode": None,
        "duration_sec": None,
        "tmin_sec": None,
        "tmax_sec": None,
        "baseline": None,
        "reject_criteria": None,
    }
    spectral: dict = {
        "method": None,
        "fmin_hz": None,
        "fmax_hz": None,
        "n_fft": None,
        "bands_hz": None,
    }
    connectivity: dict = {
        "method": None,
        "mode": None,
        "fmin_hz": None,
        "fmax_hz": None,
        "faverage": None,
    }
    source_space: dict = {
        "enabled": False,
        "template": None,
        "inverse_method": None,
    }

    for args_str in _extract_call_args(code, r"\.filter"):
        pos, kw = _parse_call_kwargs(args_str)
        l_raw = kw.get("l_freq") if "l_freq" in kw else (pos[0] if len(pos) >= 1 else None)
        h_raw = kw.get("h_freq") if "h_freq" in kw else (pos[1] if len(pos) >= 2 else None)
        l_val = _to_float_or_none(l_raw)
        h_val = _to_float_or_none(h_raw)
        if l_val is not None or h_val is not None:
            preprocessing["bandpass_hz"] = [l_val, h_val]
        if "fir_design" in kw:
            fir = _parse_scalar_token(kw["fir_design"])
            if isinstance(fir, str):
                preprocessing["fir_design"] = fir

    for args_str in _extract_call_args(code, r"\.notch_filter"):
        pos, kw = _parse_call_kwargs(args_str)
        freqs_raw = kw.get("freqs") if "freqs" in kw else (pos[0] if pos else None)
        freqs = _to_float_list(freqs_raw)
        if freqs:
            preprocessing["notch_hz"] = freqs

    for args_str in _extract_call_args(code, r"\.resample"):
        pos, kw = _parse_call_kwargs(args_str)
        sfreq_raw = kw.get("sfreq") if "sfreq" in kw else (pos[0] if pos else None)
        sfreq = _to_float_or_none(sfreq_raw)
        if sfreq is not None:
            preprocessing["resample_hz"] = sfreq

    for args_str in _extract_call_args(code, r"\.set_eeg_reference"):
        pos, kw = _parse_call_kwargs(args_str)
        if "ref_channels" in kw or pos:
            ref_raw = kw.get("ref_channels") if "ref_channels" in kw else pos[0]
            parsed_ref = _to_literal_list_or_str(ref_raw)
            if parsed_ref is not None:
                preprocessing["reference"] = parsed_ref
        else:
            preprocessing["reference"] = "average"

    for args_str in _extract_call_args(code, r"(?:\bmne\.channels\.|\b)make_standard_montage"):
        pos, kw = _parse_call_kwargs(args_str)
        m_raw = kw.get("kind") if "kind" in kw else (pos[0] if pos else None)
        if m_raw:
            parsed_m = _parse_scalar_token(m_raw)
            if isinstance(parsed_m, str):
                preprocessing["montage"] = parsed_m

    for args_str in _extract_call_args(code, r"\.set_montage"):
        pos, kw = _parse_call_kwargs(args_str)
        m_raw = kw.get("montage") if "montage" in kw else (pos[0] if pos else None)
        if m_raw:
            parsed_m = _parse_scalar_token(m_raw)
            if isinstance(parsed_m, str):
                preprocessing["montage"] = parsed_m

    if ".interpolate_bads(" in code:
        preprocessing["bad_channels_handling"] = "interpolate_bads"

    for args_str in _extract_call_args(code, r"(?:\bmne\.preprocessing\.|\b)ICA"):
        preprocessing["ica"]["enabled"] = True
        pos, kw = _parse_call_kwargs(args_str)
        if "method" in kw:
            m_val = _parse_scalar_token(kw["method"])
            if isinstance(m_val, str):
                preprocessing["ica"]["method"] = m_val
        n_raw = kw.get("n_components") if "n_components" in kw else (pos[0] if pos else None)
        if n_raw:
            n_val = _parse_scalar_token(n_raw)
            if isinstance(n_val, (int, float)) and not isinstance(n_val, bool):
                preprocessing["ica"]["n_components"] = n_val

    for args_str in _extract_call_args(code, r"(?:\bmne\.|\b)make_fixed_length_epochs"):
        _, kw = _parse_call_kwargs(args_str)
        epoching["mode"] = "fixed_length"
        dur = _to_float_or_none(kw.get("duration"))
        if dur is not None:
            epoching["duration_sec"] = dur

    for args_str in _extract_call_args(code, r"(?:\bmne\.|\b)Epochs"):
        pos, kw = _parse_call_kwargs(args_str)
        epoching["mode"] = "event_locked"
        tmin_val = _to_float_or_none(kw.get("tmin") if "tmin" in kw else (pos[3] if len(pos) >= 4 else None))
        tmax_val = _to_float_or_none(kw.get("tmax") if "tmax" in kw else (pos[4] if len(pos) >= 5 else None))
        if tmin_val is not None:
            epoching["tmin_sec"] = tmin_val
        if tmax_val is not None:
            epoching["tmax_sec"] = tmax_val
        if "baseline" in kw:
            parsed_bl = _to_literal_list_or_str(kw["baseline"])
            epoching["baseline"] = parsed_bl if parsed_bl is not None else kw["baseline"].strip()
        if "reject" in kw:
            rej_raw = kw["reject"].strip()
            if rej_raw and rej_raw != "None":
                parsed_rej = _to_literal_list_or_str(rej_raw)
                epoching["reject_criteria"] = parsed_rej if parsed_rej is not None else rej_raw

    for args_str in _extract_call_args(code, r"(?:\bmne\.time_frequency\.|\b)psd_array_welch"):
        _, kw = _parse_call_kwargs(args_str)
        spectral["method"] = "welch"
        for key, out_key in (("fmin", "fmin_hz"), ("fmax", "fmax_hz")):
            num = _to_float_or_none(kw.get(key))
            if num is not None:
                spectral[out_key] = num
        if "n_fft" in kw:
            n_fft = _parse_scalar_token(kw["n_fft"])
            if isinstance(n_fft, int) and not isinstance(n_fft, bool):
                spectral["n_fft"] = n_fft

    for args_str in _extract_call_args(code, r"\.compute_psd"):
        _, kw = _parse_call_kwargs(args_str)
        method_val = _parse_scalar_token(kw["method"]) if "method" in kw else "welch"
        if isinstance(method_val, str):
            spectral["method"] = method_val
        for key, out_key in (("fmin", "fmin_hz"), ("fmax", "fmax_hz")):
            num = _to_float_or_none(kw.get(key))
            if num is not None:
                spectral[out_key] = num
        if "n_fft" in kw:
            n_fft = _parse_scalar_token(kw["n_fft"])
            if isinstance(n_fft, int) and not isinstance(n_fft, bool):
                spectral["n_fft"] = n_fft

    for args_str in _extract_call_args(code, r"(?:\bmne_connectivity\.|\b)spectral_connectivity_(?:epochs|time)"):
        _, kw = _parse_call_kwargs(args_str)
        if "method" in kw:
            m_val = _parse_scalar_token(kw["method"])
            connectivity["method"] = m_val if m_val is not None else kw["method"].strip()
        if "mode" in kw:
            mode_val = _parse_scalar_token(kw["mode"])
            if isinstance(mode_val, str):
                connectivity["mode"] = mode_val
        for key, out_key in (("fmin", "fmin_hz"), ("fmax", "fmax_hz")):
            num = _to_float_or_none(kw.get(key))
            if num is None:
                num_list = _to_float_list(kw.get(key))
                if num_list:
                    num = num_list[0]
            if num is not None:
                connectivity[out_key] = num
        if "faverage" in kw:
            fav = _parse_scalar_token(kw["faverage"])
            if isinstance(fav, bool):
                connectivity["faverage"] = fav

    if any(tok in code for tok in ("fetch_fsaverage", "setup_source_space", "make_inverse_operator", "apply_inverse")):
        source_space["enabled"] = True
        if "fsaverage" in code:
            source_space["template"] = "fsaverage"
        for args_str in _extract_call_args(code, r"(?:\bmne\.minimum_norm\.|\b)apply_inverse"):
            _, kw = _parse_call_kwargs(args_str)
            if "method" in kw:
                inv_m = _parse_scalar_token(kw["method"])
                if isinstance(inv_m, str):
                    source_space["inverse_method"] = inv_m

    pkg_map = {
        "mne": "mne",
        "mne_bids": "mne-bids",
        "mne_connectivity": "mne-connectivity",
        "mne_bids_pipeline": "mne-bids-pipeline",
        "nibabel": "nibabel",
        "nilearn": "nilearn",
        "scipy": "scipy",
        "numpy": "numpy",
        "pandas": "pandas",
        "sklearn": "scikit-learn",
        "matplotlib": "matplotlib",
    }
    imported = _extract_imported_modules(code, pkg_map)

    combined_lower = (code + "\n" + plan).lower()
    if source_space["enabled"]:
        paradigm = "source-space"
    elif connectivity["method"] is not None or "connectivity" in combined_lower:
        paradigm = "connectivity"
    elif epoching["mode"] == "event_locked" or "erp" in combined_lower or "evoked" in combined_lower:
        paradigm = "ERP"
    elif spectral["method"] is not None or "psd" in combined_lower or "spectrum" in combined_lower:
        paradigm = "spectral"
    elif "resting" in combined_lower:
        paradigm = "resting-state"
    else:
        paradigm = "general"

    stats_method = None
    if "pingouin" in imported or "rm_anova" in combined_lower or "anova" in combined_lower:
        stats_method = "anova"
    elif "mixedlm" in combined_lower or "lmm" in combined_lower:
        stats_method = "lmm"
    elif "permutation_cluster" in combined_lower:
        stats_method = "cluster_permutation"
    elif "ttest" in combined_lower or "t-test" in combined_lower:
        stats_method = "ttest"

    mc_correction = None
    if "fdrcorrection" in combined_lower or "fdr_bh" in combined_lower or "fdr" in combined_lower:
        mc_correction = "fdr_bh"
    elif "bonferroni" in combined_lower:
        mc_correction = "bonferroni"

    seed_match = re.search(r"random_state\s*=\s*(\d+)", code_text or "")
    n_perm_match = re.search(r"n_permutations\s*=\s*(\d+)", code_text or "")
    statistics_meta = {
        "method": stats_method,
        "multiple_comparisons": mc_correction,
        "alpha": 0.05 if ("0.05" in combined_lower and stats_method) else None,
        "n_permutations": int(n_perm_match.group(1)) if n_perm_match else None,
        "random_state": int(seed_match.group(1)) if seed_match else None,
    }

    return {
        "schema_version": METHODOLOGY_SCHEMA_VERSION,
        "paradigm": paradigm,
        "preprocessing": preprocessing,
        "epoching": epoching,
        "spectral": spectral,
        "connectivity": connectivity,
        "source_space": source_space,
        "statistics": statistics_meta,
        "qc_artifact_file": None,
        "libraries": imported,
        "notes": None,
    }


def _merge_non_null(base: dict, override: dict) -> dict:
    """Recursively merge non-null known schema fields from `override` onto `base`."""
    merged = dict(base)
    for k, v in override.items():
        if k not in base or v is None:
            continue
        if isinstance(merged.get(k), dict):
            if isinstance(v, dict):
                child = _merge_non_null(merged[k], v)
                if k in ("ica", "source_space") and merged[k].get("enabled") is True and child.get("enabled") is False:
                    child["enabled"] = True
                merged[k] = child
            continue
        if isinstance(merged.get(k), list):
            if isinstance(v, list) and (v or not merged[k]):
                merged[k] = v
            continue
        if isinstance(v, str) and not v.strip() and merged.get(k) not in (None, ""):
            continue
        merged[k] = v
    return merged


def _parse_json_object_tolerant(raw_text: str) -> Optional[dict]:
    """Parse a JSON object from raw text, fenced blocks, or prose-wrapped output."""
    text = (raw_text or "").strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, flags=re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            obj, _ = decoder.raw_decode(text[match.start():])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def extract_methodology_metadata(
    analysis_plan: str,
    successful_code: list[str],
    critic_feedback: str = "",
    use_llm: bool = True,
) -> dict:
    """Extract normalized methodology metadata from executed scripts, using LLM refinement when enabled."""
    code_text = "\n\n".join(successful_code or [])
    baseline = _extract_methodology_heuristic(code_text, analysis_plan)
    if not use_llm or not (code_text.strip() or (analysis_plan or "").strip()):
        return baseline

    try:
        from langchain_core.messages import HumanMessage
        from src.agents.llm_factory import get_llm

        llm = get_llm(agent_type="text", temperature=0.0, role="summarizer")
        bounded_code = code_text[:10000]
        bounded_plan = (analysis_plan or "")[:4000]
        bounded_critic = (critic_feedback or "")[:2000]
        prompt = (
            "Extract the executed EEG analysis parameters into a SINGLE valid JSON object "
            "matching the schema below. Output ONLY raw JSON (no markdown commentary). "
            "Set any unused fields to null.\n\n"
            f"Baseline heuristic extraction (preserve schema keys and schema_version={METHODOLOGY_SCHEMA_VERSION}):\n"
            f"{json.dumps(baseline, indent=2)}\n\n"
            f"Executed Code:\n{bounded_code}\n\n"
            f"Analysis Plan (excerpt):\n{bounded_plan}\n\n"
            f"Critic Feedback (excerpt):\n{bounded_critic}\n"
        )
        response = llm.invoke([HumanMessage(content=prompt)])
        raw_text = normalize_llm_text(getattr(response, "content", response))
        parsed = _parse_json_object_tolerant(raw_text)
        if isinstance(parsed, dict):
            merged = _merge_non_null(baseline, parsed)
            merged["schema_version"] = METHODOLOGY_SCHEMA_VERSION
            return merged
    except Exception as e:
        logger.warning("LLM methodology extraction failed, using heuristic baseline: %s", e)

    return baseline


def _to_notebook_source(text: str) -> list[str]:
    """Split text into Jupyter nbformat `source` line strings preserving trailing newlines."""
    if not text:
        return []
    return text.splitlines(keepends=True)


def build_analysis_notebook_json(
    run_id: str,
    user_directive: str,
    data_path: str,
    analysis_plan: str,
    code_blocks: list[dict],
    runtime_env: Optional[dict] = None,
    study_tag: Optional[str] = None,
) -> str:
    """Build a valid Jupyter nbformat v4.5 JSON notebook string from canonical code blocks."""
    header_lines = [
        f"# EEG Analysis Notebook — `{run_id}`\n\n",
        f"- **Data Path:** `{data_path or 'N/A'}`\n",
    ]
    if study_tag:
        header_lines.append(f"- **Study Tag:** `{study_tag}`\n")
    header_lines.append(f"- **Directive:** {user_directive or 'N/A'}\n")
    if isinstance(runtime_env, dict) and runtime_env:
        pkgs = runtime_env.get("packages") or {}
        if isinstance(pkgs, dict) and pkgs:
            key_versions = ", ".join(
                f"{k}=={v}" for k, v in list(pkgs.items())[:8] if v
            )
            if key_versions:
                header_lines.append(f"- **Environment:** `{key_versions}`\n")
    if analysis_plan:
        excerpt = analysis_plan.strip()
        if len(excerpt) > 3000:
            excerpt = excerpt[:3000] + "\n\n... *(truncated; see final_report.md for full plan)*"
        header_lines.append(f"\n## Analysis Plan\n\n{excerpt}\n")

    cells: list[dict] = [
        {
            "cell_type": "markdown",
            "id": "eeg-header-0",
            "metadata": {},
            "source": _to_notebook_source("".join(header_lines)),
        },
        {
            "cell_type": "code",
            "id": "eeg-setup-1",
            "execution_count": None,
            "metadata": {},
            "outputs": [],
            "source": _to_notebook_source(
                "import os\n"
                "import mne\n\n"
                "os.environ.setdefault('MNE_MEMMAP_MIN_SIZE', '10M')\n"
                "mne.set_config('MNE_MEMMAP_MIN_SIZE', '10M')\n"
                "OUTPUT_DIR = os.environ.get('EEG_OUTPUT_DIR', './output')\n"
                "os.makedirs(OUTPUT_DIR, exist_ok=True)\n"
            ),
        },
    ]

    for idx, block in enumerate(code_blocks, start=1):
        code_text = str(block.get("code") or "").strip()
        if not code_text:
            continue
        cells.append(
            {
                "cell_type": "code",
                "id": f"eeg-block-{idx}",
                "execution_count": None,
                "metadata": {},
                "outputs": [],
                "source": _to_notebook_source(code_text + "\n"),
            }
        )

    notebook = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "kernelspec": {
                "display_name": "Python 3",
                "language": "python",
                "name": "python3",
            },
            "language_info": {
                "name": "python",
                "version": "3.11",
                "file_extension": ".py",
                "mimetype": "text/x-python",
            },
            "eeg_adk": {
                "run_id": run_id,
                "study_tag": study_tag,
            },
        },
        "cells": cells,
    }
    return json.dumps(notebook, indent=2)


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
    study_tag: Optional[str] = None,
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

    # --- Compile canonical successful code blocks into analysis_pipeline.py & analysis_notebook.ipynb ---
    executed_code_blocks = state_data.get("executed_code_blocks", [])
    canonical_pairs = _select_canonical_code_blocks(executed_code_blocks)
    canonical_blocks = [block for _, block in canonical_pairs]
    successful_code = []
    for orig_idx, block in canonical_pairs:
        code = str(block.get("code") or "").strip()
        iteration = block.get("iteration")
        header = (
            f"# --- Iteration {iteration}, Code Block {orig_idx} ---"
            if iteration
            else f"# --- Code Block {orig_idx} ---"
        )
        successful_code.append(f"{header}\n{code}\n")

    pipeline_path = None
    notebook_path = None
    if successful_code:
        pipeline_parts = [
            "#!/usr/bin/env python\n",
            '"""\nGenerated EEG Analysis Pipeline\n',
            f"Session Thread ID: {_sanitize_docstring_text(thread_id)}\n",
            f"User Directive: {_sanitize_docstring_text(directive)}\n",
        ]
        if state_data.get("retry_count", 0) > 0:
            pipeline_parts.append(
                "Note: Canonical blocks selected via AST dependency analysis; full execution trace is preserved in final_report.md.\n"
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

        notebook_json = build_analysis_notebook_json(
            run_id=thread_id,
            user_directive=directive,
            data_path=state_data.get("data_path", ""),
            analysis_plan=state_data.get("analysis_plan", ""),
            code_blocks=canonical_blocks,
            runtime_env=state_data.get("runtime_env"),
            study_tag=study_tag,
        )
        notebook_path = store.write_text(
            thread_id,
            "analysis_notebook.ipynb",
            notebook_json,
            content_type="application/x-ipynb+json; charset=utf-8",
        )
        logger.info("Saved reproducible Jupyter notebook to %s", notebook_path)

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

    methodology = extract_methodology_metadata(
        analysis_plan=state_data.get("analysis_plan", ""),
        successful_code=successful_code,
        critic_feedback=state_data.get("critic_feedback", ""),
        use_llm=should_use_llm,
    )
    if store.exists(thread_id, "qc_summary.csv"):
        methodology["qc_artifact_file"] = "qc_summary.csv"
    runtime_env = state_data.get("runtime_env") or {}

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

    if isinstance(runtime_env, dict) and runtime_env:
        report_parts.append("### 5. Reproducibility & Runtime Environment\n")
        report_parts.append(f"- **Source:** `{runtime_env.get('source', 'live_probe')}`\n")
        if runtime_env.get("memory_limit"):
            report_parts.append(f"- **Memory Limit:** `{runtime_env.get('memory_limit')}`\n")
        if runtime_env.get("mpl_backend"):
            report_parts.append(f"- **MPLBACKEND:** `{runtime_env.get('mpl_backend')}`\n")
        pkgs = runtime_env.get("packages") or {}
        if isinstance(pkgs, dict) and pkgs:
            pkg_rows = [f"`{k}=={v}`" for k, v in sorted(pkgs.items()) if v]
            if pkg_rows:
                report_parts.append(f"- **Packages:** {', '.join(pkg_rows)}\n")
        if methodology.get("qc_artifact_file"):
            report_parts.append(f"- **QC Artifact:** `{methodology['qc_artifact_file']}`\n")
        report_parts.append("\n")

    report_path = store.write_text(thread_id, "final_report.md", "".join(report_parts))
    logger.info("Report saved to %s", report_path)

    # --- Save structured run memory ---
    memory_path: Optional[str] = (
        os.path.join(output_dir, "run_memory.json") if is_local else None
    )
    raw_ref = state_data.get("reference_run")
    ref_items = raw_ref if isinstance(raw_ref, list) else ([raw_ref] if isinstance(raw_ref, dict) else [])
    reference_run_ids: list[str] = []
    for item in ref_items:
        if isinstance(item, dict):
            tid = item.get("thread_id") or item.get("run_id")
            if isinstance(tid, str) and tid.strip() and tid.strip() not in reference_run_ids:
                reference_run_ids.append(tid.strip())
    reference_run_id = reference_run_ids[0] if reference_run_ids else None

    existing_template_flag = False
    try:
        if store.exists(thread_id, "run_memory.json"):
            prev_mem = json.loads(store.read_text(thread_id, "run_memory.json"))
            if isinstance(prev_mem, dict):
                existing_template_flag = bool(prev_mem.get("is_template", False))
    except Exception:
        pass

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
            "reuse_mode": state_data.get("reuse_mode") or "adapt_to_dataset",
            "reference_run_id": reference_run_id,
            "reference_run_ids": reference_run_ids,
            "is_template": existing_template_flag,
            "study_tag": (study_tag.strip() if isinstance(study_tag, str) and study_tag.strip() else None),
            "runtime_env": runtime_env if isinstance(runtime_env, dict) and runtime_env else None,
            "methodology": methodology,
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
                "notebook": (
                    f"output/{thread_id}/analysis_notebook.ipynb"
                    if notebook_path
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
        "notebook_path": notebook_path,
        "plot_files": plot_files,
        "memory_path": memory_path,
        "name": clean_name,
        "created_by": clean_creator,
        "summary": summary,
        "methodology": methodology,
        "reference_run_id": reference_run_id,
        "reference_run_ids": reference_run_ids,
        "is_approved": state_data.get("is_approved", False),
        "study_tag": study_tag,
    }
