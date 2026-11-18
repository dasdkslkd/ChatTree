from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import uuid
from copy import deepcopy
from time import time
from typing import Any, AsyncIterator, Callable, Dict, Iterable, Optional

from backend.core.persistence.blob_store import BlobStore
from backend.core.perf import get_profiler
from backend.core.config.types import DEFAULT_SUBAGENT_CONCURRENCY_LIMIT

from .events import (
    RECORD_TYPES,
    TRANSIENT_EVENT_TYPES,
    canonical_journal_context,
    canonical_run_event,
    canonical_run_opened,
    canonical_run_record,
    indexed_stream_event,
)
from .idempotency import RunIdempotencyConflictError, RunReferenceNotFoundError
from .journal import RunJournal
from .projector import project_run, resolve_text, terminal_result
from .projector import store_text as store_journal_text
from .public import public_run_dict
from .repository import MemoryRunRepository, RunRepository
from .types import FINISHED_RUN_STATUSES, RETRYABLE_RUN_STATUSES, RunKind, RunRecord, RunStatus, TerminalRunResult


logger = logging.getLogger(__name__)


class RunNotFoundError(Exception):
    pass


class RunWriterConflictError(Exception):
    pass


class RunManagerClosingError(RuntimeError):
    pass


class SubagentConcurrencyLimitError(RuntimeError):
    def __init__(self, provider_id: str, limit: int) -> None:
        super().__init__(f"供应商 {provider_id} 的子代理并发已达上限（{limit}）")
        self.provider_id = provider_id
        self.limit = limit


