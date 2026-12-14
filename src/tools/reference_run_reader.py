import os
import json
import logging
from langchain_core.tools import tool
from src.web.db import get_default_db_target, is_postgres_target, resolve_run_id
from src.web.storage import get_artifact_store, is_gcs_output_enabled

logger = logging.getLogger("eeg_agent.tools.reference_run_reader")

@tool
def read_reference_run_file(filename: str, reference_thread_id: str) -> str:
    """
    Read the contents of a text file from a previous reference run's output directory.
    Supported files are: 'run_memory.json', 'analysis_pipeline.py', and 'final_report.md'.
    
    Parameters:
      - filename (str): The name of the file to read (e.g., 'analysis_pipeline.py', 'final_report.md', or 'run_memory.json').
      - reference_thread_id (str): The unique thread ID (e.g., 'run_YYYYMMDD_HHMMSS_uuid') or custom run name of the reference run.
    """
    logger.info("Reading file %s from reference run %s", filename, reference_thread_id)
    if filename not in ["run_memory.json", "analysis_pipeline.py", "final_report.md"]:
        return json.dumps({"error": f"Unsupported file name: {filename}. Only 'run_memory.json', 'analysis_pipeline.py', and 'final_report.md' are supported."})
        
    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    db_target = get_default_db_target(os.path.join(project_root, "logs", "checkpoints.sqlite"))
    resolved_id = reference_thread_id
    try:
        if is_postgres_target(db_target) or os.path.exists(db_target):
            resolved_id = resolve_run_id(db_target, reference_thread_id) or reference_thread_id
    except Exception as e:
        logger.debug("Could not resolve reference run identifier '%s': %s", reference_thread_id, e)

    if is_gcs_output_enabled():
        store = get_artifact_store()
        try:
            if not store.exists(resolved_id, filename):
                return json.dumps({"error": f"File not found: {filename} in reference run {reference_thread_id}"})
            content = store.read_text(resolved_id, filename)
            return json.dumps({
                "filename": filename,
                "reference_thread_id": resolved_id,
                "content": content,
            }, indent=2)
        except ValueError:
            return json.dumps({"error": "Access denied: Path is outside the output directory."})
        except FileNotFoundError:
            return json.dumps({"error": f"File not found: {filename} in reference run {reference_thread_id}"})
        except Exception as e:
            logger.error("Failed to read reference run file from GCS: %s", e)
            return json.dumps({"error": f"Failed to read file: {e}"})

    output_dir = os.path.realpath(os.path.abspath(os.path.join(project_root, "output")))
    file_path = os.path.realpath(os.path.abspath(os.path.join(output_dir, resolved_id, filename)))
    
    # Security check: ensure resolved path stays strictly inside the output directory
    try:
        contained = os.path.commonpath([output_dir, file_path]) == output_dir and file_path != output_dir
    except ValueError:
        contained = False
    if not contained:
        return json.dumps({"error": "Access denied: Path is outside the output directory."})
        
    if not os.path.exists(file_path):
        return json.dumps({"error": f"File not found: {filename} in reference run {reference_thread_id}"})
        
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
        return json.dumps({
            "filename": filename,
            "reference_thread_id": resolved_id,
            "content": content
        }, indent=2)
    except Exception as e:
        logger.error("Failed to read reference run file: %s", e)
        return json.dumps({"error": f"Failed to read file: {e}"})
