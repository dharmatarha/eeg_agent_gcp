from contextlib import contextmanager
import json
import logging
import os
import sqlite3
import threading
from typing import Optional, List, Dict, Any

logger = logging.getLogger("eeg_agent.web.db")

_PG_POOL_LOCK = threading.Lock()
_PG_POOLS: dict[str, Any] = {}


def is_postgres_target(db_path: Optional[str]) -> bool:
    """Return True if `db_path` is a PostgreSQL connection URI."""
    return isinstance(db_path, str) and db_path.strip().lower().startswith(
        ("postgresql://", "postgres://")
    )


def get_default_db_target(sqlite_fallback: Optional[str] = None) -> str:
    """Return `DATABASE_URL` when configured, else `sqlite_fallback` or default SQLite path."""
    env_db = os.environ.get("DATABASE_URL", "").strip()
    if env_db:
        return env_db
    if sqlite_fallback:
        return sqlite_fallback
    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    return os.path.join(project_root, "logs", "checkpoints.sqlite")


def _ph(is_pg: bool) -> str:
    """Return SQL parameter placeholder for Postgres (`%s`) or SQLite (`?`)."""
    return "%s" if is_pg else "?"


def is_integrity_error(exc: Exception) -> bool:
    """Return True for SQLite IntegrityError or Postgres UniqueViolation / IntegrityError."""
    if isinstance(exc, sqlite3.IntegrityError):
        return True
    try:
        from psycopg import errors as pg_errors

        if isinstance(exc, pg_errors.IntegrityError):
            return True
    except ImportError:
        pass
    return type(exc).__name__ in {"UniqueViolation", "IntegrityError"}


_is_integrity_error = is_integrity_error


def _is_db_error(exc: Exception) -> bool:
    """Return True for recoverable SQLite or psycopg database/operational errors."""
    if isinstance(exc, sqlite3.Error):
        return True
    try:
        import psycopg

        if isinstance(exc, psycopg.Error):
            return True
    except ImportError:
        pass
    return False


def _get_pg_pool(dsn: str):
    """Return a cached psycopg_pool.ConnectionPool for `dsn`."""
    clean_dsn = dsn.strip()
    with _PG_POOL_LOCK:
        pool = _PG_POOLS.get(clean_dsn)
        if pool is not None:
            return pool

        from psycopg_pool import ConnectionPool

        pool = ConnectionPool(
            conninfo=clean_dsn,
            min_size=1,
            max_size=4,
            kwargs={"prepare_threshold": 0},
            check=ConnectionPool.check_connection,
            open=True,
        )
        _PG_POOLS[clean_dsn] = pool
        return pool


def close_db_pools(db_path: Optional[str] = None) -> None:
    """Close cached PostgreSQL connection pool(s)."""
    with _PG_POOL_LOCK:
        if db_path is not None:
            pool = _PG_POOLS.pop(db_path.strip(), None)
            if pool is not None:
                try:
                    pool.close()
                except Exception:
                    pass
            return

        for pool in list(_PG_POOLS.values()):
            try:
                pool.close()
            except Exception:
                pass
        _PG_POOLS.clear()


def _get_connection(db_path: str) -> sqlite3.Connection:
    """Return a SQLite database connection with busy_timeout configured."""
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


@contextmanager
def _db_connection(db_path: str):
    """Open a SQLite or PostgreSQL connection, commit/rollback transaction, and close/return it."""
    if is_postgres_target(db_path):
        pool = _get_pg_pool(db_path)
        with pool.connection() as conn:
            with conn.transaction():
                yield conn
        return

    conn = _get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _reclaim_sqlite_space(db_path: str, allow_full_vacuum: bool = False) -> None:
    """Reclaim freed SQLite pages using incremental vacuum (or full VACUUM when needed)."""
    if is_postgres_target(db_path) or not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        mode_row = conn.execute("PRAGMA auto_vacuum").fetchone()
        mode = mode_row[0] if mode_row else 0
        if allow_full_vacuum:
            if mode != 2:
                conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
            conn.execute("VACUUM")
        elif mode == 2:
            conn.execute("PRAGMA incremental_vacuum")
    except sqlite3.OperationalError as e:
        logger.debug("Skipped SQLite space reclamation on %s: %s", db_path, e)
    finally:
        if conn is not None:
            conn.close()


