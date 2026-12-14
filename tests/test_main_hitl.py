"""Tests for CLI HITL approval, feedback revision, and rejection in main.py."""

import json
from unittest.mock import MagicMock, patch
import pytest
from langgraph.checkpoint.memory import MemorySaver
from main import _load_cli_reference_memory, run_cli_hitl_loop
from src.web.storage import GcsArtifactStore


def test_cli_hitl_direct_approval():
    mock_app = MagicMock()
    mock_app.stream.return_value = [{"planner": {"analysis_plan": "Plan v1"}}]
    config = {"configurable": {"thread_id": "cli_direct"}}
    initial_state = {"user_directive": "Run ERP"}

    approved = run_cli_hitl_loop(mock_app, initial_state, config, input_fn=lambda _prompt: "")

    assert approved is True
    mock_app.stream.assert_called_once_with(initial_state, config=config)
    mock_app.update_state.assert_called_once_with(
        config, {"plan_approved": True, "planner_feedback": ""}
    )


def test_cli_hitl_revision_then_approval():
    mock_app = MagicMock()
    mock_app.stream.side_effect = [
        [{"planner": {"analysis_plan": "Plan v1"}}],
        [{"planner": {"analysis_plan": "Plan v2 (1Hz highpass)"}}],
    ]
    config = {"configurable": {"thread_id": "cli_revise"}}
    initial_state = {"user_directive": "Run ERP"}
    answers = iter(["Use 1Hz highpass", ""])

    approved = run_cli_hitl_loop(
        mock_app, initial_state, config, input_fn=lambda _prompt: next(answers)
    )

    assert approved is True
    assert mock_app.stream.call_count == 2
    assert mock_app.stream.call_args_list[0].args == (initial_state,)
    assert mock_app.stream.call_args_list[1].args == (None,)
    assert mock_app.update_state.call_args_list[0].args == (
        config,
        {"plan_approved": False, "planner_feedback": "Use 1Hz highpass"},
    )
    assert mock_app.update_state.call_args_list[1].args == (
        config,
        {"plan_approved": True, "planner_feedback": ""},
    )


def test_cli_hitl_rejection():
    for cmd in ("reject", "QUIT", "abort"):
        mock_app = MagicMock()
        mock_app.stream.return_value = [{"planner": {"analysis_plan": "Plan v1"}}]
        config = {"configurable": {"thread_id": f"cli_{cmd}"}}
        initial_state = {"user_directive": "Run ERP"}

        approved = run_cli_hitl_loop(
            mock_app, initial_state, config, input_fn=lambda _prompt: cmd
        )

        assert approved is False
        mock_app.update_state.assert_not_called()


@patch("src.graph.workflow.get_critic_agent")
@patch("src.graph.workflow.get_executor_agent")
@patch("src.graph.workflow.get_planner_agent")
def test_cli_hitl_with_compiled_workflow_executes_executor_and_critic(
    mock_get_planner, mock_get_executor, mock_get_critic
):
    from src.graph.workflow import build_workflow

    plan1 = MagicMock()
    plan1.content = (
        "Initial analysis plan with detailed EEG preprocessing steps exceeding one hundred characters "
        "cleanly for validation without triggering retries."
    )
    plan1.response_metadata = {}

    plan2 = MagicMock()
    plan2.content = (
        "Revised analysis plan incorporating 1Hz highpass filtering and detailed EEG steps exceeding "
        "one hundred characters cleanly for validation."
    )
    plan2.response_metadata = {}

    planner_agent = MagicMock()
    planner_agent.invoke.side_effect = [{"messages": [plan1]}, {"messages": [plan2]}]
    mock_get_planner.return_value = planner_agent

    tool_msg = MagicMock()
    tool_msg.type = "tool"
    tool_msg.content = '{"logs": "done", "images": ["img"], "error": false}'
    exec_agent = MagicMock()
    exec_agent.invoke.return_value = {"messages": [tool_msg]}
    mock_get_executor.return_value = exec_agent

    critic_agent = MagicMock(return_value="I APPROVE this analysis.")
    mock_get_critic.return_value = critic_agent

    app = build_workflow(checkpointer=MemorySaver())
    config = {"configurable": {"thread_id": "cli_e2e_test"}}
    initial_state = {
        "user_directive": "Analyze ERP",
        "data_path": "/mnt/data/sample.fif",
        "raw_metadata": "{}",
        "reference_run": None,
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
        "executed_code_blocks": [],
    }

    answers = iter(["Use 1Hz highpass", ""])
    approved = run_cli_hitl_loop(
        app, initial_state, config, input_fn=lambda _prompt: next(answers)
    )
    assert approved is True

    events = list(app.stream(None, config=config))
    node_names = [list(e.keys())[0] for e in events]
    assert "executor" in node_names
    assert "critic" in node_names
    exec_agent.invoke.assert_called_once()
    critic_agent.assert_called_once()


def test_load_cli_reference_memory_uses_artifact_store_and_blocks_traversal(tmp_path):
    from types import SimpleNamespace

    db_path = str(tmp_path / "runs.sqlite")
    from src.web.db import init_db, insert_run

    init_db(db_path)
    insert_run(
        db_path,
        "run_20261214_ref",
        "2026-12-14T16:20:00",
        "Baseline spectral",
        "completed",
        True,
        "/mnt/data/a.fif",
        name="baseline-gcs",
    )

    payload = json.dumps({"run_id": "run_20261214_ref", "analysis_plan": "PSD"})
    fake_blob = SimpleNamespace(
        exists=lambda: True,
        download_as_bytes=lambda: payload.encode("utf-8"),
        download_as_text=lambda encoding="utf-8": payload,
    )
    fake_bucket = SimpleNamespace(blob=lambda name: fake_blob if name == "output/run_20261214_ref/run_memory.json" else SimpleNamespace(exists=lambda: False))
    fake_client = SimpleNamespace(bucket=lambda _name: fake_bucket)
    gcs_store = GcsArtifactStore("cli-bucket", client=fake_client)

    resolved_id, loaded = _load_cli_reference_memory(db_path, "baseline-gcs", gcs_store)
    assert resolved_id == "run_20261214_ref"
    assert loaded["analysis_plan"] == "PSD"

    with pytest.raises(ValueError):
        _load_cli_reference_memory(db_path, "../escape", gcs_store)
