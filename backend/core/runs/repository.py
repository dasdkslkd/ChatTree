from __future__ import annotations

import threading
from copy import deepcopy
from typing import Any, Protocol

from .events import decode_record_row, validate_record_rows
from .idempotency import RunIdempotencyConflictError
from .projector import project_run
from .types import RETRYABLE_RUN_STATUSES


class RunRepository(Protocol):
    manages_task_bindings: bool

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
    ) -> tuple[dict[str, Any], bool]: ...

    def is_conversation_deleted(self, conversation_id: str) -> bool: ...
    def get_run(self, run_id: str) -> dict[str, Any] | None: ...
    def get_run_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None: ...
    def list_runs(self, conversation_id: str | None = None) -> list[dict[str, Any]]: ...
    def list_active(self, conversation_id: str | None = None) -> list[dict[str, Any]]: ...
    def read_records(self, run_id: str, from_record: int = 0) -> list[dict[str, Any]]: ...
    def reactivate_run(self, run_id: str) -> None: ...
    def commit_records(self, run_id: str, rows: list[list[Any]]) -> dict[str, Any]: ...
    def delete_run(self, run_id: str) -> None: ...
    def validate_run_references(self, conversation_id: str, **kwargs: Any) -> None: ...


class MemoryRunRepository:
    """只用于测试和嵌入式运行的 V3 存储契约。"""

    manages_task_bindings = False

    def is_conversation_deleted(self, conversation_id: str) -> bool:
        return False

    def __init__(self) -> None:
        self._runs: dict[str, dict[str, Any]] = {}
        self._records: dict[str, list[dict[str, Any]]] = {}
        self._idempotency: dict[str, str] = {}
        self._lock = threading.RLock()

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
        del task_binding, create_target_node, focus_target_node
        if notification_binding is not None:
            raise RuntimeError("notification binding requires persistent storage")
        key = opened.get("idempotency_key")
        fingerprint = opened.get("request_fingerprint")
        with self._lock:
            if key is not None and str(key) in self._idempotency:
                existing_id = self._idempotency[str(key)]
                existing = self.get_run(existing_id)
                if existing is None:
                    raise KeyError(existing_id)
                if existing.get("request_fingerprint") != fingerprint:
                    raise RunIdempotencyConflictError(existing_id)
                return existing, False
            row = {
                "id": run_id,
                "run_id": run_id,
                "conversation_id": conversation_id,
                "journal_key": journal_key,
                "idempotency_key": key,
                "request_fingerprint": fingerprint,
                "created_at": float(opened["created_at"]),
                "committed_at": None,
            }
            self._runs[run_id] = row
            self._records[run_id] = []
            if key is not None:
                self._idempotency[str(key)] = run_id
            return {
                **deepcopy(row),
                "kind": opened["kind"],
                "status": "running",
                "summary": opened.get("summary") or "",
                "anchor_node_id": opened.get("anchor_node_id"),
                "target_node_id": opened.get("target_node_id"),
                "created_by_run_id": opened.get("created_by_run_id"),
                "cancellation_parent_run_id": opened.get("cancellation_parent_run_id"),
                "metadata": deepcopy(opened.get("context") or {}),
                "record_count": 1,
                "stream_revision": 0,
                "updated_at": float(opened["created_at"]),
                "finished_at": None,
            }, True

    def get_run_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._lock:
            run_id = self._idempotency.get(idempotency_key)
            return self.get_run(run_id) if run_id else None

    def validate_run_references(self, _conversation_id: str, **_kwargs: Any) -> None:
        return None

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._runs.get(run_id)
            if row is None:
                return None
            records = self._records.get(run_id) or []
            if row["committed_at"] is None or not records:
                return deepcopy(row)
            return project_run(
                run_id=run_id,
                conversation_id=str(row["conversation_id"]),
                created_at=float(row["created_at"]),
                committed_at=float(row["committed_at"]),
                records=deepcopy(records),
            )

    def list_runs(self, conversation_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            ids = [
                run_id
                for run_id, row in self._runs.items()
                if conversation_id is None or row["conversation_id"] == conversation_id
            ]
        return [self.get_run(run_id) for run_id in ids if self.get_run(run_id) is not None]

    def list_active(self, conversation_id: str | None = None) -> list[dict[str, Any]]:
        return [
            run
            for run in self.list_runs(conversation_id)
            if run.get("committed_at") is None
        ]

    def read_records(self, run_id: str, from_record: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            if run_id not in self._runs:
                raise KeyError(run_id)
            return deepcopy((self._records.get(run_id) or [])[max(0, int(from_record)):])

    def reactivate_run(self, run_id: str) -> None:
        with self._lock:
            run = self.get_run(run_id)
            if run is None or run.get("status") not in RETRYABLE_RUN_STATUSES:
                raise ValueError("只能重试失败、已取消或已中断的运行")
            self._runs[run_id]["committed_at"] = None

    def commit_records(self, run_id: str, rows: list[list[Any]]) -> dict[str, Any]:
        validate_record_rows(rows)
        records = [decode_record_row(row) for row in rows]
        with self._lock:
            row = self._runs.get(run_id)
            if row is None:
                raise KeyError(run_id)
            if row["committed_at"] is not None:
                if self._records[run_id] != records:
                    raise ValueError(f"committed run {run_id} conflicts with journal")
            else:
                row["committed_at"] = float(records[-1]["finished_at"])
                self._records[run_id] = records
            return self.get_run(run_id) or {}

    def delete_run(self, run_id: str) -> None:
        with self._lock:
            row = self._runs.pop(run_id, None)
            self._records.pop(run_id, None)
            if row and row.get("idempotency_key"):
                self._idempotency.pop(str(row["idempotency_key"]), None)


__all__ = ["MemoryRunRepository", "RunRepository"]
