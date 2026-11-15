from __future__ import annotations

import json
import math
import sqlite3
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .types import FINISHED_RUN_STATUSES, RunKind, RunStatus


RUN_JOURNAL_SCHEMA_VERSION = 3

STREAM_TEXT_EVENT_TYPES = frozenset({
    "reasoning_delta",
    "content_delta",
    "process_content_delta",
})
TEXT_EVENT_TYPES = frozenset({"reasoning_delta", "process_content_delta"})
TRANSIENT_EVENT_TYPES = frozenset({
    *STREAM_TEXT_EVENT_TYPES,
    "tool_progress",
    "usage_updated",
    "assistant_message_bound",
})
RECORD_TYPES = frozenset({
    "run_opened",
    "message_committed",
    "run_input_received",
    "usage_committed",
    "tool_execution_started",
    "tool_result_committed",
    "tool_approval",
    "run_anchor_bound",
    "run_target_bound",
    "run_cancellation_parent_updated",
    "run_status_changed",
    "provider_status",
    "run_stop_requested",
    "permission_mode_changed",
    "child_run_started",
    "command_started",
    "command_output_committed",
    "workflow_phase",
    "workflow_log",
    "run_result",
    "run_finished",
})
EVENT_TYPES = RECORD_TYPES | TRANSIENT_EVENT_TYPES
TOOL_EVENT_TYPES = frozenset({
    "tool_execution_started",
    "tool_result_committed",
    "tool_approval",
    "tool_progress",
})
PERMISSION_MODES = frozenset({
    "default",
    "dont_ask",
    "bypass_permissions",
    "auto_approve",
    "full_allow",
    "modify_only",
    "ask_always",
    "plan",
})
USAGE_FIELDS = frozenset({
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cached_tokens",
    "reasoning_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "input_breakdown",
})

_RUN_KINDS = {kind.value for kind in RunKind}
_TERMINAL_STATUSES = {status.value for status in FINISHED_RUN_STATUSES}
_NON_TERMINAL_STATUSES = {
    RunStatus.RUNNING.value,
    RunStatus.WAITING_APPROVAL.value,
    RunStatus.STOPPING.value,
}
_CONTEXT_FIELDS = {
    RunKind.CHAT.value: (
        frozenset({"provider_id", "model_id", "permission_mode", "task_context_mode"}),
        frozenset({"reasoning_effort", "thinking_enabled", "goal_id", "trigger"}),
    ),
    RunKind.SIDE_QUESTION.value: (
        frozenset({"provider_id", "model_id", "permission_mode", "task_context_mode"}),
        frozenset({"reasoning_effort", "thinking_enabled"}),
    ),
    RunKind.DIRECT_RESPONSE.value: (
        frozenset({"permission_mode", "task_context_mode"}),
        frozenset({"provider_id", "model_id", "reasoning_effort", "thinking_enabled"}),
    ),
    RunKind.SUBAGENT.value: (
        frozenset({
            "agent_name",
            "provider_id",
            "model_id",
            "context_mode",
            "task_context_mode",
            "delivery_policy",
            "permission_mode",
        }),
        frozenset(),
    ),
    RunKind.WORKFLOW_STEP.value: (
        frozenset({
            "agent_name",
            "provider_id",
            "model_id",
            "context_mode",
            "task_context_mode",
            "delivery_policy",
            "permission_mode",
        }),
        frozenset(),
    ),
    RunKind.COMMAND.value: (
        frozenset({"command", "cwd", "shell"}),
        frozenset({"shell_id"}),
    ),
    RunKind.WORKFLOW.value: (
        frozenset({"script", "args", "budget", "permission_mode"}),
        frozenset(),
    ),
}