def _normalize_name(name: Optional[str]) -> Optional[str]:
    """Strip whitespace from a run name and normalize empty strings to None."""
    if name is None:
        return None
    cleaned = name.strip()
    return cleaned if cleaned else None


def _normalize_reference_ids(
    reference_run_id: Optional[str] = None,
    reference_run_ids: Optional[List[str]] = None,
) -> tuple[Optional[str], List[str]]:
    """Canonicalize reference run IDs into (primary_id, ordered_unique_list)."""
    ordered: List[str] = []
    seen = set()
    for item in [reference_run_id, *(reference_run_ids or [])]:
        cleaned = _normalize_name(item)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    primary = ordered[0] if ordered else None
    return primary, ordered


def _parse_reference_ids(primary: Optional[str], raw_json: Optional[str]) -> List[str]:
    """Decode serialized `reference_run_ids` JSON while guaranteeing primary inclusion."""
    parsed: List[str] = []
    if raw_json:
        try:
            data = json.loads(raw_json)
            if isinstance(data, list):
                parsed = [str(x).strip() for x in data if str(x).strip()]
        except Exception:
            parsed = []
    _, ordered = _normalize_reference_ids(primary, parsed)
    return ordered


def _row_to_run_dict(row: tuple) -> Dict[str, Any]:
    """Convert a runs_index SELECT row into a dictionary."""
    approved_val = row[4]
    is_approved = None
    if approved_val is not None:
        is_approved = True if approved_val == 1 else False

    ref_id = row[10] if len(row) > 10 else None
    raw_ref_ids = row[11] if len(row) > 11 else None
    is_template_val = row[12] if len(row) > 12 else 0
    study_tag = row[13] if len(row) > 13 else None
    norm_primary, norm_list = _normalize_reference_ids(
        ref_id, _parse_reference_ids(ref_id, raw_ref_ids)
    )

    return {
        "run_id": row[0],
        "timestamp": row[1],
        "directive": row[2],
        "status": row[3],
        "is_approved": is_approved,
        "data_path": row[5],
        "name": row[6] if len(row) > 6 else None,
        "summary": row[7] if len(row) > 7 else None,
        "failure_reason": row[8] if len(row) > 8 else None,
        "created_by": row[9] if len(row) > 9 else None,
        "reference_run_id": norm_primary,
        "reference_run_ids": norm_list,
        "is_template": bool(is_template_val),
        "study_tag": study_tag,
    }


