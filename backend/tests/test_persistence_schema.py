import sqlite3
from pathlib import Path

import pytest

from backend.core.persistence.database import SQLitePersistence
from backend.core.persistence.schema import CURRENT_SCHEMA_VERSION


REQUIRED_TABLES = {
    "server_metadata",
    "blobs",
    "conversations",
    "nodes",
    "runs",
    "node_runs",
    "run_records",
    "run_blob_refs",
    "plans",
    "active_tasks",
    "active_task_steps",
    "task_run_bindings",
    "task_notifications",
    "usage_stats",
}

REMOVED_V2_TABLES = {
    "messages",
    "model_state_items",
    "tool_calls",
    "tool_results",
    "run_events",
    "run_timeline_snapshots",
}


def _insert_conversation(conn, conversation_id: str) -> None:
    conn.execute(
        "INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, 1, 1)",
        (conversation_id, conversation_id),
    )


def test_initialize_creates_only_v3_authoritative_tables(tmp_path: Path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()

    with persistence.connect() as conn:
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        run_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(runs)")
        }
        record_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(run_records)")
        }
        schema_version = conn.execute("PRAGMA user_version").fetchone()[0]

    assert REQUIRED_TABLES <= names
    assert REMOVED_V2_TABLES.isdisjoint(names)
    assert run_columns == {
        "id",
        "conversation_id",
        "journal_key",
        "idempotency_key",
        "request_fingerprint",
        "created_at",
        "committed_at",
    }
    assert record_columns == {
        "run_id",
        "record_index",
        "record_type",
        "payload_json",
    }
    assert schema_version == CURRENT_SCHEMA_VERSION


def test_runs_enforce_complete_idempotency_pair_and_unique_journal(tmp_path: Path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()

    with persistence.connect() as conn:
        _insert_conversation(conn, "conversation-a")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO runs (
                  id, conversation_id, journal_key, idempotency_key, created_at
                ) VALUES ('run-invalid', 'conversation-a', 'journal-invalid', 'request', 1)
                """
            )
        conn.execute(
            """
            INSERT INTO runs (
              id, conversation_id, journal_key, idempotency_key,
              request_fingerprint, created_at
            ) VALUES ('run-a', 'conversation-a', 'journal-a', 'request-a', 'fingerprint-a', 1)
            """
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO runs (
                  id, conversation_id, journal_key, idempotency_key,
                  request_fingerprint, created_at
                ) VALUES ('run-b', 'conversation-a', 'journal-b', 'request-a', 'fingerprint-b', 1)
                """
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO runs (id, conversation_id, journal_key, created_at)
                VALUES ('run-c', 'conversation-a', 'journal-a', 1)
                """
            )


def test_initialize_rejects_old_schema_without_migration_or_cleanup(tmp_path: Path):
    persistence = SQLitePersistence(tmp_path)
    persistence.home.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(persistence.db_path) as conn:
        conn.execute("CREATE TABLE messages (id TEXT PRIMARY KEY)")
        conn.execute("PRAGMA user_version = 4")

    with pytest.raises(RuntimeError, match="不会自动迁移或删除"):
        persistence.initialize()

    with sqlite3.connect(persistence.db_path) as conn:
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='messages'"
        ).fetchone() is not None
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4


def test_nodes_reject_cross_conversation_parent_and_second_root(tmp_path: Path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()

    with persistence.connect() as conn:
        _insert_conversation(conn, "conversation-a")
        _insert_conversation(conn, "conversation-b")
        conn.execute(
            "INSERT INTO nodes (id, conversation_id, created_at, updated_at) "
            "VALUES ('root-a', 'conversation-a', 1, 1)"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO nodes (id, conversation_id, parent_id, created_at, updated_at) "
                "VALUES ('child-b', 'conversation-b', 'root-a', 1, 1)"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO nodes (id, conversation_id, created_at, updated_at) "
                "VALUES ('root-a-2', 'conversation-a', 1, 1)"
            )


def test_initialize_applies_wal_and_foreign_keys(tmp_path: Path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()

    with sqlite3.connect(persistence.db_path) as conn:
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
    with persistence.connect() as conn:
        foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]

    assert journal.lower() == "wal"
    assert foreign_keys == 1


def test_task_notifications_status_is_canonical_enum(tmp_path: Path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()

    with persistence.connect() as conn:
        table_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'task_notifications'"
        ).fetchone()[0]

    for status in (
        "unbound",
        "bound",
        "delivering",
        "delivered",
        "delivery_failed",
        "delivery_cancelled",
    ):
        assert status in table_sql


def test_stats_reports_storage_bytes(tmp_path: Path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    stats = persistence.stats()
    assert stats["db_file_bytes"] > 0
    assert stats["logical_bytes"] > 0
    assert stats["freelist_bytes"] >= 0
    assert stats["blobs_bytes"] >= 0
    assert stats["blobs_count"] >= 0
