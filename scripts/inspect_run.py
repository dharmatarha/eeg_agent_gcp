#!/usr/bin/env python3
"""
EEG-ADK Run Inspection Utility.

This script queries the checkpoints database (SQLite `logs/checkpoints.sqlite` or
PostgreSQL via `DATABASE_URL`) to view, list, and debug previous execution runs.
It retrieves states serialized by LangGraph's checkpointer, formatting details like:
- User directive, creator identity, and input data paths.
- Raw metadata extracted from the dataset headers.
- The generated Analysis Plan.
- Sandbox code execution traces (code blocks, execution logs, status).
- Critic reviews, approvals, and error counts.

Usage:
    python scripts/inspect_run.py --list
    python scripts/inspect_run.py --thread-id run_YYYYMMDD_HHMMSS_uuid
"""

import argparse
import json
import os
import sys

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.graph.workflow import close_default_checkpointer, get_default_checkpointer
from src.web.db import (
    _db_connection,
    _table_exists,
    close_db_pools,
    get_default_db_target,
    get_run_by_id,
    is_postgres_target,
    resolve_run_id,
)


def list_checkpoint_threads(db_target: str) -> list[str]:
    """Return distinct `thread_id` values in `checkpoints` sorted newest-first."""
    is_pg = is_postgres_target(db_target)
    if not is_pg and not os.path.exists(db_target):
        raise FileNotFoundError(f"Database file not found at '{db_target}'")

    with _db_connection(db_target) as conn:
        if not _table_exists(conn, "checkpoints", is_pg):
            return []
        rows = conn.execute("SELECT DISTINCT thread_id FROM checkpoints").fetchall()

    thread_ids = [row[0] for row in rows if row and row[0]]
    thread_ids.sort(reverse=True)
    return thread_ids


def print_runs_list(db_target: str, thread_ids: list[str], saver) -> None:
    """Print summary lines for all discovered checkpoint threads."""
    print("\n=== Available Runs (Most Recent First) ===")
    for idx, tid in enumerate(thread_ids):
        config = {"configurable": {"thread_id": tid}}
        checkpoint = saver.get(config)
        run_meta = get_run_by_id(db_target, tid) or {}
        directive = "N/A"
        if checkpoint:
            channel_values = checkpoint.get("channel_values", {})
            directive = channel_values.get("user_directive", "N/A")
            if len(directive) > 60:
                directive = directive[:57] + "..."
        name_suffix = f" ({run_meta['name']})" if run_meta.get("name") else ""
        tpl_badge = " [TEMPLATE]" if run_meta.get("is_template") else ""
        print(f"[{idx + 1}] Thread: {tid}{name_suffix}{tpl_badge}")
        if run_meta.get("created_by"):
            print(f"    Created By: {run_meta['created_by']}")
        if run_meta.get("reference_run_ids"):
            print(f"    Derived from: {', '.join(run_meta['reference_run_ids'])}")
        print(f"    Directive: {directive}")
        if run_meta.get("summary"):
            print(f"    Summary: {run_meta['summary']}")
        print("-" * 50)