def _table_exists(conn, table_name: str, is_pg: bool) -> bool:
    """Return True if `table_name` exists in the target database."""
    if is_pg:
        row = conn.execute("SELECT to_regclass(%s)", (table_name,)).fetchone()
        return bool(row and row[0] is not None)
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def init_db(db_path: str) -> None:
    """Initialize the runs index database, run schema migrations, and create indexes."""
    is_pg = is_postgres_target(db_path)
    if not is_pg:
        db_dir = os.path.dirname(os.path.abspath(db_path))
        os.makedirs(db_dir, exist_ok=True)

    with _db_connection(db_path) as conn:
        if not is_pg:
            try:
                conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
                conn.execute("PRAGMA journal_mode = WAL")
            except sqlite3.OperationalError:
                pass

        conn.execute("""
            CREATE TABLE IF NOT EXISTS runs_index (
                run_id TEXT PRIMARY KEY,
                timestamp TEXT NOT NULL,
                directive TEXT NOT NULL,
                status TEXT NOT NULL,
                is_approved INTEGER,
                data_path TEXT NOT NULL,
                name TEXT,
                summary TEXT,
                failure_reason TEXT,
                created_by TEXT,
                reference_run_id TEXT,
                reference_run_ids TEXT,
                is_template INTEGER NOT NULL DEFAULT 0,
                study_tag TEXT
            )
        """)

        if is_pg:
            for col in (
                "name",
                "summary",
                "failure_reason",
                "created_by",
                "reference_run_id",
                "reference_run_ids",
                "study_tag",
            ):
                conn.execute(f"ALTER TABLE runs_index ADD COLUMN IF NOT EXISTS {col} TEXT")
            conn.execute(
                "ALTER TABLE runs_index ADD COLUMN IF NOT EXISTS is_template INTEGER NOT NULL DEFAULT 0"
            )
        else:
            existing_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(runs_index)").fetchall()
            }
            for col in (
                "name",
                "summary",
                "failure_reason",
                "created_by",
                "reference_run_id",
                "reference_run_ids",
                "study_tag",
            ):
                if col not in existing_cols:
                    conn.execute(f"ALTER TABLE runs_index ADD COLUMN {col} TEXT")
            if "is_template" not in existing_cols:
                conn.execute(
                    "ALTER TABLE runs_index ADD COLUMN is_template INTEGER NOT NULL DEFAULT 0"
                )

        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_name_unique
            ON runs_index(lower(name))
            WHERE name IS NOT NULL AND name != ''
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_runs_index_study_tag
            ON runs_index(study_tag)
            """
        )
        logger.info("Database schema initialized (%s).", "postgresql" if is_pg else db_path)


def insert_run(
    db_path: str,
    run_id: str,
    timestamp: str,
    directive: str,
    status: str,
    is_approved: Optional[bool],
    data_path: str,
    name: Optional[str] = None,
    summary: Optional[str] = None,
    failure_reason: Optional[str] = None,
    created_by: Optional[str] = None,
    reference_run_id: Optional[str] = None,
    reference_run_ids: Optional[List[str]] = None,
    is_template: bool = False,
    study_tag: Optional[str] = None,
) -> None:
    """Insert or update a run record into `runs_index`."""
    is_pg = is_postgres_target(db_path)
    ph = _ph(is_pg)
    approved_val = None
    if is_approved is not None:
        approved_val = 1 if is_approved else 0
    clean_name = _normalize_name(name)
    clean_creator = _normalize_name(created_by)
    clean_study_tag = _normalize_name(study_tag)
    primary_ref, ref_list = _normalize_reference_ids(reference_run_id, reference_run_ids)
    ref_ids_json = json.dumps(ref_list) if ref_list else None
    template_val = 1 if is_template else 0

    values = (
        run_id,
        timestamp,
        directive,
        status,
        approved_val,
        data_path,
        clean_name,
        summary,
        failure_reason,
        clean_creator,
        primary_ref,
        ref_ids_json,
        template_val,
        clean_study_tag,
    )

    with _db_connection(db_path) as conn:
        placeholders = ", ".join([ph] * 14)
        conn.execute(
            f"""
            INSERT INTO runs_index
            (run_id, timestamp, directive, status, is_approved, data_path, name, summary, failure_reason, created_by, reference_run_id, reference_run_ids, is_template, study_tag)
            VALUES ({placeholders})
            ON CONFLICT (run_id) DO UPDATE SET
                timestamp = EXCLUDED.timestamp,
                directive = EXCLUDED.directive,
                status = EXCLUDED.status,
                is_approved = EXCLUDED.is_approved,
                data_path = EXCLUDED.data_path,
                name = EXCLUDED.name,
                summary = EXCLUDED.summary,
                failure_reason = EXCLUDED.failure_reason,
                created_by = EXCLUDED.created_by,
                reference_run_id = EXCLUDED.reference_run_id,
                reference_run_ids = EXCLUDED.reference_run_ids,
                is_template = EXCLUDED.is_template,
                study_tag = EXCLUDED.study_tag
            """,
            values,
        )
        logger.info("Inserted/updated run %s into index with status: %s", run_id, status)


def update_run_status(
    db_path: str,
    run_id: str,
    status: str,
    is_approved: Optional[bool] = None,
    failure_reason: Optional[str] = None,
) -> None:
    """Update status and optionally is_approved / failure_reason for a run."""
    ph = _ph(is_postgres_target(db_path))
    assignments = [f"status = {ph}"]
    params: List[Any] = [status]
    if is_approved is not None:
        assignments.append(f"is_approved = {ph}")
        params.append(1 if is_approved else 0)
    if failure_reason is not None:
        assignments.append(f"failure_reason = {ph}")
        params.append(failure_reason)
    params.append(run_id)

    with _db_connection(db_path) as conn:
        conn.execute(
            f"UPDATE runs_index SET {', '.join(assignments)} WHERE run_id = {ph}",
            params,
        )
        logger.info("Updated run %s status to: %s", run_id, status)


def resolve_run_id(db_path: str, identifier: str) -> Optional[str]:
    """Resolve either an exact run_id or a case-insensitive run name to a run_id."""
    ident = (identifier or "").strip()
    if not ident:
        return None
    ph = _ph(is_postgres_target(db_path))
    try:
        with _db_connection(db_path) as conn:
            row = conn.execute(
                f"SELECT run_id FROM runs_index WHERE run_id = {ph}",
                (ident,),
            ).fetchone()
            if row:
                return row[0]
            row = conn.execute(
                f"SELECT run_id FROM runs_index WHERE lower(name) = lower({ph}) AND name IS NOT NULL AND name != ''",
                (ident,),
            ).fetchone()
            return row[0] if row else None
    except Exception as e:
        if not _is_db_error(e):
            raise
        logger.error("Failed to resolve run identifier '%s': %s", ident, e)
        return None


def update_run_name(db_path: str, run_id: str, name: Optional[str]) -> bool:
    """Update a run's human-readable name. Raises ValueError if name is already in use."""
    clean_name = _normalize_name(name)
    ph = _ph(is_postgres_target(db_path))
    try:
        with _db_connection(db_path) as conn:
            cursor = conn.execute(
                f"UPDATE runs_index SET name = {ph} WHERE run_id = {ph}",
                (clean_name, run_id),
            )
            return (cursor.rowcount or 0) > 0
    except Exception as e:
        if _is_integrity_error(e):
            raise ValueError(f"Run name '{clean_name}' already exists.") from e
        raise


