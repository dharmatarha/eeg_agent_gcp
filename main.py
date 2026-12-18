import os
import sys
import logging
import json
import uuid
from datetime import datetime
from dotenv import load_dotenv
from src.graph.workflow import build_workflow, close_default_checkpointer
from src.tools.metadata_extractor import metadata_extractor
from src.utils.logging_config import setup_logging
from src.utils.llm_output import parse_critic_verdict
from src.utils.path_resolver import scan_non_bids_directory, to_container_data_path
from src.web.db import (
    close_db_pools,
    get_default_db_target,
    init_db,
    insert_run,
    prune_intermediate_checkpoints,
    resolve_run_id,
)
from src.web.storage import (
    LocalArtifactStore,
    RunArtifactStore,
    _validate_run_id,
    clear_uploaded_plot_cache,
    get_artifact_store,
)

logger = logging.getLogger("eeg_agent.main")


def _load_cli_reference_memory(
    db_path: str,
    ref_input: str,
    artifact_store: RunArtifactStore,
) -> tuple[str, dict]:
    """Resolve `ref_input` (run ID or name) and load `run_memory.json` via `artifact_store`."""
    ref_run_id = resolve_run_id(db_path, ref_input) or ref_input
    ref_run_id = _validate_run_id(ref_run_id)
    if not artifact_store.exists(ref_run_id, "run_memory.json"):
        raise FileNotFoundError(
            f"Reference run memory file not found for run '{ref_run_id}'."
        )
    raw_text = artifact_store.read_text(ref_run_id, "run_memory.json")
    return ref_run_id, json.loads(raw_text)

def run_cli_hitl_loop(app, initial_state: dict, config: dict, input_fn=input) -> bool:
    """
    Execute the planning + HITL revision loop in CLI mode.

    Returns True when the user approves the plan (updating graph state with
    is_approved=True), or False if the user aborts/rejects execution.
    """
    is_first_planning = True
    while True:
        stream_input = initial_state if is_first_planning else None
        for event in app.stream(stream_input, config=config):
            for k, v in event.items():
                if k == "planner":
                    print("\n" + "=" * 40)
                    print("         PROPOSED ANALYSIS PLAN")
                    print("=" * 40)
                    print(v.get("analysis_plan", "No plan generated."))
                    print("=" * 40 + "\n")
        is_first_planning = False

        # State is now paused before 'approval_gate'
        print("[HITL] State execution paused.")
        print("Review the plan above.")
        action = input_fn(
            "Press ENTER to approve and execute, type feedback to revise the plan, or type 'reject' to abort: "
        ).strip()

        if action.lower() in {"reject", "abort", "q", "quit"}:
            logger.info("Run rejected by user.")
            print("Run rejected by user. Aborting execution.")
            return False

        if action:
            logger.info("User requested plan revisions. Routing back to Planner...")
            app.update_state(config, {"plan_approved": False, "planner_feedback": action})
            continue

        logger.info("Plan approved by user. Proceeding to Executor -> Critic...")
        app.update_state(config, {"plan_approved": True, "planner_feedback": ""})
        return True