def canonical_run_record(record_type: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    data = deepcopy(dict(payload))
    validate_record_payload(record_type, data)
    return {"record_type": record_type, **data}


def canonical_run_event(event_type: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """创建规范记录或纯实时事件；是否耐久由类型唯一决定。"""
    if event_type in RECORD_TYPES:
        record = canonical_run_record(event_type, payload)
        return {"event_type": record.pop("record_type"), **record}
    data = deepcopy(dict(payload))
    validate_transient_event(event_type, data)
    return {"event_type": event_type, **data}


def canonical_user_stop_tool_result(
    ref: int,
    *,
    started: bool,
    result_id: str,
    created_at: float,
) -> dict[str, Any]:
    if started:
        return canonical_run_event("tool_result_committed", {
            "ref": ref,
            "result_id": result_id,
            "status": "failed",
            "output": (
                "用户停止了运行。该工具此前已经开始执行，无法确认是否完成或产生副作用。"
                "不要将其视为参数错误，也不要自动重试。"
            ),
            "error": "工具已开始执行，停止后副作用状态未知",
            "data": {
                "outcome": "unknown",
                "cause": "user_stop",
                "side_effect_state": "unknown",
            },
            "created_at": created_at,
        })
    return canonical_run_event("tool_result_committed", {
        "ref": ref,
        "result_id": result_id,
        "status": "cancelled",
        "output": "用户停止了运行。该工具尚未开始执行。",
        "created_at": created_at,
    })


def indexed_stream_event(stream_revision: int, event: Mapping[str, Any]) -> dict[str, Any]:
    index = _non_negative_integer(stream_revision, "stream_revision")
    data = deepcopy(dict(event))
    if "stream_revision" in data:
        raise ValueError("run event must not contain stream_revision before indexing")
    event_type = data.pop("event_type", data.pop("record_type", None))
    if not isinstance(event_type, str) or not event_type:
        raise ValueError("run event requires event_type")
    record_index = data.pop("record_index", None)
    if event_type in RECORD_TYPES:
        validate_record_payload(event_type, data)
        if record_index is not None:
            record_index = _non_negative_integer(record_index, "record_index")
    else:
        if record_index is not None:
            raise ValueError("transient run event must not contain record_index")
        validate_transient_event(event_type, data)
    return {
        "stream_revision": index,
        "event_type": event_type,
        **({"record_index": record_index} if record_index is not None else {}),
        **data,
    }


def encode_record_row(record_index: int, record: Mapping[str, Any]) -> list[Any]:
    index = _non_negative_integer(record_index, "record_index")
    data = deepcopy(dict(record))
    record_type = data.pop("record_type", data.pop("event_type", None))
    if not isinstance(record_type, str) or not record_type:
        raise ValueError("run record requires record_type")
    validate_record_payload(record_type, data)
    return [index, record_type, data]


def decode_record_row(row: Any) -> dict[str, Any]:
    if not isinstance(row, list) or len(row) != 3:
        raise ValueError("run journal row must be a three-item array")
    record_index, record_type, payload = row
    index = _non_negative_integer(record_index, "record_index")
    if not isinstance(record_type, str) or not record_type:
        raise ValueError("record_type must be a non-empty string")
    validate_record_payload(record_type, payload)
    return {
        "record_index": index,
        "record_type": record_type,
        **deepcopy(dict(payload)),
    }


def canonical_journal_context(
    kind: RunKind | str,
    metadata: Mapping[str, Any] | None,
) -> dict[str, Any]:
    kind_value = kind.value if isinstance(kind, RunKind) else str(kind)
    source = dict(metadata or {})
    context: dict[str, Any]
    if kind_value in {RunKind.CHAT.value, RunKind.SIDE_QUESTION.value}:
        context = {
            "provider_id": source.get("provider_id"),
            "model_id": source.get("model_id"),
            "permission_mode": source.get("tool_permission_mode")
            or source.get("permission_mode")
            or "default",
            "task_context_mode": source.get("task_context_mode") or "attached",
        }
        _copy_optional(context, source, "reasoning_effort", "thinking_enabled")
        if kind_value == RunKind.CHAT.value:
            _copy_optional(context, source, "goal_id", "trigger")
    elif kind_value == RunKind.DIRECT_RESPONSE.value:
        context = {
            "permission_mode": source.get("tool_permission_mode")
            or source.get("permission_mode")
            or "default",
            "task_context_mode": source.get("task_context_mode") or "attached",
        }
        _copy_optional(
            context,
            source,
            "provider_id",
            "model_id",
            "reasoning_effort",
            "thinking_enabled",
        )
    elif kind_value in {RunKind.SUBAGENT.value, RunKind.WORKFLOW_STEP.value}:
        context = {
            "agent_name": source.get("agent_name"),
            "provider_id": source.get("provider_id"),
            "model_id": source.get("model_id"),
            "context_mode": source.get("context_mode") or "fresh",
            "task_context_mode": source.get("task_context_mode") or "detached",
            "delivery_policy": source.get("delivery_policy") or "auto",
            "permission_mode": source.get("permission_mode") or "default",
        }
    elif kind_value == RunKind.COMMAND.value:
        shell = source.get("shell")
        shell_name = (
            str(shell.get("executable") or shell.get("id") or "")
            if isinstance(shell, Mapping)
            else str(shell or "")
        )
        context = {
            "command": source.get("command"),
            "cwd": source.get("cwd"),
            "shell": shell_name,
        }
        _copy_optional(context, source, "shell_id")
    elif kind_value == RunKind.WORKFLOW.value:
        context = {
            "script": source.get("script"),
            "args": deepcopy(source.get("args") or {}),
            "budget": deepcopy(source.get("budget") or {}),
            "permission_mode": source.get("permission_mode") or "default",
        }
    else:
        raise ValueError(f"unsupported run kind: {kind_value!r}")
    _validate_context(kind_value, context)
    return context


def canonical_run_opened(run: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(run)
    payload: dict[str, Any] = {
        "kind": str(data.get("kind") or ""),
        "created_at": data.get("created_at"),
        "summary": str(data.get("summary") or ""),
        "context": canonical_journal_context(
            str(data.get("kind") or ""), data.get("metadata")
        ),
    }
    for field_name in (
        "idempotency_key",
        "request_fingerprint",
        "anchor_node_id",
        "target_node_id",
        "created_by_run_id",
        "cancellation_parent_run_id",
    ):
        if data.get(field_name) is not None:
            payload[field_name] = str(data[field_name])
    return canonical_run_record("run_opened", payload)


def canonical_stream_text_event(event_type: str, text: str) -> dict[str, Any] | None:
    if event_type not in STREAM_TEXT_EVENT_TYPES:
        raise ValueError(f"unsupported model text event type: {event_type!r}")
    if not text:
        return None
    stream_type = (
        "reasoning_delta" if event_type == "reasoning_delta" else "process_content_delta"
    )
    return canonical_run_event(stream_type, {"text": text})


def canonical_usage_event(
    usage: Mapping[str, Any],
    generation_rate: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    payload = {
        field_name: usage[field_name]
        for field_name in USAGE_FIELDS
        if field_name in usage
    }
    if generation_rate is not None:
        payload["generation_rate"] = dict(generation_rate)
    return canonical_run_event("usage_updated", payload)


@dataclass
class ToolRefRegistry:
    _ref_by_call_id: dict[str, int] = field(default_factory=dict)

    def declare_round(
        self, tool_calls: Iterable[Mapping[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[int]]:
        """为完整助手轮次分配引用；调用事实由 message_committed 保存。"""
        normalized: list[str] = []
        seen = set(self._ref_by_call_id)
        for raw_call in tool_calls:
            call = _mapping(raw_call, "provider tool call")
            call_id = _string(call.get("id"), "provider tool call id")
            if call_id in seen:
                raise ValueError(f"tool_call_id may be declared only once: {call_id}")
            seen.add(call_id)
            normalized.append(call_id)
        refs: list[int] = []
        for call_id in normalized:
            ref = len(self._ref_by_call_id)
            self._ref_by_call_id[call_id] = ref
            refs.append(ref)
        return [], refs

    def ref_for(self, tool_call_id: Any) -> int:
        call_id = str(tool_call_id or "")
        if call_id not in self._ref_by_call_id:
            raise KeyError(call_id)
        return self._ref_by_call_id[call_id]


def validate_record_payload(record_type: str, payload: Mapping[str, Any]) -> None:
    if record_type not in RECORD_TYPES:
        raise ValueError(f"unsupported run record type: {record_type!r}")
    data = _mapping(payload, f"{record_type} payload")
    if record_type == "run_opened":
        _validate_run_opened(data)
    elif record_type == "message_committed":
        _validate_message_committed(data)
    elif record_type == "run_input_received":
        _validate_message_committed(data)
        if data["role"] != "user" or data["audience"] != "both":
            raise ValueError("run input must be a both-audience user message")
    elif record_type == "usage_committed":
        _exact_fields(data, {"usage", "created_at"}, set(), record_type)
        _validate_usage(data["usage"])
        _number(data["created_at"], "created_at", minimum=0)
    elif record_type == "tool_execution_started":
        _exact_fields(data, {"ref", "started_at"}, set(), record_type)
        _non_negative_integer(data["ref"], "tool ref")
        _number(data["started_at"], "started_at", minimum=0)
    elif record_type == "tool_result_committed":
        _validate_tool_result(data)
    elif record_type == "tool_approval":
        _validate_tool_approval(data)
    elif record_type == "run_anchor_bound":
        _exact_fields(data, {"anchor_node_id", "bound_at"}, set(), record_type)
        _string(data["anchor_node_id"], "anchor_node_id")
        _number(data["bound_at"], "bound_at", minimum=0)
    elif record_type == "run_target_bound":
        _exact_fields(data, {"target_node_id", "bound_at"}, set(), record_type)
        _nullable_string(data["target_node_id"], "target_node_id")
        _number(data["bound_at"], "bound_at", minimum=0)
    elif record_type == "run_cancellation_parent_updated":
        _exact_fields(data, {"parent_run_id", "updated_at"}, set(), record_type)
        _nullable_string(data["parent_run_id"], "parent_run_id")
        _number(data["updated_at"], "updated_at", minimum=0)
    elif record_type == "run_status_changed":
        _exact_fields(data, {"status", "changed_at"}, set(), record_type)
        _enum(data["status"], _NON_TERMINAL_STATUSES, "status")
        _number(data["changed_at"], "changed_at", minimum=0)
    elif record_type == "provider_status":
        _exact_fields(data, {"phase", "started_at", "retry_count", "error_code"}, set(), record_type)
        _enum(data["phase"], {"waiting", "retry_wait", "retrying", "active", "error"}, "phase")
        _number(data["started_at"], "started_at", minimum=0)
        _non_negative_integer(data["retry_count"], "retry_count")
        _nullable_string(data["error_code"], "error_code")
    elif record_type == "run_stop_requested":
        _exact_fields(data, {"requested_at"}, set(), record_type)
        _number(data["requested_at"], "requested_at", minimum=0)
    elif record_type == "permission_mode_changed":
        _exact_fields(data, {"permission_mode", "changed_at"}, set(), record_type)
        _enum(data["permission_mode"], set(PERMISSION_MODES), "permission_mode")
        _number(data["changed_at"], "changed_at", minimum=0)
    elif record_type == "child_run_started":
        _validate_child_run_started(data)
    elif record_type == "command_started":
        _exact_fields(data, {"pid", "started_at"}, set(), record_type)
        _non_negative_integer(data["pid"], "pid")
        _number(data["started_at"], "started_at", minimum=0)
    elif record_type == "command_output_committed":
        _exact_fields(data, {"channel", "content", "created_at"}, set(), record_type)
        _enum(data["channel"], {"stdout", "stderr"}, "channel")
        _validate_stored_text(data["content"], "content")
        _number(data["created_at"], "created_at", minimum=0)
    elif record_type in {"workflow_phase", "workflow_log"}:
        _validate_workflow_record(record_type, data)
    elif record_type == "run_result":
        _validate_run_result(data)
    elif record_type == "run_finished":
        _exact_fields(data, {"status", "finished_at"}, {"error"}, record_type)
        _enum(data["status"], _TERMINAL_STATUSES, "status")
        _number(data["finished_at"], "finished_at", minimum=0)
        if "error" in data:
            _string(data["error"], "error")


def validate_transient_event(event_type: str, payload: Mapping[str, Any]) -> None:
    if event_type not in TRANSIENT_EVENT_TYPES:
        raise ValueError(f"unsupported transient run event type: {event_type!r}")
    data = _mapping(payload, f"{event_type} payload")
    if event_type in STREAM_TEXT_EVENT_TYPES:
        _exact_fields(data, {"text"}, set(), event_type)
        _string(data["text"], "text")
    elif event_type == "tool_progress":
        _exact_fields(
            data,
            {"ref", "phase"},
            {"message", "completed", "total", "data"},
            event_type,
        )
        _non_negative_integer(data["ref"], "ref")
        _string(data["phase"], "phase")
        if "message" in data:
            _string(data["message"], "message")
        for field_name in ("completed", "total"):
            if field_name in data:
                _non_negative_integer(data[field_name], field_name)
        if "data" in data:
            _json_object(data["data"], "data")
    elif event_type == "usage_updated":
        usage = dict(data)
        rate = usage.pop("generation_rate", None)
        _validate_usage(usage)
        if rate is not None:
            rate = _mapping(rate, "generation_rate")
            _exact_fields(rate, {"instant", "low", "peak", "avg"}, set(), "generation_rate")
            for name, value in rate.items():
                _number(value, name, minimum=0)
    elif event_type == "assistant_message_bound":
        _exact_fields(data, {"assistant_message_id"}, set(), event_type)
        _string(data["assistant_message_id"], "assistant_message_id")


@dataclass
class RunEventSequence:
    kind: RunKind | str | None = None
    next_index: int = 0
    opened: bool = False
    finished: bool = False
    declared_count: int = 0
    result_count: int = 0
    stop_requested: bool = False
    current_status: str = RunStatus.RUNNING.value
    run_result_seen: bool = False
    open_workflow_phases: list[str] = field(default_factory=list)
    has_final_assistant: bool = False
    has_context_result: bool = False

    def __post_init__(self) -> None:
        self._index = sqlite3.connect("", isolation_level=None, check_same_thread=False)
        self._index.executescript(
            "PRAGMA synchronous=OFF; PRAGMA cache_size=-256; PRAGMA temp_store=FILE;"
            "CREATE TABLE seen (kind TEXT, value TEXT, PRIMARY KEY (kind, value)) WITHOUT ROWID;"
        )

    def __del__(self) -> None:
        self._index.close()

    def _seen(self, kind: str, value: str | int) -> bool:
        return self._index.execute(
            "SELECT 1 FROM seen WHERE kind = ? AND value = ?", (kind, str(value)),
        ).fetchone() is not None

    def _remember(self, kind: str, value: str | int) -> None:
        self._index.execute("INSERT INTO seen VALUES (?, ?)", (kind, str(value)))

    @contextmanager
    def batch(self):
        """追加失败只回滚本批索引和标量状态，不复制已完成历史。"""
        before = {**vars(self), "open_workflow_phases": self.open_workflow_phases.copy()}
        self._index.execute("SAVEPOINT append_batch")
        try:
            yield self
        except BaseException:
            self._index.execute("ROLLBACK TO append_batch")
            vars(self).update(before)
            raise
        finally:
            self._index.execute("RELEASE append_batch")

    def append(self, row: Any) -> None:
        record = decode_record_row(row)
        index = int(record.pop("record_index"))
        record_type = str(record.pop("record_type"))
        if index != self.next_index:
            raise ValueError(
                f"run record index must be contiguous: expected {self.next_index}, got {index}"
            )
        if self.finished:
            raise ValueError("run_finished must be the final journal record")
        if index == 0 and record_type != "run_opened":
            raise ValueError("record 0 must be run_opened")
        if index > 0 and record_type == "run_opened":
            raise ValueError("run_opened may appear only at record 0")
        self._apply(record_type, record)
        self.next_index += 1

    def validate_complete(self) -> None:
        if not self.opened:
            raise ValueError("run journal is missing run_opened")
        if not self.finished:
            raise ValueError("run journal is missing run_finished")

    def _apply(self, record_type: str, data: Mapping[str, Any]) -> None:
        if record_type == "run_opened":
            self.opened = True
            opened_kind = str(data["kind"])
            if self.kind is not None:
                expected = self.kind.value if isinstance(self.kind, RunKind) else str(self.kind)
                if opened_kind != expected:
                    raise ValueError("run_opened kind does not match owner")
            self.kind = opened_kind
            return
        if not self.opened:
            raise ValueError("run_opened must precede all other records")
        if self.run_result_seen and record_type != "run_finished":
            raise ValueError("run_result must be followed by run_finished")
        if record_type == "run_input_received":
            message_id = str(data["message_id"])
            if self._seen("input", message_id) or self._seen("message", message_id):
                raise ValueError(f"input already received: {message_id}")
            self._remember("input", message_id)
            return
        if record_type == "message_committed":
            message_id = str(data["message_id"])
            if self._seen("message", message_id):
                raise ValueError(f"message_id may appear only once: {message_id}")
            self._remember("message", message_id)
            subtype = str(data.get("subtype") or "")
            if subtype == "compact_boundary":
                self._remember("compact_boundary", message_id)
            elif subtype == "compact_summary":
                boundary_id = str((data.get("data") or {})["boundary_message_id"])
                if not self._seen("compact_boundary", boundary_id):
                    raise ValueError("compact_summary references an unknown boundary")
            elif subtype == "sidebar_context":
                if self.kind != RunKind.DIRECT_RESPONSE.value or self.has_context_result:
                    raise ValueError("sidebar_context requires a direct_response run with a single context result")
                self.has_context_result = True
            elif subtype == "prune_summary":
                if self.kind != RunKind.DIRECT_RESPONSE.value or self.has_context_result:
                    raise ValueError("prune_summary requires a direct_response run with a single summary")
                self.has_context_result = True
            if data["role"] == "assistant":
                tool_calls = list(data.get("tool_calls") or [])
                for call in tool_calls:
                    ref = int(call["ref"])
                    if ref != self.declared_count:
                        raise ValueError("tool ref must be allocated contiguously")
                    call_id = str(call["tool_call_id"])
                    if self._seen("tool_call", call_id):
                        raise ValueError(f"tool_call_id may appear only once: {call_id}")
                    self.declared_count += 1
                    self._remember("tool_call", call_id)
                self.has_final_assistant = not tool_calls and not data.get("interrupted", False)
            elif data["role"] == "user" and self._seen("input", message_id):
                self.has_final_assistant = False
            return
        if record_type == "tool_execution_started":
            ref = int(data["ref"])
            self._require_ref(ref)
            if self._seen("started", ref):
                raise ValueError(f"tool ref already started: {ref}")
            if self._seen("result", ref):
                raise ValueError(f"tool ref already finished: {ref}")
            self._remember("started", ref)
            return
        if record_type == "tool_result_committed":
            ref = int(data["ref"])
            self._require_ref(ref)
            if self._seen("result", ref):
                raise ValueError(f"tool ref already has a result: {ref}")
            self._remember("result", ref)
            self.result_count += 1
            return
        if record_type == "tool_approval":
            phase = str(data["phase"])
            approval_id = str(data.get("approval_id") or "")
            if phase == "requested":
                if self._seen("approval_requested", approval_id):
                    raise ValueError(f"approval already requested: {approval_id}")
                self._remember("approval_requested", approval_id)
            elif phase == "resolved":
                if not self._seen("approval_requested", approval_id):
                    raise ValueError(f"approval was not requested: {approval_id}")
                if self._seen("approval_resolved", approval_id):
                    raise ValueError(f"approval already resolved: {approval_id}")
                self._remember("approval_resolved", approval_id)
            return
        if record_type == "run_status_changed":
            next_status = str(data["status"])
            allowed = {
                "running": {"waiting_approval", "stopping"},
                "waiting_approval": {"running", "stopping"},
                "stopping": set(),
            }
            if next_status not in allowed[self.current_status]:
                raise ValueError(
                    f"invalid run status transition: {self.current_status} -> {next_status}"
                )
            self.current_status = next_status
            return
        if record_type == "run_stop_requested":
            if self.stop_requested:
                raise ValueError("run_stop_requested may appear only once")
            self.stop_requested = True
            return
        if record_type == "workflow_phase":
            state = str(data["state"])
            name = str(data["name"])
            if state == "started":
                self.open_workflow_phases.append(name)
            else:
                if name not in self.open_workflow_phases:
                    raise ValueError(f"workflow phase was not started: {name}")
                self.open_workflow_phases.remove(name)
            return
        if record_type == "run_result":
            if self.run_result_seen:
                raise ValueError("run_result may appear only once")
            if self.kind not in {RunKind.COMMAND.value, RunKind.WORKFLOW.value}:
                raise ValueError("run_result is only valid for command and workflow runs")
            if self.kind == RunKind.COMMAND.value:
                if set(data) != {"created_at", "data"}:
                    raise ValueError("command run_result only permits created_at and data")
                result = _mapping(data["data"], "command run_result data")
                _exact_fields(
                    result,
                    {"exit_code", "duration_seconds"},
                    set(),
                    "command run_result data",
                )
                if result["exit_code"] is not None:
                    _integer(result["exit_code"], "exit_code")
                _number(result["duration_seconds"], "duration_seconds", minimum=0)
            elif data.get("content") == "":
                raise ValueError("workflow run_result content must be non-empty when present")
            self.run_result_seen = True
            return
        if record_type == "run_finished":
            if self.declared_count != self.result_count:
                raise ValueError("run_finished requires every declared tool call to have a result")
            if str(data["status"]) == RunStatus.COMPLETED.value:
                if self.kind in {
                    RunKind.CHAT.value,
                    RunKind.SIDE_QUESTION.value,
                    RunKind.SUBAGENT.value,
                    RunKind.WORKFLOW_STEP.value,
                    RunKind.DIRECT_RESPONSE.value,
                } and not self.has_final_assistant and not (
                    self.kind == RunKind.DIRECT_RESPONSE.value and self.has_context_result
                ):
                    raise ValueError("completed model run requires a final assistant message")
                if self.kind == RunKind.WORKFLOW.value and self.open_workflow_phases:
                    raise ValueError("completed workflow has unfinished phases")
                if self.kind in {RunKind.COMMAND.value, RunKind.WORKFLOW.value} and not self.run_result_seen:
                    raise ValueError("completed command/workflow requires run_result")
            self.finished = True

    def _require_ref(self, ref: int) -> None:
        if not 0 <= ref < self.declared_count:
            raise ValueError(f"tool ref was not declared: {ref}")


def validate_record_rows(rows: Iterable[Any], *, kind: RunKind | str | None = None) -> None:
    sequence = RunEventSequence(kind=kind)
    with sequence.batch():
        for row in rows:
            sequence.append(row)
    sequence.validate_complete()


def _validate_run_opened(data: Mapping[str, Any]) -> None:
    required = {"kind", "created_at", "summary", "context"}
    optional = {
        "idempotency_key",
        "request_fingerprint",
        "anchor_node_id",
        "target_node_id",
        "created_by_run_id",
        "cancellation_parent_run_id",
    }
    _exact_fields(data, required, optional, "run_opened")
    kind = _enum(data["kind"], _RUN_KINDS, "kind")
    _number(data["created_at"], "created_at", minimum=0)
    _string(data["summary"], "summary", allow_empty=True)
    has_key = "idempotency_key" in data
    if has_key != ("request_fingerprint" in data):
        raise ValueError("idempotency_key and request_fingerprint must appear together")
    for field_name in optional:
        if field_name in data:
            _string(data[field_name], field_name)
    _validate_context(kind, _mapping(data["context"], "context"))


def _validate_context(kind: str, context: Mapping[str, Any]) -> None:
    required, optional = _CONTEXT_FIELDS[kind]
    _exact_fields(context, set(required), set(optional), f"{kind} context")
    for field_name in required | optional:
        if field_name not in context:
            continue
        value = context[field_name]
        if field_name in {"args", "budget"}:
            _json_object(value, field_name)
        elif field_name == "thinking_enabled":
            if not isinstance(value, bool):
                raise ValueError("thinking_enabled must be a boolean")
        else:
            _string(value, field_name)
    if kind == RunKind.DIRECT_RESPONSE.value:
        if ("provider_id" in context) != ("model_id" in context):
            raise ValueError("direct_response provider_id and model_id must appear together")
    if "permission_mode" in context:
        _enum(context["permission_mode"], set(PERMISSION_MODES), "permission_mode")
    if "trigger" in context:
        _enum(context["trigger"], {"goal", "supervision"}, "trigger")
    if "task_context_mode" in context:
        _enum(context["task_context_mode"], {"attached", "detached"}, "task_context_mode")
    if "context_mode" in context:
        _enum(context["context_mode"], {"fresh", "fork"}, "context_mode")
    if "delivery_policy" in context:
        _enum(context["delivery_policy"], {"auto", "silent", "notify"}, "delivery_policy")


def _validate_message_committed(data: Mapping[str, Any]) -> None:
    common = {"message_id", "role", "content", "audience", "created_at"}
    optional = {"subtype", "data"}
    role = str(data.get("role") or "")
    if role == "user":
        optional |= {"import_files", "image_refs", "slash_command", "active_skill_names"}
    elif role == "assistant":
        optional |= {
            "reasoning",
            "round_index",
            "model_route_id",
            "tool_calls",
            "model_state_items",
            "usage",
            "interrupted",
        }
    elif role == "tool":
        common.add("name")
    elif role != "system":
        raise ValueError(f"unsupported message role: {role!r}")
    if role == "tool":
        if data.get("subtype") != "delegation":
            raise ValueError("standalone tool messages require delegation subtype")
    if data.get("subtype") in {"compact_boundary", "compact_summary"}:
        optional.add("usage")
    _exact_fields(data, common, optional, "message_committed")
    _string(data["message_id"], "message_id")
    if role == "tool":
        _string(data["name"], "name")
    _enum(data["role"], {"user", "assistant", "system", "tool"}, "role")
    _validate_stored_text(data["content"], "content")
    _enum(data["audience"], {"both", "model", "transcript", "internal"}, "audience")
    _number(data["created_at"], "created_at", minimum=0)
    subtype = str(data.get("subtype") or "")
    if role == "system" and not subtype:
        raise ValueError("system message requires subtype")
    if role == "assistant" and subtype:
        raise ValueError("assistant message must not have subtype")
    if subtype:
        _enum(subtype, {"compact_boundary", "compact_summary", "prune_summary", "delegation", "sidebar_context"}, "subtype")
        if "data" not in data:
            raise ValueError(f"{subtype} requires data")
        _validate_message_subtype(
            subtype,
            role,
            str(data["audience"]),
            _mapping(data["data"], "data"),
        )
        if subtype == "prune_summary" and not _stored_text_has_content(data["content"]):
            raise ValueError("prune_summary content must be non-empty")
    elif "data" in data:
        raise ValueError("data is only valid for registered message subtypes")
    if "reasoning" in data:
        _validate_stored_text(data["reasoning"], "reasoning")
    if "interrupted" in data and not isinstance(data["interrupted"], bool):
        raise ValueError("interrupted must be a boolean")
    if "round_index" in data:
        _non_negative_integer(data["round_index"], "round_index")
    if "model_route_id" in data:
        _string(data["model_route_id"], "model_route_id")
    if "tool_calls" in data:
        calls = data["tool_calls"]
        if not isinstance(calls, list):
            raise ValueError("tool_calls must be an array")
        for call in calls:
            item = _mapping(call, "tool call")
            _exact_fields(
                item,
                {"ref", "tool_call_id", "name", "arguments"},
                set(),
                "tool call",
            )
            _non_negative_integer(item["ref"], "tool call ref")
            _string(item["tool_call_id"], "tool_call_id")
            _string(item["name"], "tool name")
            _validate_stored_text(item["arguments"], "tool arguments")
    if "model_state_items" in data:
        items = data["model_state_items"]
        if not isinstance(items, list):
            raise ValueError("model_state_items must be an array")
        for item in items:
            state = _mapping(item, "model state item")
            _exact_fields(state, {"kind", "payload"}, set(), "model state item")
            _string(state["kind"], "model state kind")
            _json_value(state["payload"], "model state payload")
    if "usage" in data:
        _validate_usage(_mapping(data["usage"], "usage"))
    if "import_files" in data:
        _validate_attachment_refs(data["import_files"], images=False)
    if "image_refs" in data:
        _validate_attachment_refs(data["image_refs"], images=True)
    if "active_skill_names" in data:
        _string_list(data["active_skill_names"], "active_skill_names")
    if "slash_command" in data:
        slash = _mapping(data["slash_command"], "slash_command")
        _exact_fields(
            slash,
            {"name", "args", "tool_policy", "persistence_policy", "run_kind"},
            set(),
            "slash_command",
        )
        for value in slash.values():
            _string(value, "slash command field", allow_empty=True)
    if role == "assistant":
        if (
            not _stored_text_has_content(data["content"])
            and not _stored_text_has_content(data.get("reasoning"))
            and not data.get("tool_calls")
            and not data.get("model_state_items")
        ):
            raise ValueError("empty assistant message requires reasoning, tool calls or model state")


def _validate_message_subtype(
    subtype: str,
    role: str,
    audience: str,
    data: Mapping[str, Any],
) -> None:
    if subtype == "sidebar_context":
        if role != "system" or audience != "model":
            raise ValueError("sidebar_context must be a model-only system message")
        _exact_fields(data, {"source_conversation_id", "source_node_id"}, set(), subtype)
        _string(data["source_conversation_id"], "source_conversation_id")
        _string(data["source_node_id"], "source_node_id")
        return
    if subtype == "delegation":
        if role != "tool" or audience != "both":
            raise ValueError("delegation must be a both-audience tool message")
        _exact_fields(data, {"source_conversation_id", "source_run_id"}, set(), subtype)
        _string(data["source_conversation_id"], "source_conversation_id")
        _string(data["source_run_id"], "source_run_id")
        return
    if subtype == "compact_boundary":
        if role != "system" or audience != "internal":
            raise ValueError("compact_boundary must be an internal system message")
        _exact_fields(
            data,
            {
                "trigger",
                "pre_tokens",
                "messages_to_keep",
                "last_pre_compact_message_id",
            },
            {"restored_files"},
            subtype,
        )
        _enum(data["trigger"], {"auto", "manual"}, "trigger")
        _non_negative_integer(data["pre_tokens"], "pre_tokens")
        _non_negative_integer(data["messages_to_keep"], "messages_to_keep")
        _string(data["last_pre_compact_message_id"], "last_pre_compact_message_id")
        if "restored_files" in data and not isinstance(data["restored_files"], list):
            raise ValueError("restored_files must be an array")
        return
    if subtype == "compact_summary":
        if role != "user" or audience != "both":
            raise ValueError("compact_summary must be a both-audience user message")
        _exact_fields(data, {"boundary_message_id"}, set(), subtype)
        _string(data["boundary_message_id"], "boundary_message_id")
        return
    if role != "user" or audience != "both":
        raise ValueError("prune_summary must be a both-audience user message")
    required = {
        "covered_node_ids",
        "covered_direct_child_ids",
        "compact_node_ids",
        "truncated_node_ids",
        "coverage_notes",
    }
    _exact_fields(data, required, {"user_instructions", "branch_digests"}, subtype)
    for field_name in required - {"coverage_notes"}:
        values = _string_list(data[field_name], field_name)
        if len(values) != len(set(values)):
            raise ValueError(f"{field_name} must not contain duplicates")
    _string_list(data["coverage_notes"], "coverage_notes")
    if "user_instructions" in data:
        _string(data["user_instructions"], "user_instructions")
    if "branch_digests" in data and not isinstance(data["branch_digests"], list):
        raise ValueError("branch_digests must be an array")


def _validate_tool_result(data: Mapping[str, Any]) -> None:
    _exact_fields(
        data,
        {"ref", "result_id", "status", "output", "created_at"},
        {"raw_ref", "error", "data", "artifacts", "image_refs"},
        "tool_result_committed",
    )
    _non_negative_integer(data["ref"], "ref")
    _string(data["result_id"], "result_id")
    status = _enum(data["status"], {"completed", "failed", "cancelled"}, "status")
    _string(data["output"], "output", allow_empty=True)
    _number(data["created_at"], "created_at", minimum=0)
    if "image_refs" in data:
        _validate_attachment_refs(data["image_refs"], images=True)
    if "raw_ref" in data:
        _validate_blob_ref(data["raw_ref"], "raw_ref")
    if "error" in data:
        if status != "failed":
            raise ValueError("error is only valid for failed tool results")
        _string(data["error"], "error")
    if "data" in data:
        _json_object(data["data"], "data")
    if "artifacts" in data:
        if not isinstance(data["artifacts"], list):
            raise ValueError("artifacts must be an array")
        for artifact in data["artifacts"]:
            _validate_blob_ref(artifact, "artifact")


def _validate_tool_approval(data: Mapping[str, Any]) -> None:
    phase = _enum(data.get("phase"), {"requested", "resolved", "reused"}, "phase")
    common = {"ref", "phase"}
    if phase == "requested":
        _exact_fields(
            data,
            common | {"approval_id", "risk_level", "reason", "suggested_actions", "created_at"},
            {"expires_at"},
            "tool_approval",
        )
        _string(data["approval_id"], "approval_id")
        _string(data["risk_level"], "risk_level")
        _string(data["reason"], "reason")
        actions = _string_list(data["suggested_actions"], "suggested_actions")
        if not actions:
            raise ValueError("suggested_actions must not be empty")
        _number(data["created_at"], "created_at", minimum=0)
        if "expires_at" in data:
            _number(data["expires_at"], "expires_at", minimum=0)
    elif phase == "resolved":
        _exact_fields(
            data,
            common | {"approval_id", "decision", "resolved_at"},
            {"scope"},
            "tool_approval",
        )
        _string(data["approval_id"], "approval_id")
        decision = _enum(
            data["decision"], {"approved", "denied", "expired", "cancelled"}, "decision"
        )
        _number(data["resolved_at"], "resolved_at", minimum=0)
        if "scope" in data:
            if decision != "approved":
                raise ValueError("scope is only valid for approved decisions")
            _enum(data["scope"], {"once", "session"}, "scope")
    else:
        _exact_fields(
            data,
            common | {"scope", "reused_at"},
            {"reason"},
            "tool_approval",
        )
        _enum(data["scope"], {"session"}, "scope")
        _number(data["reused_at"], "reused_at", minimum=0)
        if "reason" in data:
            _string(data["reason"], "reason")
    _non_negative_integer(data["ref"], "ref")


def _validate_child_run_started(data: Mapping[str, Any]) -> None:
    _exact_fields(
        data,
        {"child_run_id", "kind", "summary", "created_at"},
        {"ref", "anchor_node_id", "target_node_id"},
        "child_run_started",
    )
    _string(data["child_run_id"], "child_run_id")
    _enum(data["kind"], {"chat", "subagent", "workflow_step", "command", "workflow", "direct_response"}, "kind")
    _string(data["summary"], "summary", allow_empty=True)
    _number(data["created_at"], "created_at", minimum=0)
    if "ref" in data:
        _non_negative_integer(data["ref"], "ref")
    for field_name in ("anchor_node_id", "target_node_id"):
        if field_name in data:
            _string(data[field_name], field_name)


def _validate_workflow_record(record_type: str, data: Mapping[str, Any]) -> None:
    if record_type == "workflow_phase":
        _exact_fields(data, {"state", "name", "created_at"}, {"data"}, record_type)
        _enum(data["state"], {"started", "finished"}, "state")
        _string(data["name"], "name")
    else:
        _exact_fields(data, {"message", "created_at"}, {"data"}, record_type)
        _string(data["message"], "message")
    _number(data["created_at"], "created_at", minimum=0)
    if "data" in data:
        _json_object(data["data"], "data")


def _validate_run_result(data: Mapping[str, Any]) -> None:
    _exact_fields(data, {"created_at"}, {"content", "data"}, "run_result")
    _number(data["created_at"], "created_at", minimum=0)
    if "content" not in data and "data" not in data:
        raise ValueError("run_result requires content or data")
    if "content" in data:
        _string(data["content"], "content")
    if "data" in data:
        _json_value(data["data"], "data")


def _validate_stored_text(value: Any, label: str) -> None:
    data = _mapping(value, label)
    if "inline" in data:
        _exact_fields(data, {"inline"}, set(), label)
        _string(data["inline"], f"{label}.inline", allow_empty=True)
        return
    _exact_fields(data, {"blob", "preview"}, set(), label)
    _validate_blob_ref(data["blob"], f"{label}.blob")
    _string(data["preview"], f"{label}.preview", allow_empty=True)


def _validate_blob_ref(value: Any, label: str, *, text: bool = True) -> None:
    data = _mapping(value, label)
    _exact_fields(
        data,
        {"blob_id", "byte_size", "char_count", "mime_type", "compression"},
        set(),
        label,
    )
    _string(data["blob_id"], f"{label}.blob_id")
    _non_negative_integer(data["byte_size"], f"{label}.byte_size")
    if text:
        _non_negative_integer(data["char_count"], f"{label}.char_count")
    elif data["char_count"] is not None or not str(data["mime_type"]).startswith("image/"):
        raise ValueError(f"{label} must reference image bytes with no character count")
    _string(data["mime_type"], f"{label}.mime_type")
    _enum(data["compression"], {"gzip"}, f"{label}.compression")


def _validate_attachment_refs(value: Any, *, images: bool) -> None:
    if not isinstance(value, list):
        raise ValueError("attachment references must be an array")
    for item in value:
        reference = _mapping(item, "attachment reference")
        _exact_fields(reference, {"filename", "blob"}, set(), "attachment reference")
        _string(reference["filename"], "attachment filename")
        _validate_blob_ref(reference["blob"], "attachment blob", text=not images)


def _validate_usage(data: Mapping[str, Any]) -> None:
    _exact_fields(data, set(), set(USAGE_FIELDS), "usage")
    if not data:
        raise ValueError("usage must not be empty")
    for field_name, value in data.items():
        if field_name == "input_breakdown":
            breakdown = _mapping(value, field_name)
            _exact_fields(
                breakdown,
                {"history", "user_input", "system_prompt", "dynamic_prompt", "tool_schema"},
                set(),
                field_name,
            )
            for source, tokens in breakdown.items():
                _non_negative_integer(tokens, f"input_breakdown.{source}")
        else:
            _non_negative_integer(value, field_name)


def _stored_text_has_content(value: Any) -> bool:
    if not isinstance(value, Mapping):
        return False
    if "inline" in value:
        return bool(value.get("inline"))
    return bool(value.get("preview")) or int((value.get("blob") or {}).get("char_count") or 0) > 0


def _copy_optional(target: dict[str, Any], source: Mapping[str, Any], *names: str) -> None:
    for name in names:
        value = source.get(name)
        if value is not None and value != "":
            target[name] = deepcopy(value)


def _exact_fields(
    data: Mapping[str, Any],
    required: set[str] | frozenset[str],
    optional: set[str] | frozenset[str],
    label: str,
) -> None:
    fields = set(data)
    missing = set(required) - fields
    unknown = fields - set(required) - set(optional)
    if missing:
        raise ValueError(f"{label} missing fields: {', '.join(sorted(missing))}")
    if unknown:
        raise ValueError(f"{label} has unknown fields: {', '.join(sorted(unknown))}")


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be an object")
    return value


def _string(value: Any, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        suffix = "" if allow_empty else " non-empty"
        raise ValueError(f"{label} must be a{suffix} string")
    return value


def _nullable_string(value: Any, label: str) -> None:
    if value is not None:
        _string(value, label)


def _enum(value: Any, allowed: set[str] | frozenset[str], label: str) -> str:
    text = _string(value, label)
    if text not in allowed:
        raise ValueError(f"unsupported {label}: {text!r}")
    return text


def _non_negative_integer(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return value


def _integer(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer")
    return value


def _number(value: Any, label: str, *, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    number = float(value)
    if not math.isfinite(number) or (minimum is not None and number < minimum):
        raise ValueError(f"{label} is outside the allowed range")
    return number


def _string_list(value: Any, label: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be an array")
    result = [_string(item, f"{label} item") for item in value]
    if len(result) != len(set(result)):
        raise ValueError(f"{label} must not contain duplicates")
    return result


def _json_object(value: Any, label: str) -> Mapping[str, Any]:
    data = _mapping(value, label)
    _json_value(data, label)
    return data


def _json_value(value: Any, label: str) -> None:
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        json.loads(encoded)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} must be valid JSON") from exc


__all__ = [
    "EVENT_TYPES",
    "PERMISSION_MODES",
    "RECORD_TYPES",
    "RUN_JOURNAL_SCHEMA_VERSION",
    "RunEventSequence",
    "STREAM_TEXT_EVENT_TYPES",
    "TEXT_EVENT_TYPES",
    "TOOL_EVENT_TYPES",
    "TRANSIENT_EVENT_TYPES",
    "ToolRefRegistry",
    "canonical_journal_context",
    "canonical_run_event",
    "canonical_run_opened",
    "canonical_run_record",
    "canonical_stream_text_event",
    "canonical_usage_event",
    "decode_record_row",
    "encode_record_row",
    "indexed_stream_event",
    "validate_record_payload",
    "validate_record_rows",
    "validate_transient_event",
]
