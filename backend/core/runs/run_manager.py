from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from time import time
from typing import Any, AsyncIterator, Callable, Dict, Iterable, Optional

from backend.core.perf import get_profiler

from .idempotency import RunIdempotencyConflictError
from .events import (
    RunEventSequence,
    canonical_journal_context,
    canonical_journal_header,
    canonical_run_event,
    encode_event_row,
    indexed_run_event,
)
from .journal import RunJournal
from .public import public_run_dict
from .repository import MemoryRunRepository, RunRepository
from .timeline import (
    RunTimelineReducer,
    build_terminal_snapshot,
    is_empty_timeline_delta,
    terminal_run_result,
    validate_terminal_timeline_snapshot,
)
from .types import (
    FINISHED_RUN_STATUSES,
    RunKind,
    RunRecord,
    RunStatus,
    TerminalRunResult,
)


logger = logging.getLogger(__name__)


class RunNotFoundError(Exception):
    pass


class RunWriterConflictError(Exception):
    pass


class RunManagerClosingError(RuntimeError):
    pass


class RunManager:
    """In-memory active run registry with durable event replay."""

    def __init__(
        self,
        journal: Optional[RunJournal] = None,
        repository: Optional[RunRepository] = None,
    ) -> None:
        self.journal = journal or RunJournal()
        self.repository: RunRepository = repository or MemoryRunRepository()
        self.task_service: Any = None
        self._runs: Dict[str, RunRecord] = {}
        self._events: Dict[str, list[Dict[str, Any]]] = {}
        self._event_sequences: Dict[str, RunEventSequence] = {}
        self._subscribers: Dict[str, set[asyncio.Event]] = {}
        self._writers_by_node: Dict[str, str] = {}
        self._stop_events: Dict[str, asyncio.Event] = {}
        self._finish_listeners: list[Callable[[Dict[str, Any]], None]] = []
        self._terminal_journal_indexes: Dict[str, int] = {}
        self._lock = asyncio.Lock()
        self._closing = False
        self._hydrate_active_runs()

    def add_finish_listener(self, listener: Callable[[Dict[str, Any]], None]) -> None:
        self._finish_listeners.append(listener)

    async def create_run(
        self,
        *,
        conversation_id: str,
        kind: RunKind | str,
        anchor_node_id: Optional[str] = None,
        target_node_id: Optional[str] = None,
        created_by_run_id: Optional[str] = None,
        cancellation_parent_run_id: Optional[str] = None,
        summary: str = "",
        metadata: Optional[Dict[str, Any]] = None,
        task_binding: Optional[Dict[str, Any]] = None,
    ) -> RunRecord:
        profiler = get_profiler()
        run_kind = kind if isinstance(kind, RunKind) else RunKind(str(kind))
        canonical_journal_context(run_kind, metadata)
        run_id: str | None = None
        try:
            with profiler.span(
                "run.create",
                conversation_id=conversation_id,
                kind=run_kind.value,
                anchor_node_id=anchor_node_id,
                target_node_id=target_node_id,
                created_by_run_id=created_by_run_id,
            ):
                async with self._lock:
                    self._ensure_creation_admitted_locked()
                    self._assert_target_available_locked(target_node_id)
                    create_kwargs: Dict[str, Any] = {
                        "kind": run_kind.value,
                        "idempotency_key": None,
                        "request_fingerprint": None,
                        "anchor_node_id": anchor_node_id,
                        "target_node_id": target_node_id,
                        "created_by_run_id": created_by_run_id,
                        "cancellation_parent_run_id": cancellation_parent_run_id,
                        "summary": summary,
                        "metadata": metadata,
                    }
                    if task_binding is not None:
                        create_kwargs["task_binding"] = task_binding
                    stored_run, created = self.repository.create_or_get_run(
                        conversation_id,
                        **create_kwargs,
                    )
                    if not created:
                        raise RuntimeError(
                            "non-idempotent run creation returned an existing run"
                        )
                    run_id = str(stored_run["run_id"])
                    record = self._hydrate_record(stored_run)
                    self.journal.create_journal(
                        conversation_id,
                        run_id,
                        canonical_journal_header(record.to_dict()),
                    )

            if task_binding is not None and not self.repository.manages_task_bindings:
                task_service = getattr(self, "task_service", None)
                if task_service is None:
                    await self._discard_cached_run(run_id)
                    raise RuntimeError("task service is required for bound runs")
                try:
                    await task_service.bind_in_memory_run(run_id, task_binding)
                except Exception:
                    await self._discard_cached_run(run_id)
                    raise
            if created_by_run_id:
                await self._append_child_started_event(created_by_run_id, record)
            return deepcopy(record)
        except BaseException:
            if run_id is not None:
                await asyncio.shield(
                    self._interrupt_committed_creation(
                        run_id,
                        "run creation interrupted before publication",
                    )
                )
            raise

    def _ensure_creation_admitted_locked(self) -> None:
        if self._closing:
            raise RunManagerClosingError("run manager is closing")

    def validate_run_references(
        self,
        conversation_id: str,
        *,
        anchor_node_id: Optional[str] = None,
        created_by_run_id: Optional[str] = None,
        cancellation_parent_run_id: Optional[str] = None,
    ) -> None:
        self.repository.validate_run_references(
            conversation_id,
            anchor_node_id=anchor_node_id,
            created_by_run_id=created_by_run_id,
            cancellation_parent_run_id=cancellation_parent_run_id,
        )

    def _assert_target_available_locked(self, target_node_id: Optional[str]) -> None:
        if not target_node_id:
            return
        existing = self._writers_by_node.get(target_node_id)
        if existing:
            existing_record = self._runs.get(existing)
            if existing_record and existing_record.status not in FINISHED_RUN_STATUSES:
                raise RunWriterConflictError(
                    f"target node {target_node_id} already has active writer {existing}"
                )
    def _forget_cached_run_locked(self, run_id: str) -> None:
        self._runs.pop(run_id, None)
        self._events.pop(run_id, None)
        self._event_sequences.pop(run_id, None)
        for signal in self._subscribers.pop(run_id, set()):
            signal.set()
        self._stop_events.pop(run_id, None)
        self._terminal_journal_indexes.pop(run_id, None)
        for target_node_id, writer_run_id in list(self._writers_by_node.items()):
            if writer_run_id == run_id:
                self._writers_by_node.pop(target_node_id, None)

    def _run_subscriber_signals_locked(self, run_id: str) -> list[asyncio.Event]:
        return list(self._subscribers.get(run_id, set()))
    def _idempotent_run_locked(
        self,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> Optional[RunRecord]:
        stored = self.repository.get_run_by_idempotency_key(idempotency_key)
        if stored is None:
            return None
        run_id = str(stored.get("run_id") or stored.get("id"))
        stored_fingerprint = str(stored.get("request_fingerprint") or "")
        if stored_fingerprint != request_fingerprint:
            raise RunIdempotencyConflictError(run_id)
        record = self._hydrate_record(stored)
        self._ensure_events_loaded_locked(run_id)
        return record

    async def get_idempotent_run(
        self,
        *,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> Optional[RunRecord]:
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise ValueError("idempotency key is required")
        if not isinstance(request_fingerprint, str) or not request_fingerprint:
            raise ValueError("request fingerprint is required")
        async with self._lock:
            record = self._idempotent_run_locked(
                idempotency_key,
                request_fingerprint,
            )
            return deepcopy(record) if record is not None else None

    async def reserve_or_get_run(
        self,
        *,
        conversation_id: str,
        kind: RunKind | str,
        idempotency_key: str,
        request_fingerprint: str,
        anchor_node_id: Optional[str] = None,
        target_node_id: Optional[str] = None,
        created_by_run_id: Optional[str] = None,
        cancellation_parent_run_id: Optional[str] = None,
        summary: str = "",
        metadata: Optional[Dict[str, Any]] = None,
        task_binding: Optional[Dict[str, Any]] = None,
        on_reserved: Optional[Callable[[str], None]] = None,
    ) -> tuple[RunRecord, bool]:
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise ValueError("idempotency key is required")
        if not isinstance(request_fingerprint, str) or not request_fingerprint:
            raise ValueError("request fingerprint is required")
        run_kind = kind if isinstance(kind, RunKind) else RunKind(str(kind))
        canonical_journal_context(run_kind, metadata)
        run_id: str | None = None
        created = False
        try:
            async with self._lock:
                self._ensure_creation_admitted_locked()
                existing = self._idempotent_run_locked(
                    idempotency_key,
                    request_fingerprint,
                )
                if existing is not None:
                    return deepcopy(existing), False

                self._assert_target_available_locked(target_node_id)
                create_kwargs: Dict[str, Any] = {
                    "kind": run_kind.value,
                    "idempotency_key": idempotency_key,
                    "request_fingerprint": request_fingerprint,
                    "anchor_node_id": anchor_node_id,
                    "target_node_id": target_node_id,
                    "created_by_run_id": created_by_run_id,
                    "cancellation_parent_run_id": cancellation_parent_run_id,
                    "summary": summary,
                    "metadata": metadata,
                }
                if task_binding is not None:
                    create_kwargs["task_binding"] = task_binding
                stored, created = self.repository.create_or_get_run(
                    conversation_id,
                    **create_kwargs,
                )
                run_id = str(stored["run_id"])
                if (
                    str(stored.get("request_fingerprint") or "")
                    != request_fingerprint
                ):
                    raise RunIdempotencyConflictError(run_id)
                if created and on_reserved is not None:
                    on_reserved(run_id)
                record = self._hydrate_record(stored)
                if not created:
                    self._ensure_events_loaded_locked(run_id)
                    return deepcopy(record), False
                self.journal.create_journal(
                    conversation_id,
                    run_id,
                    canonical_journal_header(record.to_dict()),
                )

            if task_binding is not None and not self.repository.manages_task_bindings:
                task_service = getattr(self, "task_service", None)
                if task_service is None:
                    await self._discard_cached_run(run_id)
                    raise RuntimeError("task service is required for bound runs")
                try:
                    await task_service.bind_in_memory_run(run_id, task_binding)
                except Exception:
                    await self._discard_cached_run(run_id)
                    raise

            if created_by_run_id:
                await self._append_child_started_event(created_by_run_id, record)
            return deepcopy(record), True
        except BaseException:
            if created and run_id is not None:
                await asyncio.shield(
                    self._interrupt_committed_creation(
                        run_id,
                        "run reservation interrupted before publication",
                    )
                )
            raise

    async def _discard_cached_run(self, run_id: str) -> None:
        async with self._lock:
            record = self._runs.get(run_id)
            if record is not None:
                self.journal.delete_journal(record.conversation_id, run_id)
            self._forget_cached_run_locked(run_id)
            delete_run = getattr(self.repository, "delete_run", None)
            if delete_run is not None:
                delete_run(run_id)

    async def _interrupt_committed_creation(
        self,
        run_id: str,
        reason: str,
    ) -> None:
        try:
            async with self._lock:
                record = self._runs.get(run_id)
                stored = self.repository.get_run(run_id)
                if stored is None:
                    return
                if record is None:
                    record = self._hydrate_record(stored)
                if record.status in FINISHED_RUN_STATUSES:
                    return
                # 创建未发布即中断：丢弃该 run 尚未发布的内存事件。
                self._events[run_id] = []
        except Exception:
            await self._finish_unhydrated_creation(run_id, reason)
            return
        try:
            await self.finish_run(
                run_id,
                RunStatus.INTERRUPTED,
                reason,
            )
        except Exception:
            await self._finish_unhydrated_creation(run_id, reason)

    async def _finish_unhydrated_creation(
        self,
        run_id: str,
        reason: str,
    ) -> None:
        stored = self.repository.get_run(run_id)
        if stored is None:
            return
        live_events = self.journal.read_events(
            str(stored["conversation_id"]),
            run_id,
        )
        timeline_snapshot, terminal_event = build_terminal_snapshot(
            stored,
            live_events,
            RunStatus.INTERRUPTED.value,
            reason,
        )
        persisted = self.repository.finish_run(
            run_id,
            RunStatus.INTERRUPTED.value,
            reason,
            timeline_snapshot=timeline_snapshot,
            terminal_event=terminal_event,
        )
        self.journal.delete_journal(str(stored["conversation_id"]), run_id)
        try:
            persisted_events = self.repository.read_events(run_id, 0)
        except Exception:
            persisted_events = []

        signals: list[asyncio.Event] = []
        snapshot: RunRecord | None = None
        async with self._lock:
            record = self._runs.get(run_id)
            if record is not None:
                record.status = RunStatus(str(persisted["status"]))
                record.finished_at = (
                    float(persisted["finished_at"])
                    if persisted.get("finished_at") is not None
                    else time()
                )
                record.updated_at = float(
                    persisted.get("updated_at") or record.finished_at
                )
                record.event_count = int(
                    persisted.get("event_count") or record.event_count
                )
                record.metadata = dict(
                    persisted.get("metadata") or record.metadata
                )
                if (
                    record.target_node_id
                    and self._writers_by_node.get(record.target_node_id) == run_id
                ):
                    self._writers_by_node.pop(record.target_node_id, None)
                snapshot = deepcopy(record)
                signals = self._run_subscriber_signals_locked(run_id)
            if persisted_events:
                self._events[run_id] = [
                    {
                        "run_id": event["run_id"],
                        "event_index": event["event_index"],
                        "payload": deepcopy(event["payload"]),
                        "created_at": event["created_at"],
                    }
                    for event in persisted_events
                ]

        for signal in signals:
            signal.set()
        if snapshot is not None:
            snapshot_dict = snapshot.to_dict()
            for listener in list(self._finish_listeners):
                listener(snapshot_dict)

    async def _append_child_started_event(self, created_by_run_id: str, child: RunRecord) -> None:
        parent = self.get_run(created_by_run_id)
        if (
            not parent
            or RunStatus(str(parent["status"])) in FINISHED_RUN_STATUSES
        ):
            return
        payload: Dict[str, Any] = {
            "child_run_id": child.run_id,
            "kind": child.kind.value,
            "summary": child.summary,
            "created_at": child.created_at,
        }
        if child.anchor_node_id:
            payload["anchor_node_id"] = child.anchor_node_id
        if child.target_node_id:
            payload["target_node_id"] = child.target_node_id
        await self.append_event(
            created_by_run_id,
            canonical_run_event("child_run_started", payload),
        )

    async def bind_anchor_node(self, run_id: str, anchor_node_id: str) -> RunRecord:
        async with self._lock:
            record = self._require_run_locked(run_id)
            if record.anchor_node_id == anchor_node_id:
                return deepcopy(record)
            persisted = self.repository.update_anchor_node(run_id, anchor_node_id)
            record.anchor_node_id = anchor_node_id
            record.updated_at = float((persisted or {}).get("updated_at") or time())
            snapshot = deepcopy(record)
        await self.append_event(
            run_id,
            canonical_run_event("run_anchor_bound", {
                "anchor_node_id": anchor_node_id,
            }),
        )
        return snapshot

    async def bind_target_node(self, run_id: str, target_node_id: str) -> RunRecord:
        async with self._lock:
            record = self._require_run_locked(run_id)
            if record.target_node_id == target_node_id:
                return deepcopy(record)
            previous_writer = self._writers_by_node.get(target_node_id)
            self._acquire_writer_locked(target_node_id, run_id)
            try:
                persisted = self.repository.update_target_node(run_id, target_node_id)
            except Exception:
                if previous_writer is None:
                    if self._writers_by_node.get(target_node_id) == run_id:
                        self._writers_by_node.pop(target_node_id, None)
                else:
                    self._writers_by_node[target_node_id] = previous_writer
                raise
            if record.target_node_id and self._writers_by_node.get(record.target_node_id) == run_id:
                self._writers_by_node.pop(record.target_node_id, None)
            record.target_node_id = target_node_id
            record.updated_at = float((persisted or {}).get("updated_at") or time())
            snapshot = deepcopy(record)
        await self.append_event(
            run_id,
            canonical_run_event("run_target_bound", {
                "target_node_id": target_node_id,
            }),
        )
        return snapshot

    async def update_cancellation_parent(
        self,
        run_id: str,
        cancellation_parent_run_id: Optional[str],
    ) -> RunRecord:
        async with self._lock:
            record = self._require_run_locked(run_id)
            if record.cancellation_parent_run_id == cancellation_parent_run_id:
                return deepcopy(record)
            persisted = self.repository.update_cancellation_parent(
                run_id,
                cancellation_parent_run_id,
            )
            record.cancellation_parent_run_id = cancellation_parent_run_id
            record.updated_at = float((persisted or {}).get("updated_at") or time())
            snapshot = deepcopy(record)
        await self.append_event(
            run_id,
            canonical_run_event("run_cancellation_parent_updated", {
                "parent_run_id": cancellation_parent_run_id,
            }),
        )
        return snapshot

    async def append_event(
        self,
        run_id: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any] | None:
        payloads = await self.append_events(run_id, [payload])
        return payloads[0] if payloads else None

    async def close(self) -> None:
        async with self._lock:
            self._closing = True

    def _append_events_locked(
        self,
        record: RunRecord,
        payloads: list[Dict[str, Any]],
    ) -> tuple[list[Dict[str, Any]], list[Dict[str, Any]]]:
        run_id = record.run_id
        if (
            record.status in FINISHED_RUN_STATUSES
            or run_id in self._terminal_journal_indexes
        ):
            raise RuntimeError(f"run {run_id} no longer accepts stream events")
        sequence = deepcopy(self._event_sequences.get(run_id))
        if sequence is None:
            sequence = RunEventSequence(kind=record.kind.value)
            for current in self._events.get(run_id, []):
                sequence.append(encode_event_row(current["payload"]))
        if sequence.next_index != record.event_count:
            raise RuntimeError(f"run {run_id} event sequence is not loaded")

        returned_payloads: list[Dict[str, Any]] = []
        journal_events: list[Dict[str, Any]] = []
        created_at = time()
        for offset, item in enumerate(payloads):
            event_index = record.event_count + offset
            payload = indexed_run_event(event_index, item)
            sequence.append(encode_event_row(payload))
            event = {
                "run_id": run_id,
                "event_index": event_index,
                "payload": payload,
                "created_at": created_at,
            }
            returned_payloads.append(payload)
            journal_events.append(event)
        record.event_count += len(journal_events)
        record.updated_at = created_at
        self._events.setdefault(run_id, []).extend(journal_events)
        self._event_sequences[run_id] = sequence
        return returned_payloads, journal_events

    def _write_journal_events_locked(
        self,
        record: RunRecord,
        events: list[Dict[str, Any]],
    ) -> None:
        for event in events:
            self.journal.append_event(
                record.conversation_id,
                record.run_id,
                event["payload"],
            )

    async def append_events(self, run_id: str, payloads: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
        payloads = [
            payload
            for payload in payloads
            if not is_empty_timeline_delta(payload)
        ]
        if not payloads:
            return []
        profiler = get_profiler()
        signals: list[asyncio.Event] = []
        with profiler.span(
            "run.append_event" if len(payloads) == 1 else "run.append_events",
            run_id=run_id,
            batch_size=len(payloads),
            status=payloads[-1].get("status"),
            event_type=payloads[-1].get("event_type"),
        ):
            async with self._lock:
                record = self._require_run_locked(run_id)
                returned_payloads, journal_events = self._append_events_locked(
                    record,
                    payloads,
                )
                self._write_journal_events_locked(record, journal_events)
                signals = self._run_subscriber_signals_locked(run_id)
        for signal in signals:
            signal.set()
        return returned_payloads

    async def subscribe(self, run_id: str, from_event: int = 0) -> AsyncIterator[Dict[str, Any]]:
        profiler = get_profiler()
        index = max(0, int(from_event or 0))
        replayed = 0
        waited = 0
        async with self._lock:
            record = self._runs.get(run_id) or self._hydrate_run_locked(run_id)
            if not record:
                raise RunNotFoundError(run_id)
            if record.status in FINISHED_RUN_STATUSES:
                profiler.mark("run.subscribe.done", run_id=run_id, from_event=from_event, replayed=0, waited=0)
                return
        while True:
            signal: asyncio.Event | None = None
            with profiler.span("run.subscribe.poll", run_id=run_id, from_event=from_event):
                async with self._lock:
                    record = self._runs.get(run_id) or self._hydrate_run_locked(run_id)
                    if not record:
                        raise RunNotFoundError(run_id)
                    self._ensure_events_loaded_locked(run_id)
                    events = self._events.setdefault(run_id, [])
                    finished = record.status in FINISHED_RUN_STATUSES
                    if index < len(events):
                        event = events[index]
                        index += 1
                        payload = deepcopy(event["payload"])
                    elif finished:
                        break
                    else:
                        signal = asyncio.Event()
                        self._subscribers.setdefault(run_id, set()).add(signal)
                        payload = None
            if payload is not None:
                replayed += 1
                yield payload
                continue
            if signal is not None:
                waited += 1
                try:
                    await signal.wait()
                finally:
                    async with self._lock:
                        subscribers = self._subscribers.get(run_id)
                        if subscribers is not None:
                            subscribers.discard(signal)
                            if not subscribers:
                                self._subscribers.pop(run_id, None)
        profiler.mark("run.subscribe.done", run_id=run_id, from_event=from_event, replayed=replayed, waited=waited)

    async def wait_for_terminal_result(
        self,
        run_id: str,
        *,
        timeout: Optional[float] = None,
    ) -> TerminalRunResult:
        async def wait() -> TerminalRunResult:
            next_index = 0
            while True:
                run = self.get_run(run_id)
                if not run:
                    raise RunNotFoundError(run_id)
                if RunStatus(str(run.get("status"))) in FINISHED_RUN_STATUSES:
                    break
                async for payload in self.subscribe(run_id, next_index):
                    event_index = payload.get("event_index")
                    if isinstance(event_index, int):
                        next_index = max(next_index, event_index + 1)
                    else:
                        next_index += 1
                    if payload.get("event_type") == "run_finished":
                        break

            run = self.get_run(run_id) or {}
            snapshot = self.repository.get_timeline_snapshot(run_id) or {}
            return terminal_run_result(run, snapshot)

        if timeout is not None:
            return await asyncio.wait_for(wait(), timeout=timeout)
        return await wait()

    async def finish_run(
        self,
        run_id: str,
        status: RunStatus | str = RunStatus.COMPLETED,
        error: Optional[str] = None,
        *,
        _notify_listeners: bool = True,
    ) -> RunRecord:
        profiler = get_profiler()
        run_status = status if isinstance(status, RunStatus) else RunStatus(str(status))
        if run_status not in FINISHED_RUN_STATUSES:
            raise ValueError(f"finish_run requires finished status, got {run_status}")
        with profiler.span(
            "run.finish",
            run_id=run_id,
            status=run_status.value,
            has_error=bool(error),
        ):
            async with self._lock:
                record = self._require_run_locked(run_id)
                if record.status in FINISHED_RUN_STATUSES:
                    return deepcopy(record)
                live_events = list(self._events.get(run_id) or [])
                timeline_snapshot, terminal_payload = build_terminal_snapshot(
                    record.to_dict(),
                    [event["payload"] for event in live_events],
                    run_status.value,
                    error,
                )
                terminal_index = int(timeline_snapshot["revision"]) - 1
                terminal_finished_at = time()
                if run_id in self._terminal_journal_indexes:
                    existing_terminal = self.journal.read_events(
                        record.conversation_id,
                        run_id,
                    )[-1]["payload"]
                    terminal_finished_at = float(
                        existing_terminal.get("finished_at") or terminal_finished_at
                    )
                terminal_payload["finished_at"] = terminal_finished_at
                self.journal.append_terminal_event(
                    record.conversation_id,
                    run_id,
                    terminal_payload,
                )
                self._terminal_journal_indexes[run_id] = terminal_index

                if not self.repository.manages_task_bindings:
                    task_service = getattr(self, "task_service", None)
                    if task_service is not None:
                        finished_at = time()
                        proposed_run = record.to_dict()
                        proposed_run.update({
                            "status": run_status.value,
                            "finished_at": finished_at,
                            "updated_at": finished_at,
                        })
                        task_outcome = await task_service.handle_run_finished(
                            proposed_run
                        )
                        if task_outcome is not None:
                            self.repository.merge_metadata(
                                run_id,
                                {"task_outcome": task_outcome.public_dict()},
                            )

                persisted_run = self.repository.finish_run(
                    run_id,
                    run_status.value,
                    error,
                    timeline_snapshot=timeline_snapshot,
                    terminal_event=terminal_payload,
                    finished_at=terminal_finished_at,
                )
                persisted_events = self.repository.read_events(
                    run_id,
                    terminal_index,
                )
                persisted_status = RunStatus(
                    str(persisted_run.get("status") or run_status.value)
                )
                if persisted_status not in FINISHED_RUN_STATUSES:
                    raise RuntimeError(f"repository did not finish run {run_id}")
                if len(persisted_events) != 1:
                    raise RuntimeError(
                        f"repository did not preserve one terminal event for run {run_id}"
                    )
                persisted_event = persisted_events[0]
                if (
                    int(persisted_event["event_index"]) != terminal_index
                    or str(persisted_event["payload"].get("event_type") or "") != "run_finished"
                ):
                    raise RuntimeError(f"repository terminal event is invalid for run {run_id}")

                record.status = persisted_status
                record.finished_at = float(persisted_run.get("finished_at") or time())
                record.updated_at = float(
                    persisted_run.get("updated_at") or record.finished_at
                )
                record.metadata = dict(
                    persisted_run.get("metadata") or record.metadata
                )
                record.event_count = int(persisted_run["event_count"])
                if record.event_count != int(timeline_snapshot["revision"]):
                    raise RuntimeError(
                        f"repository snapshot revision mismatch for run {run_id}"
                    )
                if (
                    record.target_node_id
                    and self._writers_by_node.get(record.target_node_id) == run_id
                ):
                    self._writers_by_node.pop(record.target_node_id, None)
                event = {
                    "run_id": run_id,
                    "event_index": persisted_event["event_index"],
                    "payload": deepcopy(persisted_event["payload"]),
                    "created_at": persisted_event["created_at"],
                }
                self._events.setdefault(run_id, []).append(event)
                snapshot = deepcopy(record)
                signals = self._run_subscriber_signals_locked(run_id)

        snapshot_dict = snapshot.to_dict()
        for signal in signals:
            signal.set()
        if _notify_listeners:
            for listener in list(self._finish_listeners):
                listener(snapshot_dict)
        self.journal.delete_journal(snapshot.conversation_id, run_id)
        return snapshot

    async def request_stop(self, run_id: str) -> bool:
        async with self._lock:
            record = self._runs.get(run_id)
            if (
                not record
                or record.status in FINISHED_RUN_STATUSES
                or run_id in self._terminal_journal_indexes
            ):
                return False
            if record.status == RunStatus.STOPPING:
                self._stop_events.setdefault(run_id, asyncio.Event()).set()
                return True
            previous_status = record.status
            record.status = RunStatus.STOPPING
            record.updated_at = time()
            stop_event = self._stop_events.setdefault(run_id, asyncio.Event())
            stop_event.set()
            if not self.repository.request_stop(run_id):
                record.status = previous_status
                stop_event.clear()
                return False
            persisted_run = self.repository.get_run(run_id) or {}
            record.status = RunStatus(
                str(persisted_run.get("status") or RunStatus.STOPPING.value)
            )
            record.updated_at = float(
                persisted_run.get("updated_at") or time()
            )
            _payloads, journal_events = self._append_events_locked(
                record,
                [canonical_run_event("run_stop_requested", {})],
            )
            self._write_journal_events_locked(record, journal_events)
            signals = self._run_subscriber_signals_locked(run_id)

        for signal in signals:
            signal.set()
        return True
    async def update_status(self, run_id: str, status: RunStatus | str) -> RunRecord:
        run_status = status if isinstance(status, RunStatus) else RunStatus(str(status))
        if run_status in FINISHED_RUN_STATUSES:
            raise ValueError(f"update_status requires non-finished status, got {run_status}")
        async with self._lock:
            record = self._require_run_locked(run_id)
            if record.status in FINISHED_RUN_STATUSES:
                return deepcopy(record)
            if record.status == run_status:
                return deepcopy(record)
            persisted = self.repository.update_status(run_id, run_status.value)
            record.status = RunStatus(str(persisted["status"]))
            record.updated_at = float(persisted.get("updated_at") or time())
            _payloads, journal_events = self._append_events_locked(
                record,
                [canonical_run_event("run_status_changed", {
                    "status": run_status.value,
                })],
            )
            self._write_journal_events_locked(record, journal_events)
            snapshot = deepcopy(record)
            signals = self._run_subscriber_signals_locked(run_id)
        for signal in signals:
            signal.set()
        return snapshot

    async def update_metadata(self, run_id: str, metadata: Dict[str, Any]) -> RunRecord:
        async with self._lock:
            record = self._require_run_locked(run_id)
            persisted = self.repository.merge_metadata(run_id, metadata)
            record.metadata = dict(persisted.get("metadata") or {})
            record.updated_at = float(persisted.get("updated_at") or time())
            return deepcopy(record)
    async def mark_observed(
        self,
        run_id: str,
        *,
        observer_run_id: Optional[str] = None,
        via: str,
    ) -> RunRecord:
        metadata: Dict[str, Any] = {
            "result_observed_at": time(),
            "result_observed_via": via,
        }
        if observer_run_id:
            metadata["result_observed_by_run_id"] = observer_run_id
        updated = await self.update_metadata(run_id, metadata)
        return updated

    def stop_event(self, run_id: str) -> asyncio.Event:
        return self._stop_events.setdefault(run_id, asyncio.Event())

    async def is_stop_requested(self, run_id: str) -> bool:
        return self.stop_event(run_id).is_set()

    def list_active(self, conversation_id: Optional[str] = None) -> list[Dict[str, Any]]:
        return [
            self._normalize_repository_run(run)
            for run in self.repository.list_active(conversation_id)
        ]

    def list_active_cancellation_children(
        self,
        *,
        cancellation_parent_run_id: str,
        conversation_id: Optional[str] = None,
    ) -> list[Dict[str, Any]]:
        return [
            run
            for run in (
                self._normalize_repository_run(item)
                for item in self.repository.list_active(conversation_id)
            )
            if run.get("cancellation_parent_run_id") == cancellation_parent_run_id
        ]

    def list_cached_active_cancellation_children(
        self,
        *,
        cancellation_parent_run_id: str,
        conversation_id: Optional[str] = None,
    ) -> list[Dict[str, Any]]:
        return [
            record.to_dict()
            for record in self._runs.values()
            if record.status not in FINISHED_RUN_STATUSES
            and record.cancellation_parent_run_id == cancellation_parent_run_id
            and (
                conversation_id is None
                or record.conversation_id == conversation_id
            )
        ]

    def list_runs(self, conversation_id: Optional[str] = None) -> list[Dict[str, Any]]:
        return [
            self._normalize_repository_run(run)
            for run in self.repository.list_runs(conversation_id)
        ]

    def active_runs_for_targets(
        self,
        *,
        conversation_id: str,
        target_node_ids: Iterable[str],
    ) -> list[Dict[str, Any]]:
        targets = set(target_node_ids)
        return [
            run
            for run in (
                self._normalize_repository_run(item)
                for item in self.repository.list_active(conversation_id)
            )
            if run.get("target_node_id") in targets
        ]

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        record = self._runs.get(run_id)
        if record:
            return record.to_dict()
        run = self.repository.get_run(run_id)
        if run:
            normalized = self._normalize_repository_run(run)
            if normalized["status"] not in {status.value for status in FINISHED_RUN_STATUSES}:
                self._hydrate_record(run)
            return normalized
        return None

    def read_events(self, run_id: str, from_event: int = 0) -> list[Dict[str, Any]]:
        start = max(0, int(from_event or 0))
        record = self._runs.get(run_id)
        cached = list(self._events.get(run_id, []))
        if record is not None:
            if len(cached) >= record.event_count:
                return [deepcopy(event["payload"]) for event in cached[start:]]
            stored = {
                int(event["event_index"]): {
                    "run_id": event["run_id"],
                    "event_index": event["event_index"],
                    "payload": deepcopy(event["payload"]),
                    "created_at": event["created_at"],
                }
                for event in self.repository.read_events(run_id, 0)
            }
            for event in cached:
                stored[int(event["event_index"])] = event
            merged = [stored[index] for index in sorted(stored) if index >= start]
            return [deepcopy(event["payload"]) for event in merged]
        if not self.get_run(run_id):
            raise RunNotFoundError(run_id)
        return [
            deepcopy(event["payload"])
            for event in self.repository.read_events(run_id, start)
        ]

    def timeline_snapshot(self, run_id: str) -> Dict[str, Any]:
        run = self.get_run(run_id)
        if run is None:
            raise RunNotFoundError(run_id)
        if RunStatus(str(run["status"])) in FINISHED_RUN_STATUSES:
            snapshot = self.repository.get_timeline_snapshot(run_id)
            if snapshot is None:
                raise RuntimeError(f"finished run {run_id} is missing its timeline snapshot")
            validate_terminal_timeline_snapshot(run, snapshot)
            return deepcopy(snapshot)

        events = self.read_events(run_id, 0)
        reducer = RunTimelineReducer(
            run_id,
            conversation_id=run.get("conversation_id"),
            node_id=run.get("target_node_id") or run.get("anchor_node_id"),
            run_kind=run.get("kind"),
            assistant_message_id=f"run-answer:{run_id}",
        )
        for event in events:
            reducer.apply(event)
        revision = (
            max(int(event.get("event_index", -1)) for event in events) + 1
            if events
            else 0
        )
        return reducer.export(revision)

    def _require_run_locked(self, run_id: str) -> RunRecord:
        record = self._runs.get(run_id) or self._hydrate_run_locked(run_id)
        if not record:
            raise RunNotFoundError(run_id)
        return record

    def _acquire_writer_locked(self, target_node_id: str, run_id: str) -> None:
        existing = self._writers_by_node.get(target_node_id)
        if existing and existing != run_id:
            existing_record = self._runs.get(existing)
            if existing_record and existing_record.status not in FINISHED_RUN_STATUSES:
                raise RunWriterConflictError(
                    f"target node {target_node_id} already has active writer {existing}"
                )
        self._writers_by_node[target_node_id] = run_id

    @classmethod
    def recover_incomplete_runs(
        cls,
        repository: RunRepository,
        journal: RunJournal,
    ) -> list[str]:
        """Materialize residual journals and interrupt active runs without one."""
        interrupted_run_ids: list[str] = []
        journal_run_ids: set[str] = set()
        for path in journal.list_run_files():
            rel = path.relative_to(journal.root).parts
            if len(rel) != 3 or rel[1] != "runs":
                continue
            conversation_id = rel[0]
            run_id = rel[2][:-6] if rel[2].endswith(".jsonl") else rel[2]
            journal_run_ids.add(run_id)
            try:
                stored = repository.get_run(run_id)
                if stored is None:
                    journal.delete_journal(conversation_id, run_id)
                    continue
                header, events, final_target = journal.read_timeline(
                    conversation_id,
                    run_id,
                )
                if str(stored.get("conversation_id") or "") != conversation_id:
                    raise ValueError(f"run journal conversation owner mismatch for {run_id}")
                if str(header.get("kind") or "") != str(stored.get("kind") or ""):
                    raise ValueError(f"run journal kind owner mismatch for {run_id}")
                if final_target != (str(stored.get("target_node_id") or "") or None):
                    raise ValueError(f"run journal target owner mismatch for {run_id}")
                tail_payload = (
                    events[-1]["payload"]
                    if events
                    and events[-1]["payload"].get("event_type") == "run_finished"
                    else None
                )
                if stored.get("status") in FINISHED_RUN_STATUSES:
                    if tail_payload is None:
                        raise ValueError(
                            f"finished run {run_id} has a non-terminal residual journal"
                        )
                    revision = int(stored.get("event_count") or 0)
                    terminal_index = int(events[-1]["event_index"])
                    if terminal_index != revision - 1:
                        raise ValueError(
                            f"finished run {run_id} journal revision mismatch"
                        )
                    if str(tail_payload.get("status") or "") != str(
                        stored.get("status") or ""
                    ):
                        raise ValueError(
                            f"finished run {run_id} terminal status mismatch"
                        )
                    sql_events = repository.read_events(run_id, 0)
                    if (
                        len(sql_events) != 1
                        or int(sql_events[0].get("event_index", -1))
                        != revision - 1
                        or sql_events[0]["payload"].get("event_type") != "run_finished"
                    ):
                        raise ValueError(
                            f"finished run {run_id} SQL terminal event mismatch"
                        )
                    sql_terminal = sql_events[0]["payload"]
                    if encode_event_row(sql_terminal) != encode_event_row(tail_payload):
                        raise ValueError(
                            f"finished run {run_id} terminal payload mismatch"
                        )
                    timeline_snapshot = repository.get_timeline_snapshot(run_id)
                    if timeline_snapshot is None:
                        raise ValueError(
                            f"finished run {run_id} is missing its timeline snapshot"
                        )
                    validate_terminal_timeline_snapshot(stored, timeline_snapshot)
                    journal.delete_journal(conversation_id, run_id)
                    continue
                interrupted_on_startup = tail_payload is None
                if interrupted_on_startup:
                    terminal_index = len(events)
                    terminal_payload = indexed_run_event(terminal_index, canonical_run_event(
                        "run_finished",
                        {
                        "status": RunStatus.INTERRUPTED.value,
                        "error": "interrupted on startup",
                        "finished_at": time(),
                        },
                    ))
                    journal.append_terminal_event(
                        conversation_id,
                        run_id,
                        terminal_payload,
                    )
                    tail_payload = terminal_payload
                terminal_index = len(events)
                if events and events[-1]["payload"].get("event_type") == "run_finished":
                    terminal_index -= 1
                    process_events = events[:-1]
                else:
                    process_events = events
                terminal_status = str(
                    tail_payload.get("status") or RunStatus.INTERRUPTED.value
                )
                timeline_snapshot, terminal_event = build_terminal_snapshot(
                    {**stored, "event_count": terminal_index},
                    [event["payload"] for event in process_events],
                    terminal_status,
                    str(tail_payload.get("error") or "") or None,
                )
                repository.finish_run(
                    run_id,
                    terminal_status,
                    str(tail_payload.get("error") or "") or None,
                    timeline_snapshot=timeline_snapshot,
                    terminal_event=terminal_event,
                    finished_at=float(tail_payload.get("finished_at") or time()),
                )
                if interrupted_on_startup:
                    interrupted_run_ids.append(run_id)
                journal.delete_journal(conversation_id, run_id)
            except Exception:
                logger.exception("recover journal events failed for %s", path)
        for stored in repository.list_active():
            run_id = str(stored["run_id"])
            if run_id in journal_run_ids:
                continue
            error = "interrupted on startup"
            timeline_snapshot, terminal_event = build_terminal_snapshot(
                stored,
                [],
                RunStatus.INTERRUPTED.value,
                error,
            )
            repository.finish_run(
                run_id,
                RunStatus.INTERRUPTED.value,
                error,
                timeline_snapshot=timeline_snapshot,
                terminal_event=terminal_event,
            )
            interrupted_run_ids.append(run_id)
        return interrupted_run_ids

    def _hydrate_active_runs(self) -> None:
        for run in self.repository.list_active():
            self._hydrate_record(run)

    def _hydrate_run_locked(self, run_id: str) -> Optional[RunRecord]:
        run = self.repository.get_run(run_id)
        if not run:
            return None
        return self._hydrate_record(run)

    def _hydrate_record(self, run: Dict[str, Any]) -> RunRecord:
        run_id = str(run.get("run_id") or run.get("id"))
        existing = self._runs.get(run_id)
        status = RunStatus(str(run.get("status") or RunStatus.RUNNING.value))
        kind = RunKind(str(run.get("kind") or RunKind.CHAT.value))
        if existing:
            existing.status = status
            existing.event_count = int(run.get("event_count") or existing.event_count or 0)
            existing.updated_at = float(run.get("updated_at") or existing.updated_at)
            existing.finished_at = (
                float(run["finished_at"]) if run.get("finished_at") is not None else None
            )
            existing.metadata = dict(run.get("metadata") or {})
            record = existing
        else:
            record = RunRecord(
                run_id=run_id,
                conversation_id=str(run.get("conversation_id") or ""),
                kind=kind,
                status=status,
                anchor_node_id=run.get("anchor_node_id"),
                target_node_id=run.get("target_node_id"),
                created_by_run_id=run.get("created_by_run_id"),
                cancellation_parent_run_id=run.get("cancellation_parent_run_id"),
                summary=str(run.get("summary") or ""),
                event_count=int(run.get("event_count") or 0),
                metadata=dict(run.get("metadata") or {}),
                created_at=float(run.get("created_at") or time()),
                updated_at=float(run.get("updated_at") or time()),
                finished_at=(
                    float(run["finished_at"]) if run.get("finished_at") is not None else None
                ),
            )
            self._runs[run_id] = record
            self._subscribers.setdefault(run_id, set())
            self._stop_events.setdefault(run_id, asyncio.Event())
        if record.target_node_id and record.status not in FINISHED_RUN_STATUSES:
            self._writers_by_node[record.target_node_id] = run_id
        return record

    def _ensure_events_loaded_locked(self, run_id: str) -> None:
        record = self._runs.get(run_id)
        if not record:
            return
        cached = self._events.get(run_id)
        if cached is not None and len(cached) >= record.event_count:
            return
        loaded = [
            {
                "run_id": event["run_id"],
                "event_index": event["event_index"],
                "payload": deepcopy(event["payload"]),
                "created_at": event["created_at"],
            }
            for event in self.repository.read_events(run_id, 0)
        ]
        if cached:
            merged = {int(event["event_index"]): event for event in loaded}
            for event in cached:
                merged[int(event["event_index"])] = event
            loaded = [merged[index] for index in sorted(merged)]
        self._events[run_id] = loaded

    def _normalize_repository_run(self, run: Dict[str, Any]) -> Dict[str, Any]:
        data = dict(run)
        data["run_id"] = str(data.get("run_id") or data.get("id"))
        data["kind"] = str(data.get("kind") or RunKind.CHAT.value)
        data["status"] = str(data.get("status") or RunStatus.RUNNING.value)
        data["created_by_run_id"] = data.get("created_by_run_id") or None
        data["cancellation_parent_run_id"] = data.get("cancellation_parent_run_id") or None
        data["metadata"] = dict(data.get("metadata") or {})
        return public_run_dict(data)