class RunManager:
    """活动运行、实时订阅和 V3 权威日志的唯一协调者。"""

    def __init__(
        self,
        journal: Optional[RunJournal] = None,
        repository: Optional[RunRepository] = None,
    ) -> None:
        self.repository: RunRepository = repository or MemoryRunRepository()
        persistence = getattr(self.repository, "persistence", None)
        self.journal = journal or RunJournal(
            persistence.home / "conversations" if persistence is not None else None
        )
        self.task_service: Any = None
        self.conversation_execution: Any = None
        self._runs: dict[str, RunRecord] = {}
        self._events: dict[str, sqlite3.Connection] = {}
        self._subscribers: dict[str, set[asyncio.Event]] = {}
        self._writers_by_node: dict[str, str] = {}
        self._stop_events: dict[str, asyncio.Event] = {}
        self._finish_listeners: list[Callable[[dict[str, Any]], None]] = []
        self._metadata_overlays: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._closing = False
        self.subagent_concurrency_limits: dict[str, int] = {}
        self._hydrate_active_runs()

    def add_finish_listener(self, listener: Callable[[dict[str, Any]], None]) -> None:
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
        metadata: Optional[dict[str, Any]] = None,
        task_binding: Optional[dict[str, Any]] = None,
        notification_binding: Optional[dict[str, str]] = None,
        initial_records: Optional[list[dict[str, Any]]] = None,
        create_target_node: bool = False,
        focus_target_node: bool = True,
    ) -> RunRecord:
        record, created = await self._create_or_get(
            conversation_id=conversation_id,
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
            notification_binding=notification_binding,
            initial_records=initial_records,
            create_target_node=create_target_node,
            focus_target_node=focus_target_node,
        )
        if not created:
            raise RuntimeError("non-idempotent run creation returned an existing run")
        return record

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
        metadata: Optional[dict[str, Any]] = None,
        task_binding: Optional[dict[str, Any]] = None,
        notification_binding: Optional[dict[str, str]] = None,
        initial_records: Optional[list[dict[str, Any]]] = None,
        create_target_node: bool = False,
        focus_target_node: bool = True,
        on_reserved: Optional[Callable[[str], None]] = None,
    ) -> tuple[RunRecord, bool]:
        if not idempotency_key or not request_fingerprint:
            raise ValueError("idempotency key and request fingerprint are required")
        existing = await self.get_idempotent_run(
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
        )
        if existing is not None:
            return existing, False
        record, created = await self._create_or_get(
            conversation_id=conversation_id,
            kind=kind,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
            anchor_node_id=anchor_node_id,
            target_node_id=target_node_id,
            created_by_run_id=created_by_run_id,
            cancellation_parent_run_id=cancellation_parent_run_id,
            summary=summary,
            metadata=metadata,
            task_binding=task_binding,
            notification_binding=notification_binding,
            initial_records=initial_records,
            create_target_node=create_target_node,
            focus_target_node=focus_target_node,
        )
        if created and on_reserved is not None:
            on_reserved(record.run_id)
        return record, created

    async def _create_or_get(
        self,
        *,
        conversation_id: str,
        kind: RunKind | str,
        idempotency_key: str | None,
        request_fingerprint: str | None,
        anchor_node_id: str | None,
        target_node_id: str | None,
        created_by_run_id: str | None,
        cancellation_parent_run_id: str | None,
        summary: str,
        metadata: dict[str, Any] | None,
        task_binding: dict[str, Any] | None,
        notification_binding: dict[str, str] | None,
        initial_records: list[dict[str, Any]] | None,
        create_target_node: bool,
        focus_target_node: bool,
    ) -> tuple[RunRecord, bool]:
        run_kind = kind if isinstance(kind, RunKind) else RunKind(str(kind))
        if run_kind == RunKind.CHAT and self.conversation_execution is not None:
            metadata = self.conversation_execution.bind_start_context(conversation_id, anchor_node_id, dict(metadata or {}))
        context = canonical_journal_context(run_kind, metadata)
        persistence = getattr(self.repository, "persistence", None)
        settings_row = None
        if persistence is not None:
            with persistence.connect() as conn:
                settings_row = conn.execute("SELECT settings_json FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
        if settings_row:
            settings = json.loads(settings_row[0] or "{}")
            if settings.get("supervised"):
                from .start_service import RunStartValidationError
                expected_permission = "full_allow" if settings.get("sidebar_parent_id") else "auto_approve"
                if run_kind not in {RunKind.CHAT, RunKind.COMMAND} or (settings.get("sidebar_parent_id") and run_kind == RunKind.COMMAND):
                    raise RunStartValidationError("实验模式只能运行固定的监督、执行和所属命令")
                if run_kind == RunKind.CHAT and context["permission_mode"] != expected_permission:
                    raise RunStartValidationError("实验会话的角色权限不可改变")
                if run_kind == RunKind.CHAT and not settings.get("sidebar_parent_id") and (metadata or {}).get("trigger") != "supervision":
                    raise RunStartValidationError("实验执行者只能由监督者派发单轮消息启动")
                if create_target_node:
                    with persistence.connect() as conn:
                        if conn.execute("SELECT 1 FROM nodes WHERE conversation_id = ? AND parent_id = ?", (conversation_id, anchor_node_id)).fetchone():
                            raise RunStartValidationError("实验模式只允许线性追加，不能从历史节点创建分支")
        profiler = get_profiler()
        with profiler.span(
            "run.create",
            conversation_id=conversation_id,
            kind=run_kind.value,
            anchor_node_id=anchor_node_id,
            target_node_id=target_node_id,
            created_by_run_id=created_by_run_id,
        ):
            async with self._lock:
                self._ensure_creation_admitted_locked(run_kind, metadata)
                if self.repository.is_conversation_deleted(conversation_id):
                    raise RunReferenceNotFoundError("conversation_id", conversation_id)
                self._assert_target_available_locked(target_node_id)
                run_id = f"run_{uuid.uuid4().hex}"
                created_at = time()
                draft = {
                    "run_id": run_id,
                    "conversation_id": conversation_id,
                    "kind": run_kind.value,
                    "anchor_node_id": anchor_node_id,
                    "target_node_id": target_node_id,
                    "created_by_run_id": created_by_run_id,
                    "cancellation_parent_run_id": cancellation_parent_run_id,
                    "summary": summary,
                    "metadata": dict(metadata or {}),
                    "idempotency_key": idempotency_key,
                    "request_fingerprint": request_fingerprint,
                    "created_at": created_at,
                }
                opened_record = canonical_run_opened(draft)
                journal_records = [opened_record, *(initial_records or [])]
                decoded = self.journal.create_journal(
                    conversation_id,
                    run_id,
                    journal_records,
                )
                opened_payload = self._payload_only(decoded[0])
                try:
                    stored, created = self.repository.create_or_get_run(
                        conversation_id,
                        run_id=run_id,
                        journal_key=self.journal.journal_key(conversation_id, run_id),
                        opened=opened_payload,
                        task_binding=task_binding,
                        notification_binding=notification_binding,
                        create_target_node=create_target_node,
                        focus_target_node=focus_target_node,
                    )
                except BaseException:
                    # 先有日志后有骨架是 V3 的恢复边界；SQL 失败时保留孤立日志。
                    raise
                if not created:
                    self.journal.delete_journal(conversation_id, run_id)
                    existing_id = str(stored.get("run_id") or stored.get("id"))
                    return self._hydrate_repository_run(existing_id, stored), False
                record = self._record_from_opened(run_id, conversation_id, opened_payload)
                self._runs[run_id] = record
                self._events[run_id] = self.journal.open_stream()
                self._subscribers.setdefault(run_id, set())
                self._stop_events.setdefault(run_id, asyncio.Event())
                if target_node_id:
                    self._writers_by_node[target_node_id] = run_id
                for item in decoded[1:]:
                    self._apply_record(record, item)

        if task_binding is not None and not self.repository.manages_task_bindings:
            if self.task_service is None:
                raise RuntimeError("task service is required for bound runs")
            await self.task_service.bind_in_memory_run(run_id, task_binding)
        if created_by_run_id:
            await self._append_child_started_record(created_by_run_id, record)
        return deepcopy(record), True

    async def get_idempotent_run(
        self,
        *,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> RunRecord | None:
        stored = self.repository.get_run_by_idempotency_key(idempotency_key)
        if stored is None:
            return None
        run_id = str(stored.get("run_id") or stored.get("id"))
        if str(stored.get("request_fingerprint") or "") != request_fingerprint:
            raise RunIdempotencyConflictError(run_id)
        async with self._lock:
            return deepcopy(self._hydrate_repository_run(run_id, stored))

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

    async def bind_anchor_node(self, run_id: str, anchor_node_id: str) -> RunRecord:
        async with self._lock:
            record = self._require_run_locked(run_id)
            if record.anchor_node_id == anchor_node_id:
                return deepcopy(record)
        await self.append_event(
            run_id,
            canonical_run_event(
                "run_anchor_bound",
                {"anchor_node_id": anchor_node_id, "bound_at": time()},
            ),
        )
        return deepcopy(self._runs[run_id])

    async def bind_target_node(self, run_id: str, target_node_id: str) -> RunRecord:
        async with self._lock:
            record = self._require_run_locked(run_id)
            if record.target_node_id == target_node_id:
                return deepcopy(record)
            self._acquire_writer_locked(target_node_id, run_id)
        await self.append_event(
            run_id,
            canonical_run_event(
                "run_target_bound",
                {"target_node_id": target_node_id, "bound_at": time()},
            ),
        )
        bind_node = getattr(self.repository, "bind_node", None)
        if callable(bind_node):
            bind_node(run_id, record.conversation_id, target_node_id)
        return deepcopy(self._runs[run_id])

    async def update_cancellation_parent(
        self,
        run_id: str,
        cancellation_parent_run_id: Optional[str],
    ) -> RunRecord:
        async with self._lock:
            record = self._require_run_locked(run_id)
            if record.cancellation_parent_run_id == cancellation_parent_run_id:
                return deepcopy(record)
        await self.append_event(
            run_id,
            canonical_run_event(
                "run_cancellation_parent_updated",
                {"parent_run_id": cancellation_parent_run_id, "updated_at": time()},
            ),
        )
        return deepcopy(self._runs[run_id])

    async def append_event(
        self, run_id: str, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        events = await self.append_events(run_id, [payload])
        return events[0] if events else None

    async def append_events(
        self, run_id: str, payloads: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        if not payloads:
            return []
        event_types = [
            str(payload.get("event_type", payload.get("record_type", "")))
            for payload in payloads
        ]
        profiler = get_profiler()
        with profiler.span(
            "run.append_event" if len(payloads) == 1 else "run.append_events",
            run_id=run_id,
            batch_size=len(payloads),
            durable_count=sum(event_type in RECORD_TYPES for event_type in event_types),
            event_type=event_types[-1],
        ):
            return await self._append_events_core(run_id, payloads)

    async def _append_events_core(
        self, run_id: str, payloads: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        async with self._lock:
            record = self._require_run_locked(run_id)
            if record.status in FINISHED_RUN_STATUSES:
                return []
            durable_records: list[dict[str, Any]] = []
            normalized: list[dict[str, Any]] = []
            has_barrier = False
            for raw in payloads:
                item = dict(raw)
                event_type = str(item.pop("event_type", item.pop("record_type", "")))
                if event_type in RECORD_TYPES:
                    durable = canonical_run_record(event_type, item)
                    durable_records.append(durable)
                    has_barrier = has_barrier or self._requires_durable_barrier(
                        event_type, item
                    )
                    normalized.append({"event_type": event_type, **item})
                elif event_type in TRANSIENT_EVENT_TYPES:
                    normalized.append(canonical_run_event(event_type, item))
                else:
                    raise ValueError(f"unsupported run event type: {event_type!r}")
            decoded: list[dict[str, Any]] = []
            if durable_records:
                decoded = self.journal.append_records(
                    record.conversation_id,
                    run_id,
                    durable_records,
                    durable=has_barrier,
                )
                for stored in decoded:
                    self._apply_record(record, stored)
            emitted: list[dict[str, Any]] = []
            durable_index = 0
            for item in normalized:
                if item["event_type"] in RECORD_TYPES:
                    item = {
                        **item,
                        "record_index": int(decoded[durable_index]["record_index"]),
                    }
                    durable_index += 1
                indexed = indexed_stream_event(record.stream_revision + len(emitted), item)
                emitted.append(indexed)
            self.journal.append_stream(self._events[run_id], emitted)
            record.stream_revision += len(emitted)
            record.updated_at = time()
            signals = list(self._subscribers.get(run_id, set()))
        for signal in signals:
            signal.set()
        if decoded and self.conversation_execution is not None:
            self.conversation_execution.record_usage(run_id, decoded)
        return emitted

    async def finish_run(
        self,
        run_id: str,
        status: RunStatus | str,
        error: Optional[str] = None,
    ) -> RunRecord:
        final_status = status if isinstance(status, RunStatus) else RunStatus(str(status))
        if final_status not in FINISHED_RUN_STATUSES:
            raise ValueError(f"finish_run requires terminal status, got {final_status.value}")
        profiler = get_profiler()
        with profiler.span(
            "run.finish",
            run_id=run_id,
            status=final_status.value,
            has_error=bool(error),
        ):
            return await self._finish_run_core(run_id, final_status, error)

    async def reactivate_run(self, run_id: str) -> RunRecord:
        async with self._lock:
            stored = self.repository.get_run(run_id)
            if stored is None or stored.get("kind") != RunKind.CHAT.value or stored.get("status") not in RETRYABLE_RUN_STATUSES:
                raise ValueError("只能重试失败、已取消或已中断的对话运行")
            if self._subscribers.get(run_id):
                raise ValueError("run subscribers must finish before retry")
            target_node_id = stored.get("target_node_id")
            persistence = getattr(self.repository, "persistence", None)
            if persistence is not None:
                with persistence.connect() as conn:
                    settings = conn.execute("SELECT settings_json FROM conversations WHERE id = ?", (stored["conversation_id"],)).fetchone()
                    if settings and json.loads(settings[0] or "{}").get("supervised"):
                        raise ValueError("实验模式不允许原位重跑，请由监督者调整目标继续")
            if not target_node_id:
                raise ValueError("chat run is missing its target node")
            if self.repository.is_conversation_deleted(str(stored["conversation_id"])):
                raise RunReferenceNotFoundError("conversation_id", str(stored["conversation_id"]))
            self._assert_target_available_locked(target_node_id)
            records = self.repository.read_records(run_id)
            history = [
                {key: value for key, value in record.items() if key != "record_index"}
                for record in records[:-1]
                if record["record_type"] not in {
                    "provider_status", "run_stop_requested", "run_status_changed",
                }
            ]
            self.journal.create_journal(stored["conversation_id"], run_id, history)
            try:
                self.repository.reactivate_run(run_id)
            except BaseException:
                self.journal.delete_journal(stored["conversation_id"], run_id)
                raise
            previous_stream = self._events.pop(run_id, None)
            if previous_stream is not None:
                previous_stream.close()
            record = self._record_from_opened(run_id, stored["conversation_id"], self._payload_only(records[0]))
            for item in history[1:]:
                self._apply_record(record, item)
            self._runs[run_id] = record
            self._events[run_id] = self.journal.open_stream()
            self._stop_events[run_id] = asyncio.Event()
            self._writers_by_node[str(target_node_id)] = run_id
            return deepcopy(record)

    async def _finish_run_core(
        self,
        run_id: str,
        final_status: RunStatus,
        error: str | None,
    ) -> RunRecord:
        async with self._lock:
            record = self._require_run_locked(run_id)
            if record.status in FINISHED_RUN_STATUSES:
                return deepcopy(record)
            existing_records = self.journal.read_records(record.conversation_id, run_id)
            existing_terminal = (
                existing_records[-1]
                if existing_records
                and existing_records[-1].get("record_type") == "run_finished"
                else None
            )
            if existing_terminal is not None:
                if (
                    str(existing_terminal["status"]) != final_status.value
                    or (str(existing_terminal.get("error") or "") or None) != (error or None)
                ):
                    raise ValueError("terminal retry conflicts with sealed journal")
                stored = existing_terminal
                finished_at = float(stored["finished_at"])
                payload = self._payload_only(stored)
            else:
                # 非成功结束必须封存未完成调用；成功结束仍由协议校验拒绝遗漏结果。
                if final_status != RunStatus.COMPLETED:
                    results = self._interrupted_tool_results(existing_records, run_id)
                    for result in self.journal.append_records(record.conversation_id, run_id, results, durable=True):
                        self._apply_record(record, result)
                        event = indexed_stream_event(record.stream_revision, {
                            "event_type": result["record_type"],
                            "record_index": result["record_index"],
                            **self._payload_only(result),
                        })
                        self.journal.append_stream(self._events[run_id], [event])
                        record.stream_revision += 1
                    if results:
                        for signal in self._subscribers.get(run_id, set()):
                            signal.set()
                finished_at = time()
                payload = {
                    "status": final_status.value,
                    "finished_at": finished_at,
                }
                if error:
                    payload["error"] = error
                terminal = canonical_run_record("run_finished", payload)
                stored = self.journal.append_terminal_record(
                    record.conversation_id, run_id, terminal
                )
            if not self.repository.manages_task_bindings and self.task_service is not None:
                task_outcome = await self.task_service.handle_run_finished({
                    **record.to_dict(),
                    "status": final_status.value,
                    "error": error,
                })
                if task_outcome is not None:
                    task_outcome_payload = task_outcome.public_dict()
                    record.metadata["task_outcome"] = task_outcome_payload
                    self._metadata_overlays.setdefault(run_id, {})["task_outcome"] = (
                        task_outcome_payload
                    )
            rows = self.journal.read_rows(record.conversation_id, run_id)
            persisted = self.repository.commit_records(run_id, rows)
            record.status = final_status
            record.finished_at = finished_at
            record.updated_at = finished_at
            if error:
                record.metadata["error"] = error
            persisted_task_outcome = (persisted.get("metadata") or {}).get("task_outcome")
            if persisted_task_outcome is not None:
                record.metadata["task_outcome"] = deepcopy(persisted_task_outcome)
                self._metadata_overlays.setdefault(run_id, {})["task_outcome"] = deepcopy(
                    persisted_task_outcome
                )
            terminal_event = indexed_stream_event(
                record.stream_revision,
                {
                    "event_type": "run_finished",
                    "record_index": int(stored["record_index"]),
                    **payload,
                },
            )
            self.journal.append_stream(self._events[run_id], [terminal_event])
            record.stream_revision += 1
            if record.target_node_id and self._writers_by_node.get(record.target_node_id) == run_id:
                self._writers_by_node.pop(record.target_node_id, None)
            signals = list(self._subscribers.get(run_id, set()))
            snapshot = deepcopy(record)
            self._release_terminal_cache_locked(run_id)
        for signal in signals:
            signal.set()
        snapshot_dict = {**snapshot.to_dict(), **{
            key: value for key, value in persisted.items() if key == "committed_at"
        }}
        for listener in list(self._finish_listeners):
            listener(snapshot_dict)
        try:
            self.journal.delete_journal(record.conversation_id, run_id)
        except OSError:
            logger.exception("终态已提交，但删除运行日志失败: %s", run_id)
        return snapshot

    async def request_stop(self, run_id: str) -> bool:
        async with self._lock:
            record = self._runs.get(run_id)
            if record is None:
                stored = self.repository.get_run(run_id)
                if stored is None or stored.get("committed_at") is not None:
                    return False
                record = self._hydrate_repository_run(run_id, stored)
            if record.status in FINISHED_RUN_STATUSES:
                return False
            if self._stop_events.setdefault(run_id, asyncio.Event()).is_set():
                return True
            self._stop_events[run_id].set()
        await self.append_events(
            run_id,
            [
                canonical_run_event("run_stop_requested", {"requested_at": time()}),
                canonical_run_event(
                    "run_status_changed",
                    {"status": RunStatus.STOPPING.value, "changed_at": time()},
                ),
            ],
        )
        return True

    async def update_status(
        self, run_id: str, status: RunStatus | str
    ) -> RunRecord:
        run_status = status if isinstance(status, RunStatus) else RunStatus(str(status))
        if run_status in FINISHED_RUN_STATUSES:
            raise ValueError("update_status only accepts non-terminal statuses")
        async with self._lock:
            record = self._require_run_locked(run_id)
            if record.status == run_status:
                return deepcopy(record)
        await self.append_event(
            run_id,
            canonical_run_event(
                "run_status_changed",
                {"status": run_status.value, "changed_at": time()},
            ),
        )
        return deepcopy(self._runs[run_id])

    async def update_metadata(
        self, run_id: str, metadata: dict[str, Any]
    ) -> RunRecord:
        async with self._lock:
            record = self._require_run_locked(run_id)
            overlay = self._metadata_overlays.setdefault(run_id, {})
            overlay.update(deepcopy(metadata))
            record.metadata.update(deepcopy(metadata))
            record.updated_at = time()
            return deepcopy(record)

    async def mark_observed(
        self,
        run_id: str,
        *,
        observer_run_id: Optional[str] = None,
        via: str,
    ) -> RunRecord:
        metadata: dict[str, Any] = {
            "result_observed_at": time(),
            "result_observed_via": via,
        }
        if observer_run_id:
            metadata["result_observed_by_run_id"] = observer_run_id
        return await self.update_metadata(run_id, metadata)

    def stop_event(self, run_id: str) -> asyncio.Event:
        return self._stop_events.setdefault(run_id, asyncio.Event())

    def stored_text(self, value: str) -> dict[str, Any]:
        blobs = self._blob_store()
        if blobs is None:
            return {"inline": value or ""}
        return store_journal_text(value or "", blobs)

    def resolved_text(self, value: dict[str, Any]) -> str:
        return resolve_text(value, self._blob_store())

    def blob_reference(self, value: str) -> dict[str, Any]:
        blobs = self._blob_store()
        if blobs is None:
            raise RuntimeError("raw tool result blobs require persistent BlobStore")
        text = value or ""
        record = blobs.put_journal_text(text)
        return blobs.reference(record, char_count=len(text))

    async def is_stop_requested(self, run_id: str) -> bool:
        return self.stop_event(run_id).is_set()

    async def subscribe(
        self, run_id: str, from_event: int = 0
    ) -> AsyncIterator[dict[str, Any]]:
        cursor = max(0, int(from_event or 0))
        signal = asyncio.Event()
        async with self._lock:
            if self.get_run(run_id) is None:
                raise RunNotFoundError(run_id)
            self._subscribers.setdefault(run_id, set()).add(signal)
        try:
            while True:
                signal.clear()
                events = self.read_events(run_id, cursor, limit=256)
                for event in events:
                    cursor = int(event["stream_revision"]) + 1
                    yield event
                if len(events) == 256:
                    continue
                run = self.get_run(run_id)
                if run is None:
                    return
                if RunStatus(str(run["status"])) in FINISHED_RUN_STATUSES:
                    if self.read_events(run_id, cursor):
                        continue
                    return
                await signal.wait()
        finally:
            async with self._lock:
                self._subscribers.get(run_id, set()).discard(signal)
                self._release_terminal_cache_locked(run_id)

    async def wait_for_terminal_result(
        self, run_id: str, timeout: float | None = None
    ) -> TerminalRunResult:
        async def wait_loop() -> TerminalRunResult:
            while True:
                run = self.get_run(run_id)
                if run is None:
                    raise RunNotFoundError(run_id)
                if RunStatus(str(run["status"])) in FINISHED_RUN_STATUSES:
                    records = self.repository.read_records(run_id, 0)
                    blobs = self._blob_store()
                    result = terminal_result(records, blobs)
                    task_outcome = (run.get("metadata") or {}).get("task_outcome")
                    if isinstance(task_outcome, dict) and task_outcome:
                        result["task_outcome"] = deepcopy(task_outcome)
                    return result
                signal = asyncio.Event()
                async with self._lock:
                    self._subscribers.setdefault(run_id, set()).add(signal)
                try:
                    await signal.wait()
                finally:
                    async with self._lock:
                        self._subscribers.get(run_id, set()).discard(signal)
                        self._release_terminal_cache_locked(run_id)

        return await asyncio.wait_for(wait_loop(), timeout) if timeout is not None else await wait_loop()

    def list_active(self, conversation_id: Optional[str] = None) -> list[dict[str, Any]]:
        return [
            public_run_dict(record.to_dict())
            for record in self._runs.values()
            if record.status not in FINISHED_RUN_STATUSES
            and (conversation_id is None or record.conversation_id == conversation_id)
        ]

    def conversation_streams(self, conversation_id: str) -> list[dict[str, Any]]:
        """对话快照统一使用活动运行的实时投影。"""
        streams = []
        for run in self.list_active(conversation_id):
            if not run.get("target_node_id"):
                continue
            snapshot = self.timeline_snapshot(run["run_id"])
            streams.append({
                **snapshot["state"], "revision": snapshot["revision"],
                "conversation_id": conversation_id, "target_node_id": run["target_node_id"],
            })
        return streams

    def list_active_cancellation_children(
        self,
        *,
        cancellation_parent_run_id: str,
        conversation_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        return [
            run
            for run in self.list_active(conversation_id)
            if run.get("cancellation_parent_run_id") == cancellation_parent_run_id
        ]

    def list_cached_active_cancellation_children(
        self,
        *,
        cancellation_parent_run_id: str,
        conversation_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        return self.list_active_cancellation_children(
            cancellation_parent_run_id=cancellation_parent_run_id,
            conversation_id=conversation_id,
        )

    def list_runs(self, conversation_id: Optional[str] = None) -> list[dict[str, Any]]:
        completed = {
            str(item.get("run_id") or item.get("id")): item
            for item in self.repository.list_runs(conversation_id)
            if item.get("committed_at") is not None
        }
        for run_id, record in self._runs.items():
            if (
                record.status not in FINISHED_RUN_STATUSES
                and (conversation_id is None or record.conversation_id == conversation_id)
            ):
                completed[run_id] = record.to_dict()
        return [
            public_run_dict(run)
            for run in sorted(
                completed.values(),
                key=lambda item: (float(item.get("created_at") or 0), str(item.get("run_id") or item.get("id") or "")),
            )
        ]

    def active_runs_for_targets(
        self,
        *,
        conversation_id: str,
        target_node_ids: Iterable[str],
    ) -> list[dict[str, Any]]:
        targets = set(target_node_ids)
        return [
            run
            for run in self.list_active(conversation_id)
            if run.get("target_node_id") in targets
        ]

    def get_run(self, run_id: str) -> Optional[dict[str, Any]]:
        record = self._runs.get(run_id)
        if record is not None and record.status not in FINISHED_RUN_STATUSES:
            return public_run_dict(record.to_dict())
        stored = self.repository.get_run(run_id)
        if stored is None:
            return None
        if stored.get("committed_at") is None:
            record = self._hydrate_repository_run(run_id, stored)
            return public_run_dict(record.to_dict())
        overlay = self._metadata_overlays.get(run_id)
        if overlay:
            stored = {**stored, "metadata": {**dict(stored.get("metadata") or {}), **overlay}}
        return public_run_dict(stored)

    def read_events(self, run_id: str, from_event: int = 0, *, limit: int = -1) -> list[dict[str, Any]]:
        start = max(0, int(from_event or 0))
        if run_id in self._events:
            return list(self.journal.read_stream(self._events[run_id], start, limit))
        run = self.repository.get_run(run_id)
        if run is None:
            raise RunNotFoundError(run_id)
        return []

    def read_records(self, run_id: str, from_record: int = 0) -> list[dict[str, Any]]:
        if run_id in self._runs and self._runs[run_id].status not in FINISHED_RUN_STATUSES:
            return self.journal.read_records(self._runs[run_id].conversation_id, run_id)[max(0, int(from_record)):]
        return self.repository.read_records(run_id, from_record)

    def timeline_snapshot(self, run_id: str) -> dict[str, Any]:
        from .timeline import project_timeline

        run = self.get_run(run_id)
        if run is None:
            raise RunNotFoundError(run_id)
        finished = RunStatus(str(run["status"])) in FINISHED_RUN_STATUSES
        return project_timeline(
            run,
            self.read_records(run_id, 0),
            transient_events=(
                self.journal.read_stream(self._events[run_id])
                if not finished and run_id in self._events
                else None
            ),
            blobs=self._blob_store(),
        )

    async def close(self) -> None:
        async with self._lock:
            self._closing = True

    @classmethod
    def recover_incomplete_runs(
        cls, repository: RunRepository, journal: RunJournal
    ) -> list[str]:
        recovered: list[str] = []
        journal_ids: set[str] = set()
        discovered: list[tuple[str, str, dict[str, Any]]] = []
        for path in journal.list_run_files():
            conversation_id, run_id = journal.ids_from_path(path)
            if repository.is_conversation_deleted(conversation_id):
                journal.delete_journal(conversation_id, run_id)
                continue
            journal_ids.add(run_id)
            opened_record = journal.read_opened(conversation_id, run_id)
            opened = cls._payload_only(opened_record)
            stored = repository.get_run(run_id)
            if stored is None:
                stored, _ = repository.create_or_get_run(
                    conversation_id,
                    run_id=run_id,
                    journal_key=journal.journal_key(conversation_id, run_id),
                    opened=opened,
                    create_target_node=opened.get("target_node_id") is not None,
                    focus_target_node=False,
                )
            if str(stored.get("conversation_id") or "") != conversation_id:
                raise ValueError(f"run journal conversation owner mismatch for {run_id}")
            discovered.append((conversation_id, run_id, stored))
        missing = [
            str(row.get("run_id") or row.get("id"))
            for row in repository.list_active()
            if str(row.get("run_id") or row.get("id")) not in journal_ids
        ]
        if missing:
            raise RuntimeError(
                "活动 run 骨架缺少权威 journal: " + ", ".join(sorted(missing))
            )

        for conversation_id, run_id, stored in discovered:
            rows = journal.read_rows(conversation_id, run_id)
            if stored.get("committed_at") is not None:
                if rows[-1][1] == "run_finished":
                    repository.commit_records(run_id, rows)
                    journal.delete_journal(conversation_id, run_id)
                    continue
                repository.reactivate_run(run_id)
            if rows[-1][1] != "run_finished":
                for result in cls._interrupted_tool_results(journal.read_records(conversation_id, run_id), run_id):
                    journal.append_record(conversation_id, run_id, result, durable=True)
                journal.append_terminal_record(
                    conversation_id,
                    run_id,
                    canonical_run_record(
                        "run_finished",
                        {
                            "status": RunStatus.INTERRUPTED.value,
                            "error": "interrupted on startup",
                            "finished_at": time(),
                        },
                    ),
                )
                rows = journal.read_rows(conversation_id, run_id)
                recovered.append(run_id)
            repository.commit_records(run_id, rows)
            journal.delete_journal(conversation_id, run_id)
        return recovered

    @staticmethod
    def _interrupted_tool_results(records: list[dict[str, Any]], run_id: str) -> list[dict[str, Any]]:
        declared = {
            int(call["ref"])
            for record in records
            if record["record_type"] == "message_committed" and record.get("role") == "assistant"
            for call in record.get("tool_calls") or []
        }
        started = {int(record["ref"]) for record in records if record["record_type"] == "tool_execution_started"}
        completed = {int(record["ref"]) for record in records if record["record_type"] == "tool_result_committed"}
        return [
            canonical_run_record("tool_result_committed", {
                "ref": ref,
                "result_id": f"recovery:{run_id}:{ref}",
                "status": "failed" if ref in started else "cancelled",
                "output": "工具副作用状态未知，未自动重放。" if ref in started else "运行在工具执行前中断。",
                **({"error": "工具副作用状态未知"} if ref in started else {}),
                "created_at": time(),
            })
            for ref in sorted(declared - completed)
        ]

    def _hydrate_active_runs(self) -> None:
        for stored in self.repository.list_active():
            run_id = str(stored.get("run_id") or stored.get("id"))
            self._hydrate_repository_run(run_id, stored)

    def _hydrate_repository_run(
        self, run_id: str, stored: dict[str, Any]
    ) -> RunRecord:
        existing = self._runs.get(run_id)
        if existing is not None:
            return existing
        if stored.get("committed_at") is not None:
            return RunRecord(
                run_id=run_id,
                conversation_id=str(stored["conversation_id"]),
                kind=RunKind(str(stored["kind"])),
                status=RunStatus(str(stored["status"])),
                anchor_node_id=stored.get("anchor_node_id"),
                target_node_id=stored.get("target_node_id"),
                created_by_run_id=stored.get("created_by_run_id"),
                cancellation_parent_run_id=stored.get("cancellation_parent_run_id"),
                summary=str(stored.get("summary") or ""),
                stream_revision=0,
                metadata=dict(stored.get("metadata") or {}),
                created_at=float(stored["created_at"]),
                updated_at=float(stored.get("updated_at") or stored["created_at"]),
                finished_at=(
                    float(stored["finished_at"])
                    if stored.get("finished_at") is not None
                    else None
                ),
            )
        conversation_id = str(stored.get("conversation_id") or "")
        records = self.journal.read_records(conversation_id, run_id)
        if not records:
            raise RuntimeError(f"active run {run_id} is missing its journal")
        opened = self._payload_only(records[0])
        record = self._record_from_opened(run_id, conversation_id, opened)
        for item in records[1:]:
            self._apply_record(record, item)
        self._runs[run_id] = record
        self._events[run_id] = self.journal.open_stream()
        self._subscribers.setdefault(run_id, set())
        self._stop_events.setdefault(run_id, asyncio.Event())
        if record.target_node_id and record.status not in FINISHED_RUN_STATUSES:
            self._writers_by_node[record.target_node_id] = run_id
        return record

    @staticmethod
    def _record_from_opened(
        run_id: str, conversation_id: str, opened: dict[str, Any]
    ) -> RunRecord:
        created_at = float(opened["created_at"])
        return RunRecord(
            run_id=run_id,
            conversation_id=conversation_id,
            kind=RunKind(str(opened["kind"])),
            status=RunStatus.RUNNING,
            anchor_node_id=opened.get("anchor_node_id"),
            target_node_id=opened.get("target_node_id"),
            created_by_run_id=opened.get("created_by_run_id"),
            cancellation_parent_run_id=opened.get("cancellation_parent_run_id"),
            summary=str(opened.get("summary") or ""),
            metadata=dict(opened.get("context") or {}),
            created_at=created_at,
            updated_at=created_at,
        )

    def _apply_record(self, run: RunRecord, record: dict[str, Any]) -> None:
        record_type = str(record["record_type"])
        if record_type == "message_committed" and record.get("slash_command"):
            run.metadata["slash_command"] = deepcopy(record["slash_command"])
        elif record_type == "run_anchor_bound":
            run.anchor_node_id = str(record["anchor_node_id"])
            run.updated_at = float(record["bound_at"])
        elif record_type == "run_target_bound":
            previous = run.target_node_id
            run.target_node_id = record["target_node_id"]
            run.updated_at = float(record["bound_at"])
            if previous and self._writers_by_node.get(previous) == run.run_id:
                self._writers_by_node.pop(previous, None)
            if run.target_node_id:
                self._writers_by_node[str(run.target_node_id)] = run.run_id
        elif record_type == "run_cancellation_parent_updated":
            run.cancellation_parent_run_id = record["parent_run_id"]
            run.updated_at = float(record["updated_at"])
        elif record_type == "run_status_changed":
            run.status = RunStatus(str(record["status"]))
            run.updated_at = float(record["changed_at"])
        elif record_type == "permission_mode_changed":
            run.metadata["permission_mode"] = str(record["permission_mode"])
            run.updated_at = float(record["changed_at"])
        elif record_type == "run_finished":
            run.status = RunStatus(str(record["status"]))
            run.finished_at = float(record["finished_at"])
            run.updated_at = run.finished_at
            if record.get("error"):
                run.metadata["error"] = str(record["error"])

    async def _append_child_started_record(
        self, created_by_run_id: str, child: RunRecord
    ) -> None:
        parent = self.get_run(created_by_run_id)
        if not parent or RunStatus(str(parent["status"])) in FINISHED_RUN_STATUSES:
            return
        payload: dict[str, Any] = {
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

    def _require_run_locked(self, run_id: str) -> RunRecord:
        record = self._runs.get(run_id)
        if record is not None:
            return record
        stored = self.repository.get_run(run_id)
        if stored is None or stored.get("committed_at") is not None:
            raise RunNotFoundError(run_id)
        return self._hydrate_repository_run(run_id, stored)

    def _assert_target_available_locked(self, target_node_id: str | None) -> None:
        if not target_node_id:
            return
        existing = self._writers_by_node.get(target_node_id)
        if existing:
            raise RunWriterConflictError(
                f"target node {target_node_id} already has active writer {existing}"
            )

    def _acquire_writer_locked(self, target_node_id: str, run_id: str) -> None:
        existing = self._writers_by_node.get(target_node_id)
        if existing and existing != run_id:
            raise RunWriterConflictError(
                f"target node {target_node_id} already has active writer {existing}"
            )
        self._writers_by_node[target_node_id] = run_id

    def _ensure_creation_admitted_locked(
        self, kind: RunKind, metadata: dict[str, Any] | None
    ) -> None:
        if self._closing:
            raise RunManagerClosingError("run manager is closing")
        if kind in {RunKind.SUBAGENT, RunKind.WORKFLOW_STEP}:
            provider_id = str((metadata or {})["provider_id"])
            limit = self.subagent_concurrency_limits.get(
                provider_id, DEFAULT_SUBAGENT_CONCURRENCY_LIMIT
            )
            active = sum(
                run.kind in {RunKind.SUBAGENT, RunKind.WORKFLOW_STEP}
                and run.status not in FINISHED_RUN_STATUSES
                and run.metadata["provider_id"] == provider_id
                for run in self._runs.values()
            )
            if active >= limit:
                raise SubagentConcurrencyLimitError(provider_id, limit)

    def _release_terminal_cache_locked(self, run_id: str) -> None:
        record = self._runs.get(run_id)
        if (
            record is None
            or record.status not in FINISHED_RUN_STATUSES
            or self._subscribers.get(run_id)
        ):
            return
        stream = self._events.pop(run_id, None)
        if stream is not None:
            stream.close()
        self._stop_events.pop(run_id, None)
        self._subscribers.pop(run_id, None)

    def _blob_store(self) -> BlobStore | None:
        persistence = getattr(self.repository, "persistence", None)
        if persistence is None:
            return None
        return BlobStore(persistence)

    @staticmethod
    def _payload_only(record: dict[str, Any]) -> dict[str, Any]:
        return {
            key: deepcopy(value)
            for key, value in record.items()
            if key not in {"record_index", "record_type"}
        }

    @staticmethod
    def _requires_durable_barrier(
        record_type: str, payload: dict[str, Any]
    ) -> bool:
        if record_type in {
            "tool_execution_started",
            "tool_result_committed",
            "tool_approval",
            "run_input_received",
            "permission_mode_changed",
        }:
            return True
        return record_type == "message_committed" and (
            bool(payload.get("tool_calls")) or payload.get("subtype") == "delegation" or payload.get("role") == "user"
        )


__all__ = [
    "RunManager",
    "RunManagerClosingError",
    "RunNotFoundError",
    "RunWriterConflictError",
]
