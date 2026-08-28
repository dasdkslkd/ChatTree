from __future__ import annotations

import json
import math
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .types import RunKind


RUN_JOURNAL_SCHEMA_VERSION = 2

STREAM_TEXT_EVENT_TYPES = frozenset({
    "reasoning_delta",
    "content_delta",
    "process_content_delta",
})

TEXT_EVENT_TYPES = frozenset({
    "reasoning_delta",
    "process_content_delta",
})

EVENT_TYPES = frozenset({
    "run_anchor_bound",
    "run_target_bound",
    "run_cancellation_parent_updated",
    "run_status_changed",
    "run_stop_requested",
    "permission_mode_changed",
    "assistant_message_bound",
    "run_finished",
    *TEXT_EVENT_TYPES,
    "usage_updated",
    "tool_call_declared",
    "tool_call_arguments",
    "tool_calls_committed",
    "tool_execution_started",
    "tool_progress",
    "tool_approval",
    "tool_result",
    "child_run_started",
    "command_started",
    "command_output",
    "workflow_phase",
    "workflow_log",
    "run_result",
})

TOOL_EVENT_TYPES = frozenset({
    "tool_call_declared",
    "tool_call_arguments",
    "tool_calls_committed",
    "tool_execution_started",
    "tool_progress",
    "tool_approval",
    "tool_result",
})

PERMISSION_MODES = frozenset({
    "default",
    "dont_ask",
    "bypass_permissions",
    "auto_approve",
    "modify_only",
    "ask_always",
    "plan",
})

USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cached_tokens",
    "reasoning_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)

_HEADER_FIELDS = frozenset({
    "v",
    "kind",
    "created_at",
    "summary",
    "anchor_node_id",
    "target_node_id",
    "created_by_run_id",
    "cancellation_parent_run_id",
    "context",
})

_CONTEXT_FIELDS = {
    RunKind.CHAT.value: frozenset({"provider_id", "model_id", "permission_mode"}),
    RunKind.SIDE_QUESTION.value: frozenset({"provider_id", "model_id", "permission_mode"}),
    RunKind.DIRECT_RESPONSE.value: frozenset({"provider_id", "model_id", "permission_mode"}),
    RunKind.SUBAGENT.value: frozenset({
        "task",
        "agent_name",
        "provider_id",
        "model_id",
        "context_mode",
        "task_context_mode",
        "delivery_policy",
        "permission_mode",
    }),
    RunKind.WORKFLOW_STEP.value: frozenset({
        "task",
        "agent_name",
        "provider_id",
        "model_id",
        "context_mode",
        "task_context_mode",
        "delivery_policy",
        "permission_mode",
    }),
    RunKind.COMMAND.value: frozenset({"command", "cwd", "shell", "shell_id"}),
    RunKind.WORKFLOW.value: frozenset({"script", "args", "budget", "permission_mode"}),
}

_CONTEXT_REQUIRED_FIELDS = {
    RunKind.SUBAGENT.value: frozenset({
        "task",
        "agent_name",
        "context_mode",
        "task_context_mode",
        "delivery_policy",
        "permission_mode",
    }),
    RunKind.WORKFLOW_STEP.value: frozenset({
        "task",
        "agent_name",
        "context_mode",
        "task_context_mode",
        "delivery_policy",
        "permission_mode",
    }),
    RunKind.COMMAND.value: frozenset({"command", "cwd", "shell"}),
    RunKind.WORKFLOW.value: frozenset({"script", "args", "budget"}),
}

_FORBIDDEN_EXTENSION_FIELDS = frozenset({
    "run_id",
    "conversation_id",
    "kind",
    "event_index",
    "type",
    "event_type",
    "created_by_run_id",
    "agent_name",
    "provider_id",
    "model_id",
    "anchor_node_id",
    "target_node_id",
    "tool_call_id",
    "function",
    "tool_call",
    "tool_calls",
})


