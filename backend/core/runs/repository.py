from __future__ import annotations

import threading
import uuid
from copy import deepcopy
from time import time
from typing import Any, Protocol

from .idempotency import RunIdempotencyConflictError
from .timeline import validate_terminal_timeline_snapshot


FINISHED_STATUSES = {"completed", "failed", "cancelled", "interrupted", "stopped"}


class RunRepository(Protocol):
    manages_task_bindings: bool

    def create_run(self, conversation_id: str, **kwargs: Any) -> str: ...

    def create_or_get_run(
        self,
        conversation_id: str,
        **kwargs: Any,
    ) -> tuple[dict[str, Any], bool]: ...

    def get_run(self, run_id: str) -> dict[str, Any] | None: ...

    def get_run_by_idempotency_key(
        self,
        idempotency_key: str,
    ) -> dict[str, Any] | None: ...

    def list_runs(
        self,
        conversation_id: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def list_active(
        self,
        conversation_id: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def read_events(
        self,
        run_id: str,
        from_event: int = 0,
    ) -> list[dict[str, Any]]: ...

    def finish_run(
        self,
        run_id: str,
        status: str,
        error: str | None = None,
        *,
        timeline_snapshot: dict[str, Any],
        terminal_event: dict[str, Any],
        finished_at: float | None = None,
    ) -> dict[str, Any]: ...

    def get_timeline_snapshot(self, run_id: str) -> dict[str, Any] | None: ...

    def request_stop(self, run_id: str) -> bool: ...

    def update_status(self, run_id: str, status: str) -> dict[str, Any]: ...

    def merge_metadata(
        self,
        run_id: str,
        metadata: dict[str, Any],
    ) -> dict[str, Any]: ...

    def delete_run(self, run_id: str) -> None: ...

    def update_target_node(
        self,
        run_id: str,
        target_node_id: str,
    ) -> dict[str, Any]: ...

    def update_anchor_node(
        self,
        run_id: str,
        anchor_node_id: str,
    ) -> dict[str, Any]: ...

    def update_cancellation_parent(
        self,
        run_id: str,
        cancellation_parent_run_id: str | None,
    ) -> dict[str, Any]: ...

    def validate_run_references(
        self,
        conversation_id: str,
        **kwargs: Any,
    ) -> None: ...


class MemoryRunRepository:
    """Repository contract for tests and non-persistent embedded runtimes."""

    manages_task_bindings = False

    def __init__(self) -> None:
        self._runs: dict[str, dict[str, Any]] = {}
        self._events: dict[str, list[dict[str, Any]]] = {}
        self._timeline_snapshots: dict[str, dict[str, Any]] = {}
        self._idempotency: dict[str, str] = {}
        self._lock = threading.RLock()

    def create_run(
        self,
        conversation_id: str,
        *,
        kind: str,
        anchor_node_id: str | None = None,
        target_node_id: str | None = None,
        created_by_run_id: str | None = None,
        cancellation_parent_run_id: str | None = None,
        summary: str = "",
        metadata: dict[str, Any] | None = None,
        task_binding: dict[str, Any] | None = None,
    ) -> str:
        run, created = self.create_or_get_run(
            conversation_id,
            kind=kind,
            idempotency_key=None,
            request_fingerprint=None,
            anchor_node_id=anchor_node_id,
            target_node_id=target_node_id,
            created_by_run_id=created_by_run_id,
            cancellation_parent_run_id=cancellation_parent_run_id,
            summary=summary,
            metadata=metadata,
            task_binding=task_binding,
        )
        if not created:
            raise RuntimeError("non-idempotent run creation returned an existing run")
        return str(run["run_id"])

    def create_or_get_run(
        self,
        conversation_id: str,
        *,
        kind: str,
        idempotency_key: str | None,
        request_fingerprint: str | None,
        anchor_node_id: str | None = None,
        target_node_id: str | None = None,
        created_by_run_id: str | None = None,
        cancellation_parent_run_id: str | None = None,
        summary: str = "",
        metadata: dict[str, Any] | None = None,
        task_binding: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        if (idempotency_key is None) != (request_fingerprint is None):
            raise ValueError(
                "idempotency key and request fingerprint must be provided together"
            )
        with self._lock:
            if idempotency_key is not None:
                existing_id = self._idempotency.get(idempotency_key)
                if existing_id is not None:
                    existing = self._runs[existing_id]
                    if existing.get("request_fingerprint") != request_fingerprint:
                        raise RunIdempotencyConflictError(existing_id)
                    return deepcopy(existing), False

            now = time()
            run_id = f"run_{uuid.uuid4().hex}"
            run_metadata = dict(metadata or {})
            if task_binding is not None:
                run_metadata["task_generation_id"] = task_binding.get(
                    "task_generation_id"
                )
                run_metadata["task_step_position"] = task_binding.get(
                    "step_position"
                )
            run = {
                "id": run_id,
                "run_id": run_id,
                "conversation_id": conversation_id,
                "kind": kind,
                "status": "running",
                "created_by_run_id": created_by_run_id,
                "cancellation_parent_run_id": cancellation_parent_run_id,
                "anchor_node_id": anchor_node_id,
                "target_node_id": target_node_id,
                "summary": summary,
                "metadata": run_metadata,
                "idempotency_key": idempotency_key,
                "request_fingerprint": request_fingerprint,
                "event_count": 0,
                "created_at": now,
                "updated_at": now,
                "finished_at": None,
            }
            self._runs[run_id] = run
            self._events[run_id] = []
            if idempotency_key is not None:
                self._idempotency[idempotency_key] = run_id
            return deepcopy(run), True

    def get_run_by_idempotency_key(
        self,
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        with self._lock:
            run_id = self._idempotency.get(idempotency_key)
            return deepcopy(self._runs.get(run_id)) if run_id is not None else None

    def validate_run_references(self, _conversation_id: str, **_kwargs: Any) -> None:
        return None

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            run = self._runs.get(run_id)
            return deepcopy(run) if run is not None else None

    def _update_reference(
        self,
        run_id: str,
        field: str,
        value: str | None,
    ) -> dict[str, Any]:
        with self._lock:
            run = self._require_run(run_id)
            run[field] = value
            run["updated_at"] = time()
            return deepcopy(run)

    def update_target_node(self, run_id: str, target_node_id: str) -> dict[str, Any]:
        return self._update_reference(run_id, "target_node_id", target_node_id)

    def update_anchor_node(self, run_id: str, anchor_node_id: str) -> dict[str, Any]:
        return self._update_reference(run_id, "anchor_node_id", anchor_node_id)

    def update_cancellation_parent(
        self,
        run_id: str,
        cancellation_parent_run_id: str | None,
    ) -> dict[str, Any]:
        return self._update_reference(
            run_id,
            "cancellation_parent_run_id",
            cancellation_parent_run_id,
        )

    def list_runs(
        self,
        conversation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            runs = [
                deepcopy(run)
                for run in self._runs.values()
                if conversation_id is None
                or run["conversation_id"] == conversation_id
            ]
        return sorted(runs, key=lambda run: (run["created_at"], run["run_id"]))

    def list_active(
        self,
        conversation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        return [
            run
            for run in self.list_runs(conversation_id)
            if run["status"] not in FINISHED_STATUSES
        ]

    def read_events(
        self,
        run_id: str,
        from_event: int = 0,
    ) -> list[dict[str, Any]]:
        with self._lock:
            self._require_run(run_id)
            cursor = max(0, int(from_event or 0))
            return deepcopy([
                event
                for event in self._events[run_id]
                if int(event["event_index"]) >= cursor
            ])

    def finish_run(
        self,
        run_id: str,
        status: str,
        error: str | None = None,
        *,
        timeline_snapshot: dict[str, Any],
        terminal_event: dict[str, Any],
        finished_at: float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            run = self._require_run(run_id)
            if run["status"] in FINISHED_STATUSES:
                return deepcopy(run)
            revision = int(timeline_snapshot.get("revision") or 0)
            terminal_event = deepcopy(terminal_event)
            validate_terminal_timeline_snapshot(
                {**run, "status": str(status), "event_count": revision},
                timeline_snapshot,
                terminal_event=terminal_event,
            )
            finished_at_value = float(finished_at if finished_at is not None else time())
            terminal_event["finished_at"] = finished_at_value
            event = {
                "id": revision,
                "run_id": run_id,
                "conversation_id": run["conversation_id"],
                "event_index": revision - 1,
                "event_type": "run_finished",
                "payload": terminal_event,
                "payload_inline": None,
                "payload_blob_id": None,
                "created_at": finished_at_value,
            }
            run["status"] = str(status)
            run["finished_at"] = finished_at_value
            run["updated_at"] = finished_at_value
            run["event_count"] = revision
            if error:
                run["metadata"] = {**run["metadata"], "error": error}
            self._events[run_id] = [event]
            self._timeline_snapshots[run_id] = deepcopy(timeline_snapshot)
            return deepcopy(run)

    def get_timeline_snapshot(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            self._require_run(run_id)
            snapshot = self._timeline_snapshots.get(run_id)
            return deepcopy(snapshot) if snapshot is not None else None

    def request_stop(self, run_id: str) -> bool:
        with self._lock:
            run = self._runs.get(run_id)
            if run is None or run["status"] in FINISHED_STATUSES:
                return False
            run["status"] = "stopping"
            run["updated_at"] = time()
            return True

    def update_status(self, run_id: str, status: str) -> dict[str, Any]:
        with self._lock:
            run = self._require_run(run_id)
            if run["status"] in FINISHED_STATUSES:
                return deepcopy(run)
            run["status"] = str(status)
            run["updated_at"] = time()
            return deepcopy(run)

    def merge_metadata(
        self,
        run_id: str,
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        with self._lock:
            run = self._require_run(run_id)
            run["metadata"] = {**run["metadata"], **dict(metadata)}
            run["updated_at"] = time()
            return deepcopy(run)

    def delete_run(self, run_id: str) -> None:
        with self._lock:
            run = self._runs.pop(run_id, None)
            self._events.pop(run_id, None)
            self._timeline_snapshots.pop(run_id, None)
            if run is not None and run.get("idempotency_key") is not None:
                self._idempotency.pop(str(run["idempotency_key"]), None)

    def _require_run(self, run_id: str) -> dict[str, Any]:
        run = self._runs.get(run_id)
        if run is None:
            raise KeyError(run_id)
        return run


__all__ = ["MemoryRunRepository", "RunRepository"]