def update_run_summary(db_path: str, run_id: str, summary: Optional[str]) -> bool:
    """Update a run's short summary in runs_index."""
    ph = _ph(is_postgres_target(db_path))
    with _db_connection(db_path) as conn:
        cursor = conn.execute(
            f"UPDATE runs_index SET summary = {ph} WHERE run_id = {ph}",
            (summary, run_id),
        )
        return (cursor.rowcount or 0) > 0


def update_run_template(db_path: str, run_id: str, is_template: bool) -> bool:
    """Pin or unpin a run as a reusable protocol template in `runs_index`."""
    ph = _ph(is_postgres_target(db_path))
    with _db_connection(db_path) as conn:
        cursor = conn.execute(
            f"UPDATE runs_index SET is_template = {ph} WHERE run_id = {ph}",
            (1 if is_template else 0, run_id),
        )
        return (cursor.rowcount or 0) > 0


def update_run_study_tag(db_path: str, run_id: str, study_tag: Optional[str]) -> bool:
    """Update a run's optional `study_tag` in `runs_index`."""
    clean_tag = _normalize_name(study_tag)
    ph = _ph(is_postgres_target(db_path))
    with _db_connection(db_path) as conn:
        cursor = conn.execute(
            f"UPDATE runs_index SET study_tag = {ph} WHERE run_id = {ph}",
            (clean_tag, run_id),
        )
        return (cursor.rowcount or 0) > 0


