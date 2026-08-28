from __future__ import annotations

import json
from copy import deepcopy
from time import time
from typing import Any, Iterable

from backend.core.chat.tool_result_format import tool_result_preview
from backend.core.tool_visibility import is_housekeeping_tool
from backend.core.runs.events import (
    canonical_run_event,
    indexed_run_event,
    validate_event_payload,
)
from backend.core.runs.types import TerminalRunResult

TIMELINE_SNAPSHOT_VERSION = 1

TERMINAL_SEMANTIC_STATUSES = {
    "complete": "complete",
    "completed": "complete",
    "error": "error",
    "failed": "error",
    "stopped": "stopped",
    "cancelled": "stopped",
    "interrupted": "stopped",
}

def is_empty_timeline_delta(payload: dict[str, Any]) -> bool:
    event_type = str(payload.get("event_type") or "")
    if event_type not in {
        "reasoning_delta",
        "process_content_delta",
    }:
        return False
    return not str(payload.get("text") or "")


def validate_terminal_timeline_snapshot(
    run: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    terminal_event: dict[str, Any] | None = None,
) -> int:
    if int(snapshot.get("version") or 0) != TIMELINE_SNAPSHOT_VERSION:
        raise ValueError("unsupported run timeline snapshot version")
    run_id = str(run.get("run_id") or run.get("id") or "")
    if not run_id or str(snapshot.get("run_id") or "") != run_id:
        raise ValueError("run timeline snapshot belongs to another run")
    revision = int(snapshot.get("revision") or 0)
    if revision <= 0 or revision != int(run.get("event_count") or 0):
        raise ValueError("run timeline snapshot revision mismatch")
    state = snapshot.get("state")
    if not isinstance(state, dict):
        raise ValueError("run timeline snapshot state is missing")
    run_status = TERMINAL_SEMANTIC_STATUSES.get(str(run.get("status") or ""))
    snapshot_status = TERMINAL_SEMANTIC_STATUSES.get(str(state.get("status") or ""))
    if run_status is None or snapshot_status != run_status:
        raise ValueError("run timeline snapshot status mismatch")
    if terminal_event is not None:
        if terminal_event.get("event_type") != "run_finished":
            raise ValueError("terminal event must be run_finished")
        if int(terminal_event.get("event_index", -1)) != revision - 1:
            raise ValueError("terminal event must end the timeline snapshot")
        event_status = TERMINAL_SEMANTIC_STATUSES.get(
            str(terminal_event.get("status") or "")
        )
        if event_status != run_status:
            raise ValueError("terminal event status mismatch")
    return revision


def terminal_run_result(
    run: dict[str, Any],
    snapshot: dict[str, Any],
) -> TerminalRunResult:
    """Return the single public terminal result projected from a SQL timeline snapshot."""
    validate_terminal_timeline_snapshot(run, snapshot)
    state = snapshot["state"]
    result_payload = state.get("run_result")
    if not isinstance(result_payload, dict):
        result_payload = {}
    result: TerminalRunResult = {
        "status": str(run.get("status") or "completed"),
    }
    content = str(result_payload.get("content") or state.get("answer") or "")
    if content:
        result["content"] = content
    if "data" in result_payload:
        result["result"] = deepcopy(result_payload["data"])
    error = str(state.get("error_message") or "")
    if error:
        result["error"] = error
    task_outcome = (run.get("metadata") or {}).get("task_outcome")
    if isinstance(task_outcome, dict) and task_outcome:
        result["task_outcome"] = deepcopy(task_outcome)
    return result


def persistent_tool_call_id(
    tool_call_id: str | None,
    *,
    run_id: str | None = None,
    run_kind: str | None = None,
) -> str | None:
    value = str(tool_call_id or "")
    if not value:
        return None
    if run_kind == "subagent" and run_id:
        prefix = f"{run_id}:"
        return value if value.startswith(prefix) else f"{prefix}{value}"
    return value