def inspect_thread(
    db_target: str,
    thread_id: str,
    *,
    saver=None,
    show_code: bool = False,
    show_plan: bool = False,
    input_fn=input,
) -> bool:
    """Display checkpoint state for `thread_id`. Returns False if no checkpoint exists."""
    checkpointer = saver or get_default_checkpointer(db_target)
    config = {"configurable": {"thread_id": thread_id}}
    checkpoint = checkpointer.get(config)
    if not checkpoint:
        return False

    channel_values = checkpoint.get("channel_values", {})
    run_meta = get_run_by_id(db_target, thread_id) or {}

    print("\n" + "=" * 60)
    print(f"         RUN OVERVIEW: {thread_id}")
    if run_meta.get("name"):
        print(f"         NAME: {run_meta['name']}")
    if run_meta.get("created_by"):
        print(f"         CREATED BY: {run_meta['created_by']}")
    if run_meta.get("is_template"):
        print("         TEMPLATE: Yes")
    print("=" * 60)
    if run_meta.get("summary"):
        print(f"\n* Summary:")
        print(f"  {run_meta['summary']}")
    if run_meta.get("reference_run_ids"):
        print(f"\n* Derived From:")
        print(f"  {', '.join(run_meta['reference_run_ids'])}")
    if channel_values.get("reuse_mode"):
        print(f"\n* Reuse Mode:")
        print(f"  {channel_values['reuse_mode']}")
    try:
        from src.web.storage import get_artifact_store

        store = get_artifact_store(os.path.join(_PROJECT_ROOT, "output"))
        if store.exists(thread_id, "run_memory.json"):
            mem_data = json.loads(store.read_text(thread_id, "run_memory.json"))
            if isinstance(mem_data, dict) and isinstance(mem_data.get("methodology"), dict):
                meth = mem_data["methodology"]
                print("\n* Methodology:")
                print(
                    f"  paradigm={meth.get('paradigm')}, "
                    f"bandpass={meth.get('preprocessing', {}).get('bandpass_hz')}, "
                    f"spectral={meth.get('spectral', {}).get('method')}, "
                    f"connectivity={meth.get('connectivity', {}).get('method')}"
                )
    except Exception:
        pass

    print(f"\n* User Directive:")
    print(f"  {channel_values.get('user_directive', 'N/A')}")

    print(f"\n* Data Path:")
    print(f"  {channel_values.get('data_path', 'N/A')}")

    raw_meta = channel_values.get("raw_metadata", "{}")
    print(f"\n* Raw Metadata:")
    print(f"  {raw_meta.strip()}")

    plan = channel_values.get("analysis_plan", "")
    plan_status = "Generated" if plan else "Not generated yet"
    print(f"\n* Analysis Plan ({plan_status}):")
    if plan:
        if show_plan:
            print("-" * 40)
            print(plan.strip())
            print("-" * 40)
        else:
            lines = plan.strip().split("\n")
            preview = "\n".join(lines[:5])
            print("-" * 40)
            print(preview)
            if len(lines) > 5:
                print(
                    f"... ({len(lines) - 5} more lines. Use -p or --show-plan to see the full plan) ..."
                )
            print("-" * 40)

    code_blocks = channel_values.get("executed_code_blocks", [])
    print(f"\n* Code Execution Summary:")
    print(f"  - Total blocks executed: {len(code_blocks)}")

    succeeded = sum(1 for b in code_blocks if not b.get("error", False))
    failed = sum(1 for b in code_blocks if b.get("error", False))
    print(f"  - Succeeded blocks: {succeeded}")
    print(f"  - Failed blocks: {failed}")

    if code_blocks and (
        show_code
        or input_fn("\nShow executed code blocks and outputs? (y/n) [n]: ").strip().lower() == "y"
    ):
        for idx, block in enumerate(code_blocks):
            status = "❌ Failed" if block.get("error", False) else "✅ Succeeded"
            iteration = block.get("iteration")
            iter_suffix = f" [Iteration {iteration}]" if iteration is not None else ""
            print(f"\n--- Code Block {idx + 1}{iter_suffix} ({status}) ---")
            print(block.get("code", "").strip())
            if block.get("error", False) or block.get("logs", "").strip():
                print(f"\nLogs/Errors:")
                print(block.get("logs", "").strip())
            print("-" * 40)

    plots = channel_values.get("generated_plots", [])
    print(f"\n* Generated Plots: {len(plots)}")

    feedback = channel_values.get("critic_feedback", "")
    approved = channel_values.get("is_approved", False)
    verdict = "✅ APPROVED" if approved else "❌ REJECTED"
    print(f"\n* Critic Verdict: {verdict}")
    if feedback:
        print(f"  Feedback:")
        feedback_lines = feedback.strip().split("\n")
        preview_feedback = "\n".join(feedback_lines[:5])
        print("  " + preview_feedback.replace("\n", "\n  "))
        if len(feedback_lines) > 5:
            print(f"  ... ({len(feedback_lines) - 5} more lines of feedback) ...")

    print(f"\n* Error Count: {channel_values.get('error_count', 0)}")
    print(f"* Retry Count: {channel_values.get('retry_count', 0)}")
    print("=" * 60 + "\n")
    return True


def main():
    """
    Parse command line arguments, connect to SQLite or PostgreSQL checkpoints,
    list available runs, and print the detailed overview of the selected run.
    """
    parser = argparse.ArgumentParser(
        description="Inspect EEG-ADK Multi-Agent run history and checkpoints."
    )
    parser.add_argument("-t", "--thread-id", help="The Thread ID or Run Name of the run to inspect.")
    parser.add_argument("-l", "--list", action="store_true", help="List all available runs in the database.")
    parser.add_argument(
        "-c", "--show-code", action="store_true", help="Print the executed Python code blocks and logs."
    )
    parser.add_argument(
        "-p", "--show-plan", action="store_true", help="Print the generated Analysis Plan."
    )
    parser.add_argument(
        "-d",
        "--db-path",
        default=None,
        help="SQLite path or PostgreSQL DSN (defaults to DATABASE_URL or logs/checkpoints.sqlite).",
    )

    args = parser.parse_args()
    db_target = args.db_path or get_default_db_target(
        os.path.join(_PROJECT_ROOT, "logs", "checkpoints.sqlite")
    )

    try:
        try:
            thread_ids = list_checkpoint_threads(db_target)
        except FileNotFoundError as exc:
            print(f"Error: {exc}")
            sys.exit(1)
        except Exception as exc:
            print(f"Error querying database: {exc}")
            sys.exit(1)

        if not thread_ids:
            print("No runs found in the checkpoints database.")
            sys.exit(0)

        saver = get_default_checkpointer(db_target)

        selected_thread_id = args.thread_id
        if selected_thread_id:
            selected_thread_id = resolve_run_id(db_target, selected_thread_id) or selected_thread_id

        if not selected_thread_id or args.list:
            print_runs_list(db_target, thread_ids, saver)
            if args.list:
                sys.exit(0)

            user_choice = input(f"\nSelect a run number (1-{len(thread_ids)}) [default: 1]: ").strip()
            if not user_choice:
                selected_thread_id = thread_ids[0]
            else:
                try:
                    choice_idx = int(user_choice) - 1
                    if 0 <= choice_idx < len(thread_ids):
                        selected_thread_id = thread_ids[choice_idx]
                    else:
                        print("Invalid run number. Defaulting to most recent.")
                        selected_thread_id = thread_ids[0]
                except ValueError:
                    print("Invalid input. Defaulting to most recent.")
                    selected_thread_id = thread_ids[0]

        if not inspect_thread(
            db_target,
            selected_thread_id,
            saver=saver,
            show_code=args.show_code,
            show_plan=args.show_plan,
        ):
            print(f"Error: No checkpoint data found for thread ID '{selected_thread_id}'")
            sys.exit(1)
    finally:
        close_default_checkpointer()
        close_db_pools()


if __name__ == "__main__":
    main()