def canonical_run_event(event_type: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Build one validated canonical run event for RunManager.append_event."""
    data = deepcopy(dict(payload))
    validate_event_payload(event_type, data)
    return {"event_type": event_type, **data}


def indexed_run_event(
    event_index: int,
    event: Mapping[str, Any],
) -> dict[str, Any]:
    """Attach the sole stream envelope field to one canonical run event."""
    index = _non_negative_integer(event_index, "event_index")
    data = deepcopy(dict(event))
    if "event_index" in data:
        raise ValueError("canonical run event must not contain event_index before indexing")
    event_type = data.pop("event_type", None)
    if not isinstance(event_type, str) or not event_type:
        raise ValueError("canonical run event requires event_type")
    validate_event_payload(event_type, data)
    return {"event_index": index, "event_type": event_type, **data}


def encode_event_row(event: Mapping[str, Any]) -> list[Any]:
    """Encode one indexed canonical event as the compact V2 JSONL row."""
    data = deepcopy(dict(event))
    event_index = data.pop("event_index", None)
    event_type = data.pop("event_type", None)
    if not isinstance(event_type, str) or not event_type:
        raise ValueError("indexed canonical event requires event_type")
    index = _non_negative_integer(event_index, "event_index")
    validate_event_payload(event_type, data)
    return [index, event_type, data]


def decode_event_row(row: Any) -> dict[str, Any]:
    """Decode and exact-validate one compact V2 JSONL row."""
    if not isinstance(row, list) or len(row) != 3:
        raise ValueError("run journal event row must be a three-item array")
    event_index, event_type, payload = row
    index = _non_negative_integer(event_index, "event_index")
    if not isinstance(event_type, str) or not event_type:
        raise ValueError("event_type must be a non-empty string")
    validate_event_payload(event_type, payload)
    return {
        "event_index": index,
        "event_type": event_type,
        **deepcopy(dict(payload)),
    }


def canonical_journal_context(
    kind: RunKind | str,
    metadata: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Project and validate the immutable kind-specific V2 context."""
    kind_value = kind.value if isinstance(kind, RunKind) else str(kind)
    source = dict(metadata or {})
    context: dict[str, Any] = {}

    if kind_value in {
        RunKind.CHAT.value,
        RunKind.SIDE_QUESTION.value,
        RunKind.DIRECT_RESPONSE.value,
    }:
        _copy_non_empty(context, source, "provider_id", "model_id")
        permission_mode = source.get("tool_permission_mode") or source.get(
            "permission_mode"
        )
        if permission_mode:
            context["permission_mode"] = permission_mode
    elif kind_value in {RunKind.SUBAGENT.value, RunKind.WORKFLOW_STEP.value}:
        context.update({
            "task": _json_text(source.get("delegated_task", "")),
            "agent_name": str(source.get("agent_name") or ""),
            "context_mode": str(source.get("context_mode") or "fresh"),
            "task_context_mode": str(
                source.get("task_context_mode") or "detached"
            ),
            "delivery_policy": str(source.get("delivery_policy") or "auto"),
            "permission_mode": str(source.get("permission_mode") or "default"),
        })
        _copy_non_empty(context, source, "provider_id", "model_id")
    elif kind_value == RunKind.COMMAND.value:
        shell = source.get("shell")
        shell_name = (
            str(shell.get("executable") or shell.get("id") or "")
            if isinstance(shell, Mapping)
            else str(shell or "")
        )
        context.update({
            "command": str(source.get("command") or ""),
            "cwd": str(source.get("cwd") or ""),
            "shell": shell_name,
        })
        if source.get("shell_id"):
            context["shell_id"] = str(source["shell_id"])
    elif kind_value == RunKind.WORKFLOW.value:
        context.update({
            "script": str(source.get("script") or ""),
            "args": deepcopy(source.get("args") or {}),
            "budget": deepcopy(source.get("budget") or {}),
        })
        if source.get("permission_mode"):
            context["permission_mode"] = source["permission_mode"]

    if kind_value not in _CONTEXT_FIELDS:
        raise ValueError(f"unsupported run kind: {kind_value!r}")
    _exact_fields(
        context,
        required=_CONTEXT_REQUIRED_FIELDS.get(kind_value, frozenset()),
        optional=(
            _CONTEXT_FIELDS[kind_value]
            - _CONTEXT_REQUIRED_FIELDS.get(kind_value, frozenset())
        ),
        label=f"{kind_value} journal context",
    )
    _validate_context(kind_value, context)
    return context


def canonical_journal_header(run: Mapping[str, Any]) -> dict[str, Any]:
    """Project immutable RunRecord fields onto the V2 journal header."""
    data = dict(run)
    kind = str(data.get("kind") or "")
    context = canonical_journal_context(kind, data.get("metadata"))

    header: dict[str, Any] = {
        "v": RUN_JOURNAL_SCHEMA_VERSION,
        "kind": kind,
        "created_at": data.get("created_at"),
        "summary": str(data.get("summary") or ""),
        "context": context,
    }
    for field_name in (
        "anchor_node_id",
        "target_node_id",
        "created_by_run_id",
        "cancellation_parent_run_id",
    ):
        if data.get(field_name):
            header[field_name] = str(data[field_name])
    validate_journal_header(header)
    return header


def canonical_stream_text_event(
    event_type: str,
    text: str,
) -> dict[str, Any] | None:
    """Project a model text delta without guessing final-answer semantics."""
    if event_type not in STREAM_TEXT_EVENT_TYPES:
        raise ValueError(f"unsupported model text event type: {event_type!r}")
    if not text:
        return None
    journal_event_type = (
        "reasoning_delta"
        if event_type == "reasoning_delta"
        else "process_content_delta"
    )
    return canonical_run_event(journal_event_type, {"text": text})


def canonical_usage_event(usage: Mapping[str, Any]) -> dict[str, Any]:
    """Project provider usage onto the provider-neutral journal schema."""
    payload = {
        field_name: usage[field_name]
        for field_name in USAGE_FIELDS
        if field_name in usage
    }
    return canonical_run_event("usage_updated", payload)


@dataclass
class ToolRefRegistry:
    """Own run-local tool identities and emit their canonical declaration events."""

    _ref_by_call_id: dict[str, int] = field(default_factory=dict)

    def declare_round(
        self,
        tool_calls: Iterable[Mapping[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[int]]:
        normalized: list[tuple[str, str, str]] = []
        seen_call_ids = set(self._ref_by_call_id)
        for raw_call in tool_calls:
            call = _mapping(raw_call, "provider tool call")
            function = _mapping(call.get("function"), "provider tool call function")
            call_id = _string(call.get("id"), "provider tool call id")
            name = _string(function.get("name"), "provider tool call name")
            if call_id in seen_call_ids:
                raise ValueError(f"tool_call_id may be declared only once: {call_id}")
            seen_call_ids.add(call_id)
            arguments = function.get("arguments")
            if isinstance(arguments, Mapping):
                arguments_text = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
            elif arguments is None or arguments == "":
                arguments_text = "{}"
            elif isinstance(arguments, str):
                arguments_text = arguments
            else:
                raise ValueError("provider tool call arguments must be a string or object")
            normalized.append((call_id, name, arguments_text))

        events: list[dict[str, Any]] = []
        refs: list[int] = []
        for call_id, name, arguments_text in normalized:
            ref = len(self._ref_by_call_id)
            self._ref_by_call_id[call_id] = ref
            refs.append(ref)
            events.append(canonical_run_event("tool_call_declared", {
                "ref": ref,
                "tool_call_id": call_id,
                "name": name,
            }))
            events.append(canonical_run_event("tool_call_arguments", {
                "ref": ref,
                "mode": "replace",
                "text": arguments_text,
            }))
        if not refs:
            return [], []
        events.append(canonical_run_event("tool_calls_committed", {"refs": refs}))
        return events, refs

    def ref_for(self, tool_call_id: Any) -> int:
        call_id = str(tool_call_id or "")
        if call_id not in self._ref_by_call_id:
            raise KeyError(call_id)
        return self._ref_by_call_id[call_id]


def validate_journal_header(header: Mapping[str, Any]) -> None:
    data = _mapping(header, "journal header")
    _exact_fields(
        data,
        required={"v", "kind", "created_at", "summary", "context"},
        optional=_HEADER_FIELDS - {"v", "kind", "created_at", "summary", "context"},
        label="journal header",
    )
    if _integer(data["v"], "journal header v") != RUN_JOURNAL_SCHEMA_VERSION:
        raise ValueError(
            f"journal header v must be {RUN_JOURNAL_SCHEMA_VERSION}"
        )
    kind = _enum(data["kind"], set(_CONTEXT_FIELDS), "journal header kind")
    _number(data["created_at"], "journal header created_at", minimum=0)
    _string(data["summary"], "journal header summary", allow_empty=True)
    for field_name in (
        "anchor_node_id",
        "target_node_id",
        "created_by_run_id",
        "cancellation_parent_run_id",
    ):
        if field_name in data:
            _string(data[field_name], f"journal header {field_name}")
    context = _mapping(data["context"], "journal header context")
    _exact_fields(
        context,
        required=_CONTEXT_REQUIRED_FIELDS.get(kind, frozenset()),
        optional=_CONTEXT_FIELDS[kind] - _CONTEXT_REQUIRED_FIELDS.get(kind, frozenset()),
        label=f"{kind} journal context",
    )
    _validate_context(kind, context)


def validate_event_payload(event_type: str, payload: Mapping[str, Any]) -> None:
    if event_type not in EVENT_TYPES:
        raise ValueError(f"unsupported run event type: {event_type!r}")
    data = _mapping(payload, f"{event_type} payload")

    if event_type == "run_anchor_bound":
        _exact_fields(data, {"anchor_node_id"}, set(), event_type)
        _string(data["anchor_node_id"], "anchor_node_id")
    elif event_type == "run_target_bound":
        _exact_fields(data, {"target_node_id"}, set(), event_type)
        _nullable_string(data["target_node_id"], "target_node_id")
    elif event_type == "run_cancellation_parent_updated":
        _exact_fields(data, {"parent_run_id"}, set(), event_type)
        _nullable_string(data["parent_run_id"], "parent_run_id")
    elif event_type == "run_status_changed":
        _exact_fields(data, {"status"}, set(), event_type)
        _enum(data["status"], {"running", "waiting_approval", "stopping"}, "status")
    elif event_type == "run_stop_requested":
        _exact_fields(data, set(), set(), event_type)
    elif event_type == "permission_mode_changed":
        _exact_fields(data, {"permission_mode"}, set(), event_type)
        _enum(data["permission_mode"], PERMISSION_MODES, "permission_mode")
    elif event_type == "assistant_message_bound":
        _exact_fields(data, {"assistant_message_id"}, set(), event_type)
        _string(data["assistant_message_id"], "assistant_message_id")
    elif event_type == "run_finished":
        _exact_fields(data, {"status", "finished_at"}, {"error"}, event_type)
        _enum(
            data["status"],
            {"completed", "failed", "cancelled", "interrupted", "stopped"},
            "status",
        )
        _number(data["finished_at"], "finished_at", minimum=0)
        if "error" in data:
            _string(data["error"], "error")
    elif event_type in TEXT_EVENT_TYPES:
        _exact_fields(data, {"text"}, set(), event_type)
        _string(data["text"], "text")
    elif event_type == "usage_updated":
        _validate_usage(data)
    elif event_type == "tool_call_declared":
        _exact_fields(data, {"ref", "tool_call_id", "name"}, set(), event_type)
        _non_negative_integer(data["ref"], "ref")
        _string(data["tool_call_id"], "tool_call_id")
        _string(data["name"], "name")
    elif event_type == "tool_call_arguments":
        _exact_fields(data, {"ref", "mode", "text"}, set(), event_type)
        _non_negative_integer(data["ref"], "ref")
        _enum(data["mode"], {"append", "replace"}, "mode")
        _string(data["text"], "text")
    elif event_type == "tool_calls_committed":
        _exact_fields(data, {"refs"}, set(), event_type)
        refs = _integer_list(data["refs"], "refs")
        if not refs:
            raise ValueError("refs must not be empty")
        if len(refs) != len(set(refs)):
            raise ValueError("refs must not contain duplicates")
    elif event_type == "tool_execution_started":
        _exact_fields(data, {"ref"}, set(), event_type)
        _non_negative_integer(data["ref"], "ref")
    elif event_type == "tool_progress":
        _validate_tool_progress(data)
    elif event_type == "tool_approval":
        _validate_tool_approval(data)
    elif event_type == "tool_result":
        _validate_tool_result(data)
    elif event_type == "child_run_started":
        _validate_child_run_started(data)
    elif event_type == "command_started":
        _exact_fields(data, {"pid"}, set(), event_type)
        if _integer(data["pid"], "pid") <= 0:
            raise ValueError("pid must be greater than 0")
    elif event_type == "command_output":
        _exact_fields(data, {"channel", "text"}, set(), event_type)
        _enum(data["channel"], {"stdout", "stderr"}, "channel")
        _string(data["text"], "text")
    elif event_type == "workflow_phase":
        _exact_fields(data, {"state", "name"}, {"data"}, event_type)
        _enum(data["state"], {"started", "finished"}, "state")
        _string(data["name"], "name")
        if "data" in data:
            _extension_object(data["data"], "data")
    elif event_type == "workflow_log":
        _exact_fields(data, {"message"}, {"data"}, event_type)
        _string(data["message"], "message")
        if "data" in data:
            _extension_object(data["data"], "data")
    elif event_type == "run_result":
        _exact_fields(data, set(), {"content", "data"}, event_type)
        if not data:
            raise ValueError("run_result requires content or data")
        if "content" in data:
            _string(data["content"], "content", allow_empty=True)
        if "data" in data:
            _json_value(data["data"], "data")


@dataclass
class RunEventSequence:
    """Validate ordering and references while a canonical journal is appended."""

    kind: str
    next_index: int = 0
    terminal_seen: bool = False
    lifecycle_status: str = "running"
    command_started: bool = False
    run_result_seen: bool = False
    active_workflow_phases: set[str] = field(default_factory=set)
    next_tool_ref: int = 0
    declared_tool_refs: set[int] = field(default_factory=set)
    declared_tool_call_ids: set[str] = field(default_factory=set)
    committed_tool_refs: set[int] = field(default_factory=set)
    started_tool_refs: set[int] = field(default_factory=set)
    finished_tool_refs: set[int] = field(default_factory=set)
    approval_request_by_ref: dict[int, str] = field(default_factory=dict)
    finished_approval_refs: set[int] = field(default_factory=set)
    last_tool_progress: dict[str, Any] | None = None
    last_usage: dict[str, int] | None = None
    stop_requested: bool = False
    assistant_message_bound: bool = False

    def append(self, row: Any) -> None:
        if self.terminal_seen:
            raise ValueError("run_finished must be the last journal event")
        if not isinstance(row, list) or len(row) != 3:
            raise ValueError("run journal event row must be a three-item array")
        event_index, event_type, payload = row
        if _integer(event_index, "event_index") != self.next_index:
            raise ValueError(
                f"run journal expected event_index {self.next_index}, got {event_index}"
            )
        if not isinstance(event_type, str):
            raise ValueError("event_type must be a string")
        validate_event_payload(event_type, payload)
        self._apply_kind_semantics(event_type, payload)
        self._apply_semantics(event_type, payload)
        self.next_index += 1
        self.terminal_seen = event_type == "run_finished"

    def _apply_semantics(self, event_type: str, payload: Mapping[str, Any]) -> None:
        if event_type == "run_status_changed":
            next_status = str(payload["status"])
            if next_status == self.lifecycle_status:
                raise ValueError("duplicate run lifecycle status is not allowed")
            allowed = {
                "running": {"waiting_approval", "stopping"},
                "waiting_approval": {"running", "stopping"},
                "stopping": set(),
            }
            if next_status not in allowed[self.lifecycle_status]:
                raise ValueError(
                    f"invalid run lifecycle transition: {self.lifecycle_status} -> {next_status}"
                )
            self.lifecycle_status = next_status
        elif event_type == "run_stop_requested":
            self.lifecycle_status = "stopping"
        if event_type == "usage_updated":
            usage = {
                field_name: int(payload.get(field_name, 0))
                for field_name in USAGE_FIELDS
            }
            if self.last_usage is not None:
                if usage == self.last_usage:
                    raise ValueError("duplicate cumulative usage is not allowed")
                regressed = [
                    field_name
                    for field_name in USAGE_FIELDS
                    if usage[field_name] < self.last_usage[field_name]
                ]
                if regressed:
                    raise ValueError(
                        "cumulative usage cannot decrease: "
                        + ", ".join(regressed)
                    )
            self.last_usage = usage
        if event_type == "tool_progress":
            progress = deepcopy(dict(payload))
            if progress == self.last_tool_progress:
                raise ValueError("consecutive duplicate tool progress is not allowed")
            self.last_tool_progress = progress
        else:
            self.last_tool_progress = None
        if event_type == "tool_call_declared":
            ref = int(payload["ref"])
            if ref != self.next_tool_ref:
                raise ValueError(
                    f"tool ref must be declared as {self.next_tool_ref}, got {ref}"
                )
            tool_call_id = str(payload["tool_call_id"])
            if tool_call_id in self.declared_tool_call_ids:
                raise ValueError("tool_call_id may be declared only once")
            self.declared_tool_refs.add(ref)
            self.declared_tool_call_ids.add(tool_call_id)
            self.next_tool_ref += 1
            return
        if event_type == "tool_calls_committed":
            refs = {int(ref) for ref in payload["refs"]}
            self._require_declared(refs)
            if refs & self.committed_tool_refs:
                raise ValueError("tool ref may be committed only once")
            self.committed_tool_refs.update(refs)
            return
        if "ref" not in payload:
            if event_type == "run_stop_requested":
                if self.stop_requested:
                    raise ValueError("run_stop_requested may appear only once")
                self.stop_requested = True
            elif event_type == "assistant_message_bound":
                if self.assistant_message_bound:
                    raise ValueError("assistant_message_bound may appear only once")
                self.assistant_message_bound = True
            return
        ref = int(payload["ref"])
        self._require_declared({ref})
        if event_type == "tool_call_arguments":
            if ref in self.committed_tool_refs:
                raise ValueError("tool arguments cannot change after commit")
            return
        if event_type == "tool_execution_started":
            if ref not in self.committed_tool_refs:
                raise ValueError("tool execution requires a committed ref")
            if ref in self.started_tool_refs:
                raise ValueError("tool execution may start only once")
            self.started_tool_refs.add(ref)
        elif event_type in {"tool_progress", "tool_approval", "tool_result"}:
            if ref not in self.started_tool_refs:
                raise ValueError(f"{event_type} requires tool execution to start first")
            if ref in self.finished_tool_refs:
                raise ValueError(f"{event_type} cannot follow a terminal tool result")
            if event_type == "tool_approval":
                self._apply_tool_approval(ref, payload)
            elif event_type == "tool_result":
                self.finished_tool_refs.add(ref)

    def _require_declared(self, refs: set[int]) -> None:
        missing = refs - self.declared_tool_refs
        if missing:
            raise ValueError(f"tool refs must be declared first: {sorted(missing)}")

    def _apply_tool_approval(self, ref: int, payload: Mapping[str, Any]) -> None:
        phase = str(payload["phase"])
        if phase == "requested":
            if ref in self.approval_request_by_ref or ref in self.finished_approval_refs:
                raise ValueError("tool approval may be requested only once per ref")
            self.approval_request_by_ref[ref] = str(payload["approval_id"])
            return
        if phase == "resolved":
            if self.approval_request_by_ref.get(ref) != str(payload["approval_id"]):
                raise ValueError("tool approval resolution requires its matching request")
            if ref in self.finished_approval_refs:
                raise ValueError("tool approval may be resolved only once")
            self.finished_approval_refs.add(ref)
            return
        if ref in self.approval_request_by_ref or ref in self.finished_approval_refs:
            raise ValueError("reused approval is mutually exclusive with request and resolution")
        self.finished_approval_refs.add(ref)

    def _apply_kind_semantics(
        self,
        event_type: str,
        payload: Mapping[str, Any],
    ) -> None:
        if self.kind not in _CONTEXT_FIELDS:
            raise ValueError(f"unsupported run kind: {self.kind!r}")
        if self.run_result_seen:
            if event_type == "run_result":
                raise ValueError("run_result may appear only once")
            if event_type != "run_finished":
                raise ValueError("run_result must be followed by run_finished")
        if event_type in {"command_started", "command_output"} and self.kind != RunKind.COMMAND.value:
            raise ValueError(f"{event_type} is valid only for command runs")
        if event_type in {"workflow_phase", "workflow_log"} and self.kind != RunKind.WORKFLOW.value:
            raise ValueError(f"{event_type} is valid only for workflow runs")
        if event_type == "run_result":
            if self.kind not in {RunKind.COMMAND.value, RunKind.WORKFLOW.value}:
                raise ValueError("run_result is valid only for command or workflow runs")
            if self.kind == RunKind.COMMAND.value:
                data = _mapping(payload.get("data"), "command run_result data")
                _exact_fields(
                    data,
                    {"exit_code", "duration_seconds"},
                    set(),
                    "command run_result data",
                )
                if data["exit_code"] is not None:
                    _integer(data["exit_code"], "exit_code")
                    if not self.command_started:
                        raise ValueError(
                            "command run_result with an exit code requires command_started"
                        )
                _number(data["duration_seconds"], "duration_seconds", minimum=0)
                if "content" in payload:
                    raise ValueError("command run_result must not contain content")
            elif self.active_workflow_phases:
                raise ValueError("workflow phases must finish before run_result")
            self.run_result_seen = True
        elif event_type == "command_started":
            if self.command_started:
                raise ValueError("command_started may appear only once")
            self.command_started = True
        elif event_type == "command_output" and not self.command_started:
            raise ValueError("command_output requires command_started")
        elif event_type == "workflow_phase":
            name = str(payload["name"])
            if payload["state"] == "started":
                if name in self.active_workflow_phases:
                    raise ValueError("workflow phase may not start twice")
                self.active_workflow_phases.add(name)
            else:
                if name not in self.active_workflow_phases:
                    raise ValueError("workflow phase must start before it finishes")
                self.active_workflow_phases.remove(name)
        elif event_type == "run_finished":
            if payload["status"] == "completed" and self.kind in {
                RunKind.COMMAND.value,
                RunKind.WORKFLOW.value,
            } and not self.run_result_seen:
                raise ValueError(f"completed {self.kind} run requires run_result")


def validate_event_rows(rows: Iterable[Any], *, kind: RunKind | str) -> None:
    kind_value = kind.value if isinstance(kind, RunKind) else str(kind)
    sequence = RunEventSequence(kind=kind_value)
    for row in rows:
        sequence.append(row)


def _validate_context(kind: str, context: Mapping[str, Any]) -> None:
    for field_name in ("provider_id", "model_id", "agent_name", "shell_id"):
        if field_name in context:
            _string(context[field_name], field_name)
    if "permission_mode" in context:
        _enum(context["permission_mode"], PERMISSION_MODES, "permission_mode")
    if kind in {RunKind.SUBAGENT.value, RunKind.WORKFLOW_STEP.value}:
        _string(context["task"], "task", allow_empty=True)
        _enum(context["context_mode"], {"fresh", "fork"}, "context_mode")
        _enum(context["task_context_mode"], {"attached", "detached"}, "task_context_mode")
        _enum(context["delivery_policy"], {"auto", "silent", "notify"}, "delivery_policy")
    elif kind == RunKind.COMMAND.value:
        for field_name in ("command", "cwd", "shell"):
            _string(context[field_name], field_name)
    elif kind == RunKind.WORKFLOW.value:
        _string(context["script"], "script")
        _json_object(context["args"], "args")
        _json_object(context["budget"], "budget")


def _validate_usage(data: Mapping[str, Any]) -> None:
    _exact_fields(
        data,
        {"input_tokens", "output_tokens", "total_tokens"},
        set(USAGE_FIELDS) - {"input_tokens", "output_tokens", "total_tokens"},
        "usage_updated",
    )
    for field_name, value in data.items():
        _non_negative_integer(value, field_name)


def _validate_tool_progress(data: Mapping[str, Any]) -> None:
    _exact_fields(
        data,
        {"ref", "phase"},
        {"message", "completed", "total", "data"},
        "tool_progress",
    )
    _non_negative_integer(data["ref"], "ref")
    phase = _string(data["phase"], "phase")
    if "message" in data:
        _string(data["message"], "message")
    for field_name in ("completed", "total"):
        if field_name in data:
            _non_negative_integer(data[field_name], field_name)
    if "completed" in data and "total" in data and data["completed"] > data["total"]:
        raise ValueError("completed must not exceed total")
    extension = None
    if "data" in data:
        extension = _extension_object(data["data"], "data")
    if (
        phase == "running"
        and "message" not in data
        and "completed" not in data
        and "total" not in data
        and (extension is None or set(extension) <= {"elapsed_ms"})
    ):
        raise ValueError("elapsed-only running heartbeat is not a timeline event")


def _validate_tool_approval(data: Mapping[str, Any]) -> None:
    phase = data.get("phase")
    if phase == "requested":
        _exact_fields(
            data,
            {"ref", "phase", "approval_id", "risk_level", "reason", "suggested_actions", "created_at"},
            {"expires_at"},
            "tool_approval requested",
        )
        _string(data["approval_id"], "approval_id")
        _string(data["risk_level"], "risk_level")
        _string(data["reason"], "reason")
        actions = data["suggested_actions"]
        if not isinstance(actions, list) or not actions:
            raise ValueError("suggested_actions must be a non-empty array")
        for index, action in enumerate(actions):
            _string(action, f"suggested_actions[{index}]")
        _number(data["created_at"], "created_at", minimum=0)
        if "expires_at" in data:
            _number(data["expires_at"], "expires_at", minimum=0)
    elif phase == "resolved":
        _exact_fields(
            data,
            {"ref", "phase", "approval_id", "decision"},
            {"scope"},
            "tool_approval resolved",
        )
        _string(data["approval_id"], "approval_id")
        decision = _enum(
            data["decision"],
            {"approved", "denied", "expired", "cancelled"},
            "decision",
        )
        if "scope" in data:
            _enum(data["scope"], {"once", "session"}, "scope")
        if decision != "approved" and "scope" in data:
            raise ValueError("scope is valid only for an approved decision")
    elif phase == "reused":
        _exact_fields(data, {"ref", "phase", "scope"}, {"reason"}, "tool_approval reused")
        if data["scope"] != "session":
            raise ValueError("reused approval scope must be session")
        if "reason" in data:
            _string(data["reason"], "reason")
    else:
        raise ValueError("tool_approval phase must be requested, resolved, or reused")
    _non_negative_integer(data["ref"], "ref")


def _validate_tool_result(data: Mapping[str, Any]) -> None:
    _exact_fields(
        data,
        {"ref", "status", "output"},
        {"raw_output", "result_id", "error", "data"},
        "tool_result",
    )
    _non_negative_integer(data["ref"], "ref")
    _enum(data["status"], {"completed", "failed", "cancelled"}, "status")
    output = _string(data["output"], "output", allow_empty=True)
    if "raw_output" in data:
        raw_output = _string(data["raw_output"], "raw_output", allow_empty=True)
        if raw_output == output:
            raise ValueError("raw_output must be omitted when it equals output")
    for field_name in ("result_id", "error"):
        if field_name in data:
            _string(data[field_name], field_name)
    if "data" in data:
        _extension_object(data["data"], "data")


def _validate_child_run_started(data: Mapping[str, Any]) -> None:
    _exact_fields(
        data,
        {"child_run_id", "kind", "summary", "created_at"},
        {"ref", "anchor_node_id", "target_node_id"},
        "child_run_started",
    )
    if "ref" in data:
        _non_negative_integer(data["ref"], "ref")
    _string(data["child_run_id"], "child_run_id")
    _enum(data["kind"], {"subagent", "workflow_step", "command", "workflow"}, "kind")
    _string(data["summary"], "summary", allow_empty=True)
    _number(data["created_at"], "created_at", minimum=0)
    for field_name in ("anchor_node_id", "target_node_id"):
        if field_name in data:
            _string(data[field_name], field_name)


def _copy_non_empty(
    target: dict[str, Any],
    source: Mapping[str, Any],
    *field_names: str,
) -> None:
    for field_name in field_names:
        if source.get(field_name):
            target[field_name] = str(source[field_name])


def _json_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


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
        raise ValueError(f"{label} is missing fields: {sorted(missing)}")
    if unknown:
        raise ValueError(f"{label} has unknown fields: {sorted(unknown)}")


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be an object")
    if not all(isinstance(key, str) for key in value):
        raise ValueError(f"{label} keys must be strings")
    return value


def _string(value: Any, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        qualifier = "a string" if allow_empty else "a non-empty string"
        raise ValueError(f"{label} must be {qualifier}")
    return value


def _nullable_string(value: Any, label: str) -> None:
    if value is not None:
        _string(value, label)


def _enum(value: Any, allowed: set[str] | frozenset[str], label: str) -> str:
    result = _string(value, label)
    if result not in allowed:
        raise ValueError(f"{label} must be one of {sorted(allowed)}")
    return result


def _integer(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer")
    return value


def _non_negative_integer(value: Any, label: str) -> int:
    result = _integer(value, label)
    if result < 0:
        raise ValueError(f"{label} must be greater than or equal to 0")
    return result


def _number(value: Any, label: str, *, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{label} must be finite")
    if minimum is not None and result < minimum:
        raise ValueError(f"{label} must be greater than or equal to {minimum}")
    return result


def _integer_list(value: Any, label: str) -> list[int]:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be an array")
    return [_non_negative_integer(item, f"{label}[{index}]") for index, item in enumerate(value)]


def _json_object(value: Any, label: str) -> Mapping[str, Any]:
    result = _mapping(value, label)
    for key, item in result.items():
        _json_value(item, f"{label}.{key}")
    return result


def _extension_object(value: Any, label: str) -> Mapping[str, Any]:
    result = _json_object(value, label)
    forbidden = set(result) & _FORBIDDEN_EXTENSION_FIELDS
    if forbidden:
        raise ValueError(f"{label} repeats canonical fields: {sorted(forbidden)}")
    return result


def _json_value(value: Any, label: str) -> None:
    if value is None or isinstance(value, (str, bool)):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{label} must be finite")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _json_value(item, f"{label}[{index}]")
        return
    if isinstance(value, Mapping):
        _json_object(value, label)
        return
    raise ValueError(f"{label} is not a JSON value")
