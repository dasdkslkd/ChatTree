from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from time import time
from typing import Any, Iterable

from backend.core.runs.events import RunEventSequence
from backend.core.runs.idempotency import (
    RunIdempotencyConflictError,
    RunReferenceConversationMismatchError,
    RunReferenceNotFoundError,
)
from backend.core.runs.journal import RunJournal
from backend.core.runs.types import RETRYABLE_RUN_STATUSES
from backend.core.runs.projector import (
    collect_blob_references,
    project_run,
    records_from_sql_rows,
)

from .blob_store import BlobStore
from .database import SQLitePersistence
from .repository import ChatRepository


RUN_COLUMNS = "id, conversation_id, journal_key, idempotency_key, request_fingerprint, created_at, committed_at"


class SQLiteRunRepository:
    manages_task_bindings = True

    def __init__(self, persistence: SQLitePersistence, *, task_repository: Any = None) -> None:
        self.persistence = persistence
        self.task_repository = task_repository

    def is_conversation_deleted(self, conversation_id: str) -> bool:
        with self.persistence.connect() as conn:
            return conn.execute(
                "SELECT 1 FROM conversations WHERE id = ? AND deleted_at IS NOT NULL",
                (conversation_id,),
            ).fetchone() is not None

    def create_or_get_run(
        self,
        conversation_id: str,
        *,
        run_id: str,
        journal_key: str,
        opened: dict[str, Any],
        task_binding: dict[str, Any] | None = None,
        notification_binding: dict[str, str] | None = None,
        create_target_node: bool = False,
        focus_target_node: bool = True,
    ) -> tuple[dict[str, Any], bool]:
        idempotency_key = opened.get("idempotency_key")
        request_fingerprint = opened.get("request_fingerprint")
        if (idempotency_key is None) != (request_fingerprint is None):
            raise ValueError(
                "idempotency key and request fingerprint must be provided together"
            )
        try:
            with self.persistence.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute(
                    "SELECT 1 FROM conversations WHERE id = ? AND deleted_at IS NULL",
                    (conversation_id,),
                ).fetchone() is None:
                    raise RunReferenceNotFoundError("conversation_id", conversation_id)
                conn.execute(
                    """
                    INSERT INTO runs (
                      id, conversation_id, journal_key, idempotency_key,
                      request_fingerprint, created_at, committed_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        run_id,
                        conversation_id,
                        journal_key,
                        idempotency_key,
                        request_fingerprint,
                        float(opened["created_at"]),
                    ),
                )
                target_node_id = opened.get("target_node_id")
                settings = json.loads(conn.execute("SELECT settings_json FROM conversations WHERE id = ?", (conversation_id,)).fetchone()[0] or "{}")
                if settings.get("supervised") and opened["kind"] == "chat":
                    for locked_id in (conversation_id, settings.get("sidebar_parent_id")):
                        if locked_id:
                            conn.execute("UPDATE conversations SET settings_json = json_set(COALESCE(settings_json, '{}'), '$.supervision_locked', json('true')) WHERE id = ?", (locked_id,))
                if create_target_node:
                    if target_node_id is None:
                        raise ValueError("create_target_node requires target_node_id")
                    ChatRepository.create_node_in_connection(
                        conn,
                        conversation_id=conversation_id,
                        node_id=str(target_node_id),
                        parent_id=opened.get("anchor_node_id"),
                        focus=focus_target_node,
                    )
                if target_node_id is not None:
                    self._bind_node_in_connection(
                        conn,
                        run_id,
                        conversation_id,
                        str(target_node_id),
                    )
                if task_binding is not None:
                    if self.task_repository is None:
                        raise RuntimeError("task repository is required for bound runs")
                    self.task_repository.bind_run_in_connection(
                        conn,
                        run_id=run_id,
                        binding=task_binding,
                    )
                if notification_binding is not None:
                    from backend.core.notifications import TaskNotificationService

                    TaskNotificationService.bind_in_connection(
                        conn,
                        conversation_id,
                        notification_binding["notification_id"],
                        notification_binding["delivery_node_id"],
                        run_id,
                    )
        except sqlite3.IntegrityError:
            if idempotency_key is None:
                raise
            existing = self.get_run_by_idempotency_key(str(idempotency_key))
            if existing is None:
                raise
            if existing.get("request_fingerprint") != request_fingerprint:
                raise RunIdempotencyConflictError(str(existing["run_id"]))
            return existing, False
        return self._active_projection(
            {
                "id": run_id,
                "conversation_id": conversation_id,
                "journal_key": journal_key,
                "idempotency_key": idempotency_key,
                "request_fingerprint": request_fingerprint,
                "created_at": float(opened["created_at"]),
                "committed_at": None,
            },
            opened,
        ), True

    def get_run_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        with self.persistence.connect() as conn:
            row = conn.execute(
                f"SELECT {RUN_COLUMNS} FROM runs WHERE idempotency_key = ? "
                "AND conversation_id IN (SELECT id FROM conversations WHERE deleted_at IS NULL)",
                (idempotency_key,),
            ).fetchone()
        return self._materialize_row(row) if row is not None else None

    def validate_run_references(
        self,
        conversation_id: str,
        *,
        anchor_node_id: str | None = None,
        created_by_run_id: str | None = None,
        cancellation_parent_run_id: str | None = None,
    ) -> None:
        with self.persistence.connect() as conn:
            conversation = conn.execute(
                "SELECT id FROM conversations WHERE id = ? AND deleted_at IS NULL", (conversation_id,)
            ).fetchone()
            if conversation is None:
                self._raise_missing_or_wrong_type_reference(
                    conn, reference_kind="conversation_id", reference_id=conversation_id,
                )
            if anchor_node_id is not None:
                row = conn.execute(
                    "SELECT conversation_id FROM nodes WHERE id = ?",
                    (anchor_node_id,),
                ).fetchone()
                self._validate_reference_conversation(
                    conn,
                    row,
                    conversation_id=conversation_id,
                    reference_kind="anchor_node_id",
                    reference_id=anchor_node_id,
                )
            for reference_kind, reference_id in (
                ("created_by_run_id", created_by_run_id),
                ("cancellation_parent_run_id", cancellation_parent_run_id),
            ):
                if reference_id is None:
                    continue
                row = conn.execute(
                    "SELECT conversation_id FROM runs WHERE id = ?", (reference_id,)
                ).fetchone()
                self._validate_reference_conversation(
                    conn,
                    row,
                    conversation_id=conversation_id,
                    reference_kind=reference_kind,
                    reference_id=reference_id,
                )

    def bind_node(self, run_id: str, conversation_id: str, node_id: str) -> int:
        with self.persistence.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._bind_node_in_connection(
                conn, run_id, conversation_id, node_id
            )

    @staticmethod
    def _bind_node_in_connection(
        conn: Any,
        run_id: str,
        conversation_id: str,
        node_id: str,
    ) -> int:
        existing = conn.execute(
            "SELECT node_id, ordinal FROM node_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if existing is not None:
            if str(existing["node_id"]) != node_id:
                raise ValueError(f"run {run_id} is already bound to another node")
            return int(existing["ordinal"])
        owner = conn.execute(
            "SELECT conversation_id FROM nodes WHERE id = ?", (node_id,)
        ).fetchone()
        if owner is None:
            raise RunReferenceNotFoundError("target_node_id", node_id)
        if str(owner["conversation_id"]) != conversation_id:
            raise RunReferenceConversationMismatchError("target_node_id", node_id)
        ordinal = int(
            conn.execute(
                """
                SELECT COALESCE(MAX(ordinal), -1) + 1
                FROM node_runs
                WHERE conversation_id = ? AND node_id = ?
                """,
                (conversation_id, node_id),
            ).fetchone()[0]
        )
        conn.execute(
            """
            INSERT INTO node_runs (conversation_id, node_id, run_id, ordinal)
            VALUES (?, ?, ?, ?)
            """,
            (conversation_id, node_id, run_id, ordinal),
        )
        return ordinal

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self.persistence.connect() as conn:
            row = conn.execute(
                f"SELECT {RUN_COLUMNS} FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
        return self._materialize_row(row) if row is not None else None

    def list_runs(
        self, conversation_id: str | None = None, *, node_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        if node_ids == []:
            return []
        where = "WHERE conversation_id IN (SELECT id FROM conversations WHERE deleted_at IS NULL)"
        if conversation_id is not None:
            where += " AND conversation_id = ?"
        params: tuple[Any, ...] = () if conversation_id is None else (conversation_id,)
        if node_ids is not None:
            where += (" AND " if where else "WHERE ") + (
                "id IN (SELECT run_id FROM node_runs WHERE "
                + ("conversation_id = ? AND " if conversation_id is not None else "")
                + "node_id IN (" + ",".join("?" for _ in node_ids) + "))"
            )
            params += (() if conversation_id is None else (conversation_id,)) + tuple(node_ids)
        with self.persistence.connect() as conn:
            rows = conn.execute(
                f"SELECT {RUN_COLUMNS} FROM runs {where} ORDER BY created_at, id",
                params,
            ).fetchall()
            run_ids = [str(row["id"]) for row in rows if row["committed_at"] is not None]
            records_by_run = self._records_by_run_in_connection(conn, run_ids)
            node_by_run = {
                str(row["run_id"]): str(row["node_id"])
                for row in conn.execute(
                    f"SELECT run_id, node_id FROM node_runs WHERE run_id IN (SELECT id FROM runs {where})",
                    params,
                ).fetchall()
            }
        result: list[dict[str, Any]] = []
        for row in rows:
            data = dict(row)
            run_id = str(data["id"])
            if data["committed_at"] is None:
                result.append(data)
            else:
                result.append(
                    project_run(
                        run_id=run_id,
                        conversation_id=str(data["conversation_id"]),
                        created_at=float(data["created_at"]),
                        committed_at=float(data["committed_at"]),
                        records=records_by_run[run_id],
                        node_id=node_by_run.get(run_id),
                    )
                )
        return result

    def list_active(self, conversation_id: str | None = None) -> list[dict[str, Any]]:
        where = "committed_at IS NULL AND conversation_id IN (SELECT id FROM conversations WHERE deleted_at IS NULL)"
        params: tuple[Any, ...] = ()
        if conversation_id is not None:
            where += " AND conversation_id = ?"
            params = (conversation_id,)
        with self.persistence.connect() as conn:
            rows = conn.execute(
                f"SELECT {RUN_COLUMNS} FROM runs WHERE {where} ORDER BY created_at, id",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def read_records(self, run_id: str, from_record: int = 0) -> list[dict[str, Any]]:
        with self.persistence.connect() as conn:
            rows = conn.execute(
                """
                SELECT record_index, record_type, payload_json
                FROM run_records
                WHERE run_id = ? AND record_index >= ?
                ORDER BY record_index
                """,
                (run_id, max(0, int(from_record))),
            ).fetchall()
        return records_from_sql_rows(rows)

    def reactivate_run(self, run_id: str) -> None:
        with self.persistence.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT committed_at FROM runs WHERE id = ? AND conversation_id IN "
                "(SELECT id FROM conversations WHERE deleted_at IS NULL)", (run_id,)
            ).fetchone()
            terminal = conn.execute(
                "SELECT payload_json FROM run_records WHERE run_id = ? ORDER BY record_index DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            if row is None or row["committed_at"] is None or terminal is None or json.loads(terminal["payload_json"])["status"] not in RETRYABLE_RUN_STATUSES:
                raise ValueError("只能重试失败、已取消或已中断的运行")
            conn.execute("UPDATE runs SET committed_at = NULL WHERE id = ?", (run_id,))

    def get_tool_result_slice(
        self,
        conversation_id: str,
        result_id: str,
        *,
        offset: int,
        limit: int | None,
    ) -> dict[str, Any] | None:
        with self.persistence.connect() as conn:
            rows = conn.execute(
                """
                SELECT rr.payload_json
                FROM run_records AS rr
                JOIN runs AS r ON r.id = rr.run_id
                WHERE r.conversation_id = ?
                  AND rr.record_type = 'tool_result_committed'
                  AND json_extract(rr.payload_json, '$.result_id') = ?
                ORDER BY r.created_at, rr.record_index
                LIMIT 1
                """,
                (conversation_id, result_id),
            ).fetchall()
        record = None
        for row in rows:
            candidate = json.loads(str(row["payload_json"]))
            if candidate.get("result_id") == result_id:
                record = candidate
                break
        if record is None:
            with self.persistence.connect() as conn:
                active_run_ids = [
                    str(row["id"])
                    for row in conn.execute(
                        """
                        SELECT id
                        FROM runs
                        WHERE conversation_id = ? AND committed_at IS NULL
                        ORDER BY created_at, id
                        """,
                        (conversation_id,),
                    ).fetchall()
                ]
            journal = RunJournal(self.persistence.home / "conversations")
            for run_id in active_run_ids:
                for candidate in journal.read_records(conversation_id, run_id):
                    if (
                        candidate.get("record_type") == "tool_result_committed"
                        and candidate.get("result_id") == result_id
                    ):
                        record = candidate
                        break
                if record is not None:
                    break
        if record is None:
            return None
        blobs = BlobStore(self.persistence)
        raw_ref = record.get("raw_ref")
        content = (
            blobs.get_text_by_id(str(raw_ref["blob_id"]))
            if isinstance(raw_ref, dict)
            else str(record.get("output") or "")
        )
        start = max(0, int(offset))
        end = len(content) if limit is None else min(len(content), start + max(1, int(limit)))
        result: dict[str, Any] = {
            "tool_result_id": result_id,
            "offset": start,
            "content": content[start:end],
            "total_chars": len(content),
            "next_offset": end if end < len(content) else None,
        }
        if record.get("image_refs"):
            result["image_refs"] = record["image_refs"]
        data = record.get("data") or {}
        artifact_index = data.get("diff_artifact_index")
        artifacts = record.get("artifacts") or []
        if isinstance(artifact_index, int) and 0 <= artifact_index < len(artifacts):
            artifact = artifacts[artifact_index]
            result["diff_before"] = json.loads(
                blobs.get_text_by_id(str(artifact["blob_id"]))
            )
        return result

    def commit_records(self, run_id: str, rows: list[list[Any]]) -> dict[str, Any]:
        sequence = RunEventSequence()
        records: list[dict[str, Any]] = []
        with sequence.batch():
            for row in rows:
                sequence.append(row)
                records.append(
                    {
                        "record_index": int(row[0]),
                        "record_type": str(row[1]),
                        **dict(row[2]),
                    }
                )
        sequence.validate_complete()
        blobs = BlobStore(self.persistence)
        with self.persistence.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run_row = conn.execute(
                f"SELECT {RUN_COLUMNS} FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if run_row is None:
                raise KeyError(run_id)
            if run_row["committed_at"] is not None:
                self._assert_existing_records(conn, run_id, rows)
                return self._project_committed_in_connection(conn, run_row)

            references = collect_blob_references(records)
            for reference in references.values():
                blobs.register_in_connection(conn, reference)
            conn.execute("DELETE FROM run_blob_refs WHERE run_id = ?", (run_id,))
            conn.executemany(
                "INSERT INTO run_blob_refs (run_id, blob_id) VALUES (?, ?)",
                [(run_id, blob_id) for blob_id in references],
            )
            previous_rows = conn.execute(
                "SELECT record_index, record_type, payload_json FROM run_records WHERE run_id = ? ORDER BY record_index",
                (run_id,),
            ).fetchall()
            if previous_rows:
                self._record_usage(conn, records_from_sql_rows(previous_rows), sign=-1)
                conn.execute("DELETE FROM run_records WHERE run_id = ?", (run_id,))
            conn.executemany(
                """
                INSERT INTO run_records (
                  run_id, record_index, record_type, payload_json
                )
                VALUES (?, ?, ?, ?)
                """,
                [
                    (
                        run_id,
                        int(row[0]),
                        str(row[1]),
                        json.dumps(
                            row[2],
                            ensure_ascii=False,
                            separators=(",", ":"),
                            allow_nan=False,
                        ),
                    )
                    for row in rows
                ],
            )
            opened = records[0]
            terminal = records[-1]
            task_outcome = None
            if self.task_repository is not None:
                task_outcome = self.task_repository.finish_run_binding_in_connection(
                    conn,
                    run_id=run_id,
                    terminal_status=str(terminal["status"]),
                    error=str(terminal.get("error") or "") or None,
                    summary=str(opened.get("summary") or ""),
                )
            self._record_usage(conn, records)
            committed_at = time()
            conn.execute(
                "UPDATE runs SET committed_at = ? WHERE id = ?",
                (committed_at, run_id),
            )
            committed_row = conn.execute(
                f"SELECT {RUN_COLUMNS} FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if committed_row is None:
                raise KeyError(run_id)
            projected = self._project_committed_in_connection(conn, committed_row)
            if task_outcome is not None:
                projected["metadata"]["task_outcome"] = task_outcome
            return projected

    def delete_run(self, run_id: str) -> None:
        with self.persistence.connect() as conn:
            conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))

    def delete_runs_for_deleted_nodes(
        self, conversation_id: str, node_ids: list[str]
    ) -> int:
        if not node_ids:
            return 0
        placeholders = ",".join("?" for _ in node_ids)
        with self.persistence.connect() as conn:
            cursor = conn.execute(
                f"""
                DELETE FROM runs
                WHERE committed_at IS NOT NULL
                  AND id IN (
                    SELECT run_id
                    FROM node_runs
                    WHERE conversation_id = ?
                      AND node_id IN ({placeholders})
                  )
                """,
                (conversation_id, *node_ids),
            )
        if cursor.rowcount:
            self.persistence.reclaim_blobs()
        return int(cursor.rowcount)

    def _materialize_row(self, row: Any) -> dict[str, Any]:
        data = dict(row)
        if data["committed_at"] is None:
            return data
        with self.persistence.connect() as conn:
            return self._project_committed_in_connection(conn, row)

    def _project_committed_in_connection(self, conn: Any, row: Any) -> dict[str, Any]:
        run_id = str(row["id"])
        records = records_from_sql_rows(
            conn.execute(
                """
                SELECT record_index, record_type, payload_json
                FROM run_records
                WHERE run_id = ?
                ORDER BY record_index
                """,
                (run_id,),
            ).fetchall()
        )
        binding = conn.execute(
            "SELECT node_id FROM node_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        return project_run(
            run_id=run_id,
            conversation_id=str(row["conversation_id"]),
            created_at=float(row["created_at"]),
            committed_at=float(row["committed_at"]),
            records=records,
            node_id=str(binding["node_id"]) if binding is not None else None,
        )

    @staticmethod
    def _active_projection(row: dict[str, Any], opened: dict[str, Any]) -> dict[str, Any]:
        context = dict(opened.get("context") or {})
        return {
            **row,
            "run_id": str(row["id"]),
            "kind": str(opened["kind"]),
            "status": "running",
            "created_by_run_id": opened.get("created_by_run_id"),
            "cancellation_parent_run_id": opened.get("cancellation_parent_run_id"),
            "anchor_node_id": opened.get("anchor_node_id"),
            "target_node_id": opened.get("target_node_id"),
            "summary": str(opened.get("summary") or ""),
            "metadata": context,
            "record_count": 1,
            "stream_revision": 0,
            "updated_at": float(opened["created_at"]),
            "finished_at": None,
        }

    @staticmethod
    def _records_by_run_in_connection(
        conn: Any, run_ids: Iterable[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """读取运行状态投影使用的事件；正文和工具结果不参与运行摘要。"""
        ids = list(run_ids)
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"""
            SELECT run_id, record_index, record_type, payload_json
            FROM run_records
            WHERE run_id IN ({placeholders})
              AND (
                record_type IN (
                    'run_opened', 'run_anchor_bound', 'run_target_bound',
                    'run_cancellation_parent_updated', 'run_status_changed',
                    'provider_status', 'permission_mode_changed', 'run_finished'
                )
                OR (record_type = 'message_committed'
                    AND json_type(payload_json, '$.slash_command') = 'object')
              )
            ORDER BY run_id, record_index
            """,
            ids,
        ).fetchall()
        grouped: dict[str, list[Any]] = defaultdict(list)
        for row in rows:
            grouped[str(row["run_id"])].append(row)
        return {
            run_id: records_from_sql_rows(run_rows)
            for run_id, run_rows in grouped.items()
        }

    @staticmethod
    def _assert_existing_records(conn: Any, run_id: str, rows: list[list[Any]]) -> None:
        existing = conn.execute(
            """
            SELECT record_index, record_type, payload_json
            FROM run_records
            WHERE run_id = ?
            ORDER BY record_index
            """,
            (run_id,),
        ).fetchall()
        if len(existing) != len(rows):
            raise ValueError(f"committed run {run_id} record count conflicts with journal")
        for stored, row in zip(existing, rows):
            if (
                int(stored["record_index"]) != int(row[0])
                or str(stored["record_type"]) != str(row[1])
                or json.loads(str(stored["payload_json"])) != row[2]
            ):
                raise ValueError(f"committed run {run_id} conflicts with journal")

    @staticmethod
    def _record_usage(conn: Any, records: list[dict[str, Any]], *, sign: int = 1) -> None:
        opened_context = records[0].get("context") if records else {}
        opened_model_id = str((opened_context or {}).get("model_id") or "unknown")
        for record in records:
            if not (
                record.get("record_type") == "usage_committed"
                or (record.get("record_type") == "message_committed" and record.get("role") == "assistant")
            ):
                continue
            usage = record.get("usage")
            if not isinstance(usage, dict) or not usage:
                continue
            model_id = opened_model_id
            created_at = float(record["created_at"])
            day = datetime.fromtimestamp(created_at, timezone.utc).strftime("%Y-%m-%d")
            input_tokens = int(usage.get("input_tokens") or 0)
            cache_creation = int(usage.get("cache_creation_input_tokens") or 0)
            cache_read = int(usage.get("cache_read_input_tokens") or 0)
            cached = int(usage.get("cached_tokens") or 0)
            conn.execute(
                """
                INSERT INTO usage_stats (
                  model_id, day, calls, input_tokens, output_tokens,
                  total_tokens, cache_hit_tokens, cache_context_tokens, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(model_id, day) DO UPDATE SET
                  calls = calls + excluded.calls,
                  input_tokens = input_tokens + excluded.input_tokens,
                  output_tokens = output_tokens + excluded.output_tokens,
                  total_tokens = total_tokens + excluded.total_tokens,
                  cache_hit_tokens = cache_hit_tokens + excluded.cache_hit_tokens,
                  cache_context_tokens = cache_context_tokens + excluded.cache_context_tokens
                """,
                (
                    model_id,
                    day,
                    sign,
                    sign * input_tokens,
                    sign * int(usage.get("output_tokens") or 0),
                    sign * int(usage.get("total_tokens") or 0),
                    sign * (cache_read + cached),
                    sign * (input_tokens + cache_creation + cache_read),
                    int(created_at),
                ),
            )

    @classmethod
    def _validate_reference_conversation(
        cls,
        conn: Any,
        row: Any,
        *,
        conversation_id: str,
        reference_kind: str,
        reference_id: str,
    ) -> None:
        if row is None:
            cls._raise_missing_or_wrong_type_reference(
                conn,
                reference_kind=reference_kind,
                reference_id=reference_id,
            )
        if str(row["conversation_id"]) != conversation_id:
            raise RunReferenceConversationMismatchError(reference_kind, reference_id)

    @staticmethod
    def _raise_missing_or_wrong_type_reference(
        conn: Any,
        *,
        reference_kind: str,
        reference_id: str,
    ) -> None:
        existing = conn.execute(
            """
            SELECT 1 FROM conversations WHERE id = ? AND deleted_at IS NULL
            UNION ALL
            SELECT 1 FROM nodes WHERE id = ?
            UNION ALL
            SELECT 1 FROM runs WHERE id = ?
            LIMIT 1
            """,
            (reference_id, reference_id, reference_id),
        ).fetchone()
        if existing is not None:
            raise RunReferenceConversationMismatchError(reference_kind, reference_id)
        raise RunReferenceNotFoundError(reference_kind, reference_id)


__all__ = ["SQLiteRunRepository"]