def main():
    load_dotenv(override=True)
    setup_logging()
    
    print("=== EEG-ADK Multi-Agent System ===")
    
    # The Docker container only has access to the mapped 'data' directory (configured dynamically via EEG_DATA_DIR)
    data_dir = os.environ.get("EEG_DATA_DIR")
    if data_dir:
        data_dir = os.path.abspath(data_dir)
    else:
        data_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "data"))
    os.makedirs(data_dir, exist_ok=True)
    
    print(f"\nNote: The Docker Sandbox only has access to files inside:\n{data_dir}")
    print("Please ensure your EEG data is placed there.")
    rel_path = input("\nEnter the filename or folder path relative to the data directory (e.g., 'sample.fif' or 'bids_dataset'): ").strip()

    real_data_dir = os.path.realpath(data_dir)
    if not rel_path or os.path.isabs(rel_path):
        logger.error("Data path must be a relative path inside '%s'.", real_data_dir)
        sys.exit(1)

    data_path = os.path.realpath(os.path.abspath(os.path.join(real_data_dir, rel_path)))
    try:
        in_data_dir = os.path.commonpath([real_data_dir, data_path]) == real_data_dir
    except ValueError:
        in_data_dir = False

    if not in_data_dir:
        logger.error("Access denied: path '%s' escapes the allowed data directory.", rel_path)
        sys.exit(1)

    if not os.path.exists(data_path):
        logger.error("Path '%s' does not exist.", data_path)
        sys.exit(1)

    # We must pass the container-side path to the Planner so it writes correct code
    container_data_path = to_container_data_path(data_path, data_dir=real_data_dir)
        
    directive = input("Enter high-level analysis directive (or path to a text/md file): ").strip()
    expanded_path = os.path.abspath(os.path.expanduser(directive))
    if os.path.isfile(expanded_path):
        logger.info("Reading analysis directive from file: %s", expanded_path)
        try:
            with open(expanded_path, "r", encoding="utf-8") as f:
                directive = f.read().strip()
        except Exception as e:
            logger.error("Failed to read directive file: %s", e)
            sys.exit(1)
            
    run_name = input("\nEnter an optional name for this run (press ENTER to skip): ").strip() or None
    db_path = get_default_db_target(
        os.path.abspath(os.path.join(os.path.dirname(__file__), "logs", "checkpoints.sqlite"))
    )
    init_db(db_path)
    if run_name and resolve_run_id(db_path, run_name):
        print(f"Error: Run name '{run_name}' is already in use.")
        sys.exit(1)

    output_base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "output"))
    artifact_store = get_artifact_store(output_base_dir)

    ref_input = input("\nEnter a previous Run ID or Run Name to reference (optional, press ENTER to skip): ").strip()
    reference_run_memory = None
    initial_ref_id = None
    if ref_input:
        try:
            ref_run_id, reference_run_memory = _load_cli_reference_memory(
                db_path, ref_input, artifact_store
            )
            initial_ref_id = str((reference_run_memory or {}).get("thread_id") or ref_run_id).strip()
            logger.info("Loaded reference memory for run %s", ref_run_id)
            print(f"Successfully loaded memory from reference run: {ref_run_id}")
        except ValueError as e:
            logger.error("Access denied loading reference run '%s': %s", ref_input, e)
            print(f"Error: Invalid reference run '{ref_input}'.")
            sys.exit(1)
        except FileNotFoundError as e:
            logger.error("%s", e)
            print(str(e))
            sys.exit(1)
        except Exception as e:
            logger.error("Failed to load reference run memory: %s", e)
            print(f"Error loading reference run memory: {e}")
            sys.exit(1)
    
    is_bids = False
    if os.path.isdir(data_path):
        desc_exists = os.path.exists(os.path.join(data_path, "dataset_description.json"))
        has_sub_dirs = any(d.startswith("sub-") for d in os.listdir(data_path) if os.path.isdir(os.path.join(data_path, d)))
        if desc_exists or has_sub_dirs:
            is_bids = True

    if is_bids:
        logger.info("BIDS dataset directory detected at %s. Invoking bids_inspector...", data_path)
        from src.tools.bids_inspector import bids_inspector
        raw_metadata = bids_inspector.invoke({"bids_root": data_path})
    elif os.path.isdir(data_path):
        logger.info("Directory detected at %s. Scanning contents recursively...", data_path)
        raw_metadata = scan_non_bids_directory(
            data_path,
            container_data_path,
            extractor=metadata_extractor,
            data_dir=real_data_dir,
        )
    else:
        logger.info("Extracting metadata for %s...", data_path)
        raw_metadata = metadata_extractor.invoke({"file_path": data_path})
    
    initial_state = {
        "user_directive": directive,
        "data_path": container_data_path,
        "raw_metadata": raw_metadata,
        "reference_run": reference_run_memory,
        "reuse_mode": "adapt_to_dataset",
        "analysis_plan": "",
        "execution_logs": [],
        "generated_plots": [],
        "error_count": 0,
        "retry_count": 0,
        "critic_feedback": "",
        "is_approved": False,
        "plan_approved": False,
        "planner_feedback": "",
        "rag_history": [],
        "executed_code_blocks": []
    }
    
    logger.info("Building Orchestration Graph...")
    app = build_workflow()
    entered_phase_3 = False
    thread_id = None
    final_recorded = False
    try:
        run_timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        run_uuid = str(uuid.uuid4())[:8]
        thread_id = f"run_{run_timestamp}_{run_uuid}"
        config = {"configurable": {"thread_id": thread_id}}
        logger.info("Initialized session with unique Thread ID: %s", thread_id)
        print(f"\nInitialized session with unique Thread ID: {thread_id}")
        print(f"To inspect the session history later: python scripts/inspect_run.py -t {thread_id}\n")

        logger.info("Invoking Planner Agent...")
        approved = run_cli_hitl_loop(app, initial_state, config)
        if not approved:
            insert_run(
                db_path=db_path,
                run_id=thread_id,
                timestamp=datetime.now().isoformat(),
                directive=directive,
                status="failed",
                is_approved=False,
                data_path=container_data_path,
                name=run_name,
                failure_reason="plan_rejected",
                reference_run_id=initial_ref_id,
                reference_run_ids=[initial_ref_id] if initial_ref_id else None,
            )
            final_recorded = True
            return

        if isinstance(artifact_store, LocalArtifactStore):
            os.makedirs(os.path.join(output_base_dir, thread_id), exist_ok=True)
        from src import config as app_config
        if not app_config.is_testing:
            try:
                from src.tools.jupyter_exec import reset_run_kernel
                reset_run_kernel()
            except Exception as e:
                logger.debug("Skipping CLI sandbox kernel reset: %s", e)
        entered_phase_3 = True
        logger.info("Resuming execution (Executor -> Critic)...")

        final_state = None
        for event in app.stream(None, config=config):
            for k, v in event.items():
                if k == "executor":
                    print("\n" + "="*40)
                    print("         EXECUTOR ACTION")
                    print("="*40)
                    code_blocks = v.get("executed_code_blocks", [])
                    plots = v.get("generated_plots", [])

                    print(f"Executed {len(code_blocks)} code block(s) in sandbox.")
                    for idx, block in enumerate(code_blocks):
                        status = "❌ Failed" if block.get("error", False) else "✅ Succeeded"
                        print(f"\n--- Code Block {idx + 1} ({status}) ---")
                        print(block.get("code", "").strip())
                        if block.get("error", False):
                            print(f"\nError logs:\n{block.get('logs', '').strip()}")
                    print(f"\nGenerated {len(plots)} plot(s).")
                    print("="*40 + "\n")

                elif k == "critic":
                    print("\n" + "="*40)
                    print("         CRITIC REVIEW")
                    print("="*40)
                    feedback = v.get("critic_feedback", "")
                    is_approved = parse_critic_verdict(feedback)
                    verdict = "✅ APPROVED" if is_approved else "❌ REJECTED"
                    print(f"Verdict: {verdict}")
                    print(f"\nFeedback:\n{feedback}")
                    print("="*40 + "\n")

            final_state = event

        print("\n=== Workflow Completed ===")

        from src.web.finalize import finalize_run
        result = finalize_run(
            app,
            config,
            thread_id,
            directive,
            output_base_dir=output_base_dir,
            run_name=run_name,
            artifact_store=artifact_store,
        )

        final_state_values = app.get_state(config).values
        final_ref_id = result.get("reference_run_id") or initial_ref_id
        final_ref_ids = result.get("reference_run_ids") or ([initial_ref_id] if initial_ref_id else None)
        insert_run(
            db_path=db_path,
            run_id=thread_id,
            timestamp=datetime.now().isoformat(),
            directive=directive,
            status="completed",
            is_approved=final_state_values.get("is_approved"),
            data_path=container_data_path,
            name=run_name,
            summary=result.get("summary"),
            reference_run_id=final_ref_id,
            reference_run_ids=final_ref_ids,
        )
        final_recorded = True
        prune_intermediate_checkpoints(db_path, thread_id)

        logger.info("All output artifacts saved to %s", result["output_dir"])
        print(f"Output saved to: {result['output_dir']}")
        if result["pipeline_path"]:
            print(f"  Pipeline script: {result['pipeline_path']}")
        print(f"  Report: {result['report_path']}")
        print(f"  Plots: {len(result['plot_files'])} saved")
        print(f"  Run memory: {result['memory_path']}")
    except Exception as e:
        if thread_id and not final_recorded:
            try:
                insert_run(
                    db_path=db_path,
                    run_id=thread_id,
                    timestamp=datetime.now().isoformat(),
                    directive=directive,
                    status="failed",
                    is_approved=None,
                    data_path=container_data_path,
                    name=run_name,
                    failure_reason=f"error: {e}",
                    reference_run_id=initial_ref_id,
                    reference_run_ids=[initial_ref_id] if initial_ref_id else None,
                )
            except Exception:
                pass
        raise
    finally:
        if thread_id:
            clear_uploaded_plot_cache(thread_id)
        if entered_phase_3:
            from src import config as app_config
            if not app_config.is_testing:
                try:
                    from src.tools.jupyter_exec import delete_kernel
                    delete_kernel()
                except Exception as e:
                    logger.debug("Skipping CLI sandbox kernel cleanup: %s", e)
        close_default_checkpointer()
        close_db_pools()

if __name__ == "__main__":
    main()