def build_terminal_snapshot(
    run: dict[str, Any],
    events: Iterable[dict[str, Any]],
    status: str,
    error: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Materialize the semantic timeline and its real terminal fact."""
    revision = int(run.get("event_count") or 0) + 1
    run_id = str(run.get("run_id") or run.get("id") or "")
    terminal_data: dict[str, Any] = {
        "status": str(status),
        "finished_at": time(),
    }
    if error:
        terminal_data["error"] = error
    terminal_event = indexed_run_event(
        revision - 1,
        canonical_run_event("run_finished", terminal_data),
    )
    reducer = RunTimelineReducer(
        run_id,
        conversation_id=run.get("conversation_id"),
        node_id=run.get("target_node_id") or run.get("anchor_node_id"),
        run_kind=run.get("kind"),
        assistant_message_id=f"run-answer:{run_id}",
    )
    for event in events:
        reducer.apply(event)
    reducer.apply(terminal_event)
    return reducer.export(revision), terminal_event


class RunTimelineReducer:
    """Reduce one run journal into a serializable, UI-neutral semantic timeline."""

    def __init__(
        self,
        run_id: str,
        *,
        conversation_id: str | None = None,
        node_id: str | None = None,
        run_kind: str | None = None,
        assistant_message_id: str | None = None,
    ) -> None:
        self.run_id = run_id
        self.run_kind = str(run_kind or "")
        self.conversation_id = str(conversation_id or "") or None
        self.node_id = str(node_id or "") or None
        self.status = "running"
        self.assistant_message_id = assistant_message_id
        self.entries: list[dict[str, Any]] = []
        self.tool_calls: list[dict[str, Any]] = []
        self._tool_call_by_id: dict[str, dict[str, Any]] = {}
        self._tool_call_by_ref: dict[int, dict[str, Any]] = {}
        self._active_block_type: str | None = None
        self.answer = ""
        self.error_message = ""
        self.usage_info: dict[str, Any] | None = None
        self.command_output = {"stdout": "", "stderr": ""}
        self.workflow_phases: list[dict[str, Any]] = []
        self.workflow_logs: list[dict[str, Any]] = []
        self.run_result: dict[str, Any] | None = None
        self.result_overrides_by_call_id: dict[str, dict[str, Any]] = {}
        self.result_call_ids_seen: set[str] = set()

    def apply(self, event: dict[str, Any]) -> None:
        payload = dict(event)
        payload.pop("event_index", None)
        event_type = payload.pop("event_type", None)
        if not isinstance(event_type, str) or not event_type:
            raise ValueError("timeline reducer requires canonical event_type")
        validate_event_payload(event_type, payload)
        if event_type == "run_target_bound":
            self.node_id = str(payload.get("target_node_id") or "") or None
        if event_type == "assistant_message_bound":
            self.assistant_message_id = str(payload["assistant_message_id"])
        if event_type == "usage_updated":
            self.usage_info = {
                key: value
                for key, value in payload.items()
                if key in {
                    "input_tokens",
                    "output_tokens",
                    "total_tokens",
                    "cached_tokens",
                    "reasoning_tokens",
                    "cache_creation_input_tokens",
                    "cache_read_input_tokens",
                }
            }
        if payload.get("error"):
            self.error_message = str(payload["error"])

        self._apply_status(event_type, payload)

        if event_type == "reasoning_delta":
            self._append_text("reasoning", str(payload.get("text") or ""))
        elif event_type == "process_content_delta":
            self._append_text("content", str(payload.get("text") or ""))
        elif event_type == "command_output":
            channel = str(payload.get("channel") or "")
            text = str(payload.get("text") or "")
            if channel in self.command_output:
                self.command_output[channel] += text
            self._append_text("content", text)
        elif event_type == "workflow_phase":
            self.workflow_phases.append({
                key: deepcopy(value)
                for key, value in payload.items()
                if key in {"state", "name", "data"}
            })
        elif event_type == "workflow_log":
            log = {
                key: deepcopy(value)
                for key, value in payload.items()
                if key in {"message", "data"}
            }
            self.workflow_logs.append(log)
            self._append_text("content", str(payload.get("message") or ""))
        elif event_type == "run_result":
            self.run_result = {
                key: deepcopy(value)
                for key, value in payload.items()
                if key in {"content", "data"}
            }

        if event_type == "tool_call_declared":
            self._active_block_type = None
            self._declare_tool_call(payload)
        elif event_type == "tool_call_arguments":
            self._apply_tool_arguments(payload)
        elif event_type == "tool_calls_committed":
            self._active_block_type = None
        elif event_type == "tool_execution_started":
            self._update_tool_call(payload, status="running")
        elif event_type == "tool_progress":
            self._update_tool_call(payload, status="running", progress=payload)
        elif event_type == "tool_approval":
            self._active_block_type = None
            self._apply_approval(payload)
        elif event_type == "tool_result":
            self._apply_tool_result(payload)

        if self.status in {"stopping", "finalizing", "complete", "error", "stopped"}:
            self._promote_answer("")

    def snapshot(self) -> dict[str, Any]:
        calls = [dict(call) for call in self.tool_calls]
        call_by_id = {str(call.get("id") or ""): call for call in calls}
        entries: list[dict[str, Any]] = []
        for entry in self.entries:
            if entry.get("type") == "tool_call" and isinstance(entry.get("call"), dict):
                call_id = str(entry["call"].get("id") or "")
                entries.append({"type": "tool_call", "call": call_by_id.get(call_id, dict(entry["call"]))})
                continue
            block = entry.get("block") if isinstance(entry, dict) else None
            if isinstance(block, dict):
                entries.append({
                    "type": "block",
                    "block": {**block, "streaming": self.status == "running"},
                })
        return {
            "run_id": self.run_id,
            "status": self.status,
            "assistant_message_id": self.assistant_message_id,
            "entries": entries,
            "tool_calls": calls,
            "result_overrides_by_call_id": dict(self.result_overrides_by_call_id),
            "answer": self.answer,
            "error_message": self.error_message or None,
            "usage_info": self.usage_info,
            "command_output": dict(self.command_output),
            "workflow_phases": deepcopy(self.workflow_phases),
            "workflow_logs": deepcopy(self.workflow_logs),
            "run_result": deepcopy(self.run_result),
        }

    def export(self, revision: int) -> dict[str, Any]:
        return {
            "version": TIMELINE_SNAPSHOT_VERSION,
            "revision": int(revision),
            "run_id": self.run_id,
            "run_kind": self.run_kind,
            "conversation_id": self.conversation_id,
            "node_id": self.node_id,
            "active_block_type": self._active_block_type,
            "result_call_ids_seen": sorted(self.result_call_ids_seen),
            "state": self.snapshot(),
        }

    @classmethod
    def restore(cls, snapshot: dict[str, Any]) -> "RunTimelineReducer":
        if int(snapshot.get("version") or 0) != TIMELINE_SNAPSHOT_VERSION:
            raise ValueError("unsupported run timeline snapshot version")
        state = snapshot.get("state")
        if not isinstance(state, dict):
            raise ValueError("run timeline snapshot state is missing")
        reducer = cls(
            str(snapshot.get("run_id") or state.get("run_id") or ""),
            conversation_id=snapshot.get("conversation_id"),
            node_id=snapshot.get("node_id"),
            run_kind=snapshot.get("run_kind"),
            assistant_message_id=state.get("assistant_message_id"),
        )
        reducer.status = str(state.get("status") or "running")
        reducer.entries = deepcopy(state.get("entries") or [])
        reducer.tool_calls = deepcopy(state.get("tool_calls") or [])
        reducer._tool_call_by_id = {
            str(call.get("id") or ""): call
            for call in reducer.tool_calls
            if call.get("id")
        }
        reducer._tool_call_by_ref = {
            int(call["call_index"]): call
            for call in reducer.tool_calls
            if isinstance(call.get("call_index"), int)
        }
        reducer._active_block_type = str(snapshot.get("active_block_type") or "") or None
        reducer.answer = str(state.get("answer") or "")
        reducer.error_message = str(state.get("error_message") or "")
        reducer.usage_info = deepcopy(state.get("usage_info"))
        reducer.command_output = {
            "stdout": str((state.get("command_output") or {}).get("stdout") or ""),
            "stderr": str((state.get("command_output") or {}).get("stderr") or ""),
        }
        reducer.workflow_phases = deepcopy(state.get("workflow_phases") or [])
        reducer.workflow_logs = deepcopy(state.get("workflow_logs") or [])
        reducer.run_result = deepcopy(state.get("run_result"))
        reducer.result_overrides_by_call_id = deepcopy(
            state.get("result_overrides_by_call_id") or {}
        )
        reducer.result_call_ids_seen = {
            str(call_id) for call_id in snapshot.get("result_call_ids_seen") or []
        }
        return reducer

    def _apply_status(self, event_type: str, payload: dict[str, Any]) -> None:
        if event_type == "run_status_changed":
            self.status = str(payload["status"])
            return
        if event_type == "run_stop_requested":
            self.status = "stopping"
            return
        if event_type != "run_finished":
            return
        status = str(payload["status"])
        if status == "completed":
            self.status = "complete"
        elif status == "failed":
            self.status = "error"
        else:
            self.status = "stopped"

    def _append_text(self, block_type: str, content: str) -> None:
        if not content.strip() and self._active_block_type != block_type:
            return
        if self._active_block_type == block_type and self.entries:
            block = self.entries[-1].get("block")
            if isinstance(block, dict) and block.get("type") == block_type:
                block["content"] = str(block.get("content") or "") + content
                return
        block = {
            "type": block_type,
            "id": f"{block_type}:{self.run_id}:{len(self.entries)}",
            "content": content,
            "streaming": True,
        }
        self.entries.append({"type": "block", "block": block})
        self._active_block_type = block_type

    def _promote_answer(self, fallback: str) -> None:
        if self.entries:
            entry = self.entries[-1]
            block = entry.get("block") if isinstance(entry, dict) else None
            if isinstance(block, dict) and block.get("type") == "content":
                self.entries.pop()
                self.answer = str(block.get("content") or "").strip()
                self._active_block_type = None
                return
        if not self.answer and fallback.strip():
            self.answer = fallback.strip()

    def _declare_tool_call(self, event: dict[str, Any]) -> None:
        ref = int(event["ref"])
        provider_id = str(event["tool_call_id"])
        call_id = self._storage_call_id(provider_id)
        call = {
            "id": call_id,
            "provider_tool_call_id": provider_id,
            "conversation_id": self.conversation_id,
            "node_id": self.node_id,
            "run_id": self.run_id,
            "name": str(event["name"]),
            "args_inline": "",
            "args_preview": "",
            "call_index": ref,
            "status": "running",
            "created_at": None,
        }
        if is_housekeeping_tool(call["name"]):
            return
        self._tool_call_by_id[call_id] = call
        self._tool_call_by_ref[ref] = call
        self.tool_calls.append(call)
        self.entries.append({"type": "tool_call", "call": call})

    def _apply_tool_arguments(self, event: dict[str, Any]) -> None:
        call = self._tool_call_by_ref.get(int(event["ref"]))
        if call is None:
            return
        text = str(event["text"])
        arguments = (
            str(call.get("args_inline") or "") + text
            if event["mode"] == "append"
            else text
        )
        call["args_inline"] = arguments
        call["args_preview"] = arguments[:4096]

    def _update_tool_call(
        self,
        event: dict[str, Any],
        *,
        status: str,
        progress: dict[str, Any] | None = None,
    ) -> None:
        call = self._tool_call_by_ref.get(int(event["ref"]))
        if call is None:
            return None
        call["status"] = status
        if progress is not None:
            call["progress"] = {
                key: deepcopy(value)
                for key, value in progress.items()
                if key != "ref"
            }

    def _apply_approval(self, event: dict[str, Any]) -> None:
        call = self._tool_call_by_ref.get(int(event["ref"]))
        if call is None:
            return
        phase = str(event["phase"])
        if phase == "requested":
            call["status"] = "waiting_approval"
            call["approval"] = {
                key: deepcopy(value)
                for key, value in event.items()
                if key not in {"ref", "phase"}
            }
            return
        if phase == "reused":
            call["status"] = "approved"
            return
        decision = str(event["decision"])
        call["status"] = "approved" if decision == "approved" else "rejected"
        call_id = str(call["id"])
        if decision != "approved":
            self.result_overrides_by_call_id[call_id] = {
                "id": f"approval-result:{call_id}",
                "tool_call_id": call_id,
                "output_preview": json.dumps({"approval_status": decision}, ensure_ascii=False),
                "status": "complete",
                "metadata": {},
            }

    def _apply_tool_result(self, event: dict[str, Any]) -> None:
        call = self._tool_call_by_ref.get(int(event["ref"]))
        if call is None:
            return
        call_id = str(call["id"])
        self.result_call_ids_seen.add(call_id)
        status = str(event["status"])
        call["status"] = "complete" if status == "completed" else status
        self.result_overrides_by_call_id[call_id] = {
            "id": str(event.get("result_id") or f"result:{call_id}"),
            "tool_call_id": call_id,
            "output_preview": tool_result_preview(str(
                event.get("raw_output")
                or event.get("output")
                or event.get("error")
                or ""
            )),
            "status": (
                "complete"
                if status == "completed"
                else "error"
                if status == "failed"
                else "stopped"
            ),
            "metadata": {},
        }

    def _provider_call_id(self, value: Any) -> str:
        call_id = str(value or "")
        prefix = f"{self.run_id}:"
        if self.run_kind == "subagent" and call_id.startswith(prefix):
            return call_id[len(prefix):]
        return call_id

    def _storage_call_id(self, value: Any) -> str:
        provider_id = self._provider_call_id(value)
        return str(persistent_tool_call_id(
            provider_id,
            run_id=self.run_id,
            run_kind=self.run_kind,
        ) or "")
