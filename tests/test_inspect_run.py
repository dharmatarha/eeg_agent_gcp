"""Tests for scripts/inspect_run.py supporting both SQLite and PostgreSQL targets."""

from contextlib import contextmanager
import sqlite3
from unittest.mock import MagicMock, patch

from langgraph.checkpoint.sqlite import SqliteSaver

import scripts.inspect_run as inspect_mod
from src.web.db import init_db, insert_run


def test_inspect_run_sqlite_list_and_inspect(tmp_path, capsys):
    db_path = str(tmp_path / "checkpoints.sqlite")
    init_db(db_path)
    insert_run(
        db_path,
        "run_20261214_120000_abcd1234",
        "2026-12-14T12:00:00",
        "Compute alpha power",
        "completed",
        True,
        "/mnt/data/sample.fif",
        name="alpha-run",
        summary="Alpha PSD succeeded.",
        created_by="alice@lab.org",
        is_template=True,
        reference_run_id="run_parent_1",
    )

    conn = sqlite3.connect(db_path)
    saver = SqliteSaver(conn)
    saver.setup()
    saver.put(
        {"configurable": {"thread_id": "run_20261214_120000_abcd1234", "checkpoint_ns": ""}},
        {
            "v": 1,
            "id": "cp_1",
            "ts": "2026-12-14T12:00:01+00:00",
            "channel_values": {
                "user_directive": "Compute alpha power",
                "data_path": "/mnt/data/sample.fif",
                "raw_metadata": "{}",
                "analysis_plan": "1. Load\n2. Compute PSD",
                "executed_code_blocks": [{"code": "print('ok')", "logs": "ok", "error": False}],
                "generated_plots": ["artifact:plot_1.png"],
                "critic_feedback": "APPROVED",
                "is_approved": True,
                "error_count": 0,
                "retry_count": 0,
            },
            "channel_versions": {},
            "versions_seen": {},
            "pending_sends": [],
        },
        {},
        {},
    )
    conn.close()

    threads = inspect_mod.list_checkpoint_threads(db_path)
    assert threads == ["run_20261214_120000_abcd1234"]

    found = inspect_mod.inspect_thread(
        db_path,
        "run_20261214_120000_abcd1234",
        show_code=True,
        show_plan=True,
    )
    assert found is True
    out = capsys.readouterr().out
    assert "alpha-run" in out
    assert "alice@lab.org" in out
    assert "TEMPLATE: Yes" in out
    assert "run_parent_1" in out
    assert "Compute alpha power" in out
    assert "APPROVED" in out

    from src.graph.workflow import close_default_checkpointer

    close_default_checkpointer(db_path)


def test_inspect_run_postgresql_mode(capsys):
    pg_dsn = "postgresql://eeg:secret@127.0.0.1:5432/eeg_agent"

    class _FakeConn:
        def execute(self, sql, params=None):
            res = MagicMock()
            if "SELECT DISTINCT thread_id" in sql:
                res.fetchall.return_value = [("run_pg_2",), ("run_pg_1",)]
            return res

    @contextmanager
    def _fake_conn(_target):
        yield _FakeConn()

    fake_saver = MagicMock()
    fake_saver.get.return_value = {
        "channel_values": {
            "user_directive": "Postgres ERP check",
            "data_path": "/mnt/data/erp.fif",
            "raw_metadata": "{}",
            "analysis_plan": "ERP plan",
            "executed_code_blocks": [],
            "generated_plots": [],
            "critic_feedback": "APPROVED",
            "is_approved": True,
            "error_count": 0,
            "retry_count": 0,
        }
    }

    with patch.object(inspect_mod, "_db_connection", _fake_conn), \
         patch.object(inspect_mod, "_table_exists", return_value=True), \
         patch.object(inspect_mod, "get_default_checkpointer", return_value=fake_saver), \
         patch.object(
             inspect_mod,
             "get_run_by_id",
             return_value={"name": "pg-erp", "created_by": "bob@lab.org", "summary": "PG ok"},
         ):
        threads = inspect_mod.list_checkpoint_threads(pg_dsn)
        assert threads == ["run_pg_2", "run_pg_1"]
        assert inspect_mod.inspect_thread(pg_dsn, "run_pg_2") is True

    out = capsys.readouterr().out
    assert "pg-erp" in out
    assert "bob@lab.org" in out
    assert "Postgres ERP check" in out