def update_run_reference_lineage(
    db_path: str,
    run_id: str,
    reference_run_id: Optional[str] = None,
    reference_run_ids: Optional[List[str]] = None,
) -> bool:
    """Persist resolved parent reference run IDs on `runs_index` for lineage tracking."""
    ph = _ph(is_postgres_target(db_path))
    primary_ref, ref_list = _normalize_reference_ids(reference_run_id, reference_run_ids)
    ref_ids_json = json.dumps(ref_list) if ref_list else None
    with _db_connection(db_path) as conn:
        cursor = conn.execute(
            f"UPDATE runs_index SET reference_run_id = {ph}, reference_run_ids = {ph} WHERE run_id = {ph}",
            (primary_ref, ref_ids_json, run_id),
        )
        return (cursor.rowcount or 0) > 0


def search_runs(
    db_path: str,
    q: Optional[str] = None,
    status: Optional[str] = None,
    approved_only: bool = False,
    created_by: Optional[str] = None,
    templates_only: bool = False,
    study_tag: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Query runs_index with optional multi-token search and status/approval/creator/template/study_tag filters."""
    ph = _ph(is_postgres_target(db_path))
    clauses: List[str] = []
    params: List[Any] = []

    if q and q.strip():
        for token in q.strip().lower().split():
            like_val = f"%{token}%"
            clauses.append(
                "("
                f"lower(run_id) LIKE {ph} OR "
                f"lower(COALESCE(name, '')) LIKE {ph} OR "
                f"lower(directive) LIKE {ph} OR "
                f"lower(COALESCE(summary, '')) LIKE {ph} OR "
                f"lower(data_path) LIKE {ph} OR "
                f"lower(COALESCE(created_by, '')) LIKE {ph} OR "
                f"lower(COALESCE(study_tag, '')) LIKE {ph}"
                ")"
            )
            params.extend([like_val] * 7)

    if status and status.strip():
        clauses.append(f"status = {ph}")
        params.append(status.strip())

    if approved_only:
        clauses.append("is_approved = 1")

    if created_by and created_by.strip():
        clauses.append(f"lower(COALESCE(created_by, '')) = lower({ph})")
        params.append(created_by.strip())

    if templates_only:
        clauses.append("is_template = 1")

    if study_tag and study_tag.strip():
        clauses.append(f"lower(COALESCE(study_tag, '')) = lower({ph})")
        params.append(study_tag.strip())

    sql = (
        "SELECT run_id, timestamp, directive, status, is_approved, data_path, name, summary, "
        "failure_reason, created_by, reference_run_id, reference_run_ids, is_template, study_tag "
        "FROM runs_index"
    )
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY timestamp DESC"

    runs: List[Dict[str, Any]] = []
    try:
        with _db_connection(db_path) as conn:
            cursor = conn.execute(sql, params)
            for row in cursor.fetchall():
                runs.append(_row_to_run_dict(row))
    except Exception as e:
        if not _is_db_error(e):
            raise
        logger.error("Failed to search runs_index: %s", e)
    return runs


def list_runs(db_path: str) -> List[Dict[str, Any]]:
    """Retrieve all runs from the database sorted by timestamp descending."""
    return search_runs(db_path)


def get_run_by_id(db_path: str, run_id: str) -> Optional[Dict[str, Any]]:
    """Retrieve a single run record by its ID, or None if not found."""
    ph = _ph(is_postgres_target(db_path))
    try:
        with _db_connection(db_path) as conn:
            cursor = conn.execute(
                "SELECT run_id, timestamp, directive, status, is_approved, data_path, name, summary, "
                "failure_reason, created_by, reference_run_id, reference_run_ids, is_template, study_tag "
                f"FROM runs_index WHERE run_id = {ph}",
                (run_id,),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            return _row_to_run_dict(row)
    except Exception as e:
        if not _is_db_error(e):
            raise
        logger.error("Failed to query run %s: %s", run_id, e)
        return None


def delete_run(db_path: str, run_id: str) -> bool:
    """Delete a run from runs_index, clean up checkpoint rows, and reclaim SQLite space."""
    is_pg = is_postgres_target(db_path)
    ph = _ph(is_pg)
    deleted_any_checkpoints = False
    tables = (
        ("checkpoints", "checkpoint_blobs", "checkpoint_writes")
        if is_pg
        else ("checkpoints", "writes")
    )
    with _db_connection(db_path) as conn:
        cursor = conn.execute(f"DELETE FROM runs_index WHERE run_id = {ph}", (run_id,))
        deleted = (cursor.rowcount or 0) > 0
        for table in tables:
            if _table_exists(conn, table, is_pg):
                res = conn.execute(f"DELETE FROM {table} WHERE thread_id = {ph}", (run_id,))
                if (res.rowcount or 0) > 0:
                    deleted_any_checkpoints = True
    if (deleted or deleted_any_checkpoints) and not is_pg:
        _reclaim_sqlite_space(db_path, allow_full_vacuum=True)
    if deleted:
        logger.info("Deleted run %s from database index.", run_id)
    return deleted


def _prune_run_checkpoints(conn, run_id: str, is_pg: bool) -> int:
    """Prune intermediate checkpoints/writes (and unreferenced Postgres blobs) for a single run."""
    ph = _ph(is_pg)
    writes_table = "checkpoint_writes" if is_pg else "writes"
    order_col = "checkpoint_id" if is_pg else "rowid"
    pruned = 0

    latest = None
    if is_pg:
        latest = conn.execute(
            "SELECT checkpoint_id FROM checkpoints WHERE thread_id = %s AND checkpoint_ns = '' ORDER BY checkpoint_id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
    if not latest:
        latest = conn.execute(
            f"SELECT checkpoint_id FROM checkpoints WHERE thread_id = {ph} ORDER BY {order_col} DESC LIMIT 1",
            (run_id,),
        ).fetchone()
    if not latest:
        return 0

    keep_id = latest[0]
    for table in ("checkpoints", writes_table):
        if _table_exists(conn, table, is_pg):
            res = conn.execute(
                f"DELETE FROM {table} WHERE thread_id = {ph} AND checkpoint_id != {ph}",
                (run_id, keep_id),
            )
            pruned += res.rowcount or 0

    if is_pg and _table_exists(conn, "checkpoint_blobs", True):
        res = conn.execute(
            """
            DELETE FROM checkpoint_blobs cb
            WHERE cb.thread_id = %s
              AND NOT EXISTS (
                SELECT 1
                FROM checkpoints c,
                     LATERAL jsonb_each_text(
                       CASE
                         WHEN jsonb_typeof(c.checkpoint->'channel_versions') = 'object'
                         THEN c.checkpoint->'channel_versions'
                         ELSE '{}'::jsonb
                       END
                     ) AS cv(channel, version)
                WHERE c.thread_id = cb.thread_id
                  AND c.checkpoint_ns = cb.checkpoint_ns
                  AND cv.channel = cb.channel
                  AND cv.version = cb.version
              )
            """,
            (run_id,),
        )
        pruned += res.rowcount or 0

    return pruned


def prune_intermediate_checkpoints(db_path: str, run_id: str) -> int:
    """
    Prune intermediate LangGraph checkpoint/write rows for a completed run,
    keeping only the latest checkpoint needed for state hydration.
    """
    is_pg = is_postgres_target(db_path)
    if not is_pg and not os.path.exists(db_path):
        return 0
    pruned = 0
    try:
        with _db_connection(db_path) as conn:
            if not _table_exists(conn, "checkpoints", is_pg):
                return 0
            pruned = _prune_run_checkpoints(conn, run_id, is_pg)
    except Exception as e:
        if not _is_db_error(e):
            raise
        return 0

    if pruned > 0:
        if not is_pg:
            _reclaim_sqlite_space(db_path, allow_full_vacuum=False)
        logger.info("Pruned %d intermediate checkpoint/write rows for run %s.", pruned, run_id)
    return pruned


def prune_all_stale_checkpoints(db_path: str) -> int:
    """
    Remove orphaned checkpoints/writes whose thread_id is no longer in runs_index,
    prune intermediate checkpoints for all terminal runs, and reclaim SQLite space.
    """
    is_pg = is_postgres_target(db_path)
    if not is_pg and not os.path.exists(db_path):
        return 0
    total_deleted = 0
    orphan_tables = (
        ("checkpoints", "checkpoint_blobs", "checkpoint_writes")
        if is_pg
        else ("checkpoints", "writes")
    )
    try:
        with _db_connection(db_path) as conn:
            if not _table_exists(conn, "checkpoints", is_pg):
                return 0

            for table in orphan_tables:
                if _table_exists(conn, table, is_pg):
                    res = conn.execute(
                        f"DELETE FROM {table} WHERE thread_id NOT IN (SELECT run_id FROM runs_index)"
                    )
                    total_deleted += res.rowcount or 0

            terminal_ids = [
                row[0]
                for row in conn.execute(
                    "SELECT run_id FROM runs_index WHERE status IN ('completed', 'failed')"
                ).fetchall()
            ]
            for run_id in terminal_ids:
                total_deleted += _prune_run_checkpoints(conn, run_id, is_pg)
    except Exception as e:
        if not _is_db_error(e):
            raise
        logger.error("Failed to prune stale checkpoints: %s", e)
        return 0

    if total_deleted > 0:
        if not is_pg:
            _reclaim_sqlite_space(db_path, allow_full_vacuum=True)
        logger.info("Pruned %d stale/intermediate checkpoint rows from %s.", total_deleted, "postgresql" if is_pg else db_path)
    return total_deleted


def sync_past_runs(db_path: str, output_dir: str) -> None:
    """Synchronize past completed runs from a local output directory into runs_index."""
    if not os.path.isdir(output_dir):
        return

    indexed_runs = set()
    used_names = set()
    try:
        with _db_connection(db_path) as conn:
            cursor = conn.execute("SELECT run_id, name FROM runs_index")
            for row in cursor.fetchall():
                indexed_runs.add(row[0])
                clean = _normalize_name(row[1])
                if clean:
                    used_names.add(clean.lower())
    except Exception as e:
        if not _is_db_error(e):
            raise
        return

    logger.info("Starting synchronization of past runs from %s", output_dir)
    sync_count = 0

    for entry in sorted(os.listdir(output_dir)):
        run_dir = os.path.join(output_dir, entry)
        if not os.path.isdir(run_dir):
            continue

        if entry in indexed_runs:
            continue

        memory_path = os.path.join(run_dir, "run_memory.json")
        if os.path.exists(memory_path):
            try:
                with open(memory_path, "r", encoding="utf-8") as f:
                    mem = json.load(f)

                run_id = mem.get("thread_id", entry)
                if run_id in indexed_runs:
                    continue
                timestamp = mem.get("timestamp", "")
                directive = mem.get("user_directive", "")
                is_approved = mem.get("is_approved", True)
                data_path = mem.get("data_path", "")
                name = _normalize_name(mem.get("name"))
                summary = mem.get("summary")
                created_by = _normalize_name(mem.get("created_by"))
                reference_run_id = _normalize_name(mem.get("reference_run_id"))
                raw_refs = mem.get("reference_run_ids")
                reference_run_ids = raw_refs if isinstance(raw_refs, list) else None
                is_template = bool(mem.get("is_template", False))

                if name and name.lower() in used_names:
                    logger.warning(
                        "Duplicate run name %r while syncing %s; indexing without name.",
                        name,
                        run_id,
                    )
                    name = None
                elif name:
                    used_names.add(name.lower())

                insert_run(
                    db_path=db_path,
                    run_id=run_id,
                    timestamp=timestamp,
                    directive=directive,
                    status="completed",
                    is_approved=is_approved,
                    data_path=data_path,
                    name=name,
                    summary=summary,
                    created_by=created_by,
                    reference_run_id=reference_run_id,
                    reference_run_ids=reference_run_ids,
                    is_template=is_template,
                )
                indexed_runs.add(run_id)
                sync_count += 1
            except Exception as e:
                logger.error("Failed to synchronize run directory %s: %s", entry, e)

    if sync_count > 0:
        logger.info("Successfully synchronized %d past runs to the database index.", sync_count)


def sync_past_runs_from_artifact_store(db_path: str, store: Any) -> int:
    """
    Synchronize past runs into `runs_index` from a `RunArtifactStore` (e.g. GCS).

    Skips runs already present in `runs_index`, preserves unique case-insensitive
    run names, and returns the count of newly indexed runs.
    """
    indexed_runs = set()
    used_names = set()
    try:
        with _db_connection(db_path) as conn:
            cursor = conn.execute("SELECT run_id, name FROM runs_index")
            for row in cursor.fetchall():
                indexed_runs.add(row[0])
                clean = _normalize_name(row[1])
                if clean:
                    used_names.add(clean.lower())
    except Exception as e:
        if not _is_db_error(e):
            raise
        logger.error("Failed to read existing runs_index during artifact resync: %s", e)
        return 0

    try:
        candidate_run_ids = store.list_run_ids()
    except Exception as e:
        logger.error("Failed to list run IDs from artifact store during resync: %s", e)
        return 0

    sync_count = 0
    for entry in candidate_run_ids:
        if entry in indexed_runs:
            continue
        try:
            if not store.exists(entry, "run_memory.json"):
                continue
            mem = json.loads(store.read_text(entry, "run_memory.json"))
            if not isinstance(mem, dict):
                continue

            run_id = mem.get("thread_id", entry)
            if not isinstance(run_id, str) or not run_id.strip():
                run_id = entry
            if run_id in indexed_runs:
                continue

            timestamp = mem.get("timestamp", "")
            directive = mem.get("user_directive", "")
            is_approved = mem.get("is_approved", True)
            data_path = mem.get("data_path", "")
            name = _normalize_name(mem.get("name"))
            summary = mem.get("summary")
            created_by = _normalize_name(mem.get("created_by"))
            reference_run_id = _normalize_name(mem.get("reference_run_id"))
            raw_refs = mem.get("reference_run_ids")
            reference_run_ids = raw_refs if isinstance(raw_refs, list) else None
            is_template = bool(mem.get("is_template", False))

            if name and name.lower() in used_names:
                logger.warning(
                    "Duplicate run name %r while resyncing %s; indexing without name.",
                    name,
                    run_id,
                )
                name = None
            elif name:
                used_names.add(name.lower())

            insert_run(
                db_path=db_path,
                run_id=run_id,
                timestamp=timestamp,
                directive=directive,
                status="completed",
                is_approved=is_approved,
                data_path=data_path,
                name=name,
                summary=summary,
                created_by=created_by,
                reference_run_id=reference_run_id,
                reference_run_ids=reference_run_ids,
                is_template=is_template,
            )
            indexed_runs.add(run_id)
            sync_count += 1
        except Exception as e:
            logger.error("Failed to resync run %s from artifact store: %s", entry, e)

    if sync_count > 0:
        logger.info("Successfully resynced %d past run(s) from artifact store.", sync_count)
    return sync_count


def mark_interrupted_runs(db_path: str, preserve_hitl: bool = True) -> int:
    """
    Mark non-terminal runs in `runs_index` as failed on startup.

    By default (`preserve_hitl=True`), runs paused at `awaiting_hitl` are
    preserved so they can be rehydrated from the LangGraph checkpointer after
    Cloud Run scale-to-zero or container restarts.
    """
    excluded = (
        "('completed', 'failed', 'awaiting_hitl')"
        if preserve_hitl
        else "('completed', 'failed')"
    )
    try:
        with _db_connection(db_path) as conn:
            cursor = conn.execute(
                "UPDATE runs_index SET status = 'failed', failure_reason = COALESCE(failure_reason, 'interrupted') "
                f"WHERE status NOT IN {excluded}"
            )
            count = cursor.rowcount if cursor.rowcount is not None else 0
            if count > 0:
                logger.warning("Marked %d interrupted run(s) as failed on startup.", count)
            return count
    except Exception as e:
        if not _is_db_error(e):
            raise
        logger.error("Failed to reconcile interrupted runs: %s", e)
        return 0
