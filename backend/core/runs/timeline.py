from __future__ import annotations

import json
from copy import deepcopy
from typing import Any, Iterable

from backend.core.tool_visibility import is_housekeeping_tool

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

TERMINAL_RESULT_EVENT_TYPES = {
    "command": {"command_exited", "command_stopped", "command_error"},
    "subagent": {"subagent_result", "subagent_error"},
    "workflow_step": {"subagent_result", "subagent_error"},
    "workflow": {"workflow_result", "workflow_error", "workflow_cancelled"},
}


def is_empty_timeline_delta(payload: dict[str, Any]) -> bool:
    event_type = str(payload.get("event_type") or payload.get("type") or "")
    status = str(payload.get("status") or "")
    if event_type not in {
        "",
        "reasoning",
        "reasoning_delta",
        "process_content",
        "content_delta",
        "text",
    }:
        return False
    if event_type in {"reasoning", "reasoning_delta"} or status == "reasoning":
        return not str(
            payload.get("reasoning")
            or payload.get("content")
            or payload.get("text")
            or ""
        )
    if event_type in {"process_content", "content_delta", "text"} or status == "content":
        return not str(payload.get("content") or payload.get("text") or "")
    return False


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
        if terminal_event.get("type") != "run_finished":
            raise ValueError("terminal event must be run_finished")
        if str(terminal_event.get("run_id") or "") != run_id:
            raise ValueError("terminal event belongs to another run")
        if int(terminal_event.get("event_index", -1)) != revision - 1:
            raise ValueError("terminal event must end the timeline snapshot")
        event_status = TERMINAL_SEMANTIC_STATUSES.get(
            str(terminal_event.get("status") or "")
        )
        if event_status != run_status:
            raise ValueError("terminal event status mismatch")
    return revision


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


def select_terminal_result(
    run_kind: str,
    events: Iterable[dict[str, Any]],
) -> dict[str, Any] | None:
    accepted = TERMINAL_RESULT_EVENT_TYPES.get(str(run_kind), set())
    selected: dict[str, Any] | None = None
    for event in events:
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else event
        event_type = str(payload.get("event_type") or payload.get("type") or "")
        if event_type in accepted:
            selected = deepcopy(payload)
    return selected


def build_terminal_snapshot(
    run: dict[str, Any],
    events: Iterable[dict[str, Any]],
    status: str,
    error: str | None = None,
    *,
    terminal_result: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Materialize the semantic timeline and its real terminal fact."""
    revision = int(run.get("event_count") or 0) + 1
    terminal_event: dict[str, Any] = {
        "type": "run_finished",
        "run_id": str(run.get("run_id") or run.get("id") or ""),
        "conversation_id": run.get("conversation_id"),
        "kind": run.get("kind"),
        "target_node_id": run.get("target_node_id"),
        "status": str(status),
        "error": error,
        "event_index": revision - 1,
    }
    if terminal_result:
        terminal_event["terminal_result"] = deepcopy(terminal_result)
    reducer = RunTimelineReducer(
        terminal_event["run_id"],
        conversation_id=run.get("conversation_id"),
        node_id=run.get("target_node_id"),
        run_kind=run.get("kind"),
        assistant_message_id=f"run-answer:{terminal_event['run_id']}",
    )
    for event in events:
        reducer.apply(event)
    reducer.apply(terminal_event)
    reducer.finish(str(status), error)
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
        self._active_block_type: str | None = None
        self.answer = ""
        self.error_message = ""
        self.usage_info: dict[str, Any] | None = None
        self.result_overrides_by_call_id: dict[str, dict[str, Any]] = {}
        self.result_call_ids_seen: set[str] = set()

    def apply(self, event: dict[str, Any]) -> None:
        payload = dict(event.get("payload") if isinstance(event.get("payload"), dict) else event)
        self.conversation_id = str(payload.get("conversation_id") or self.conversation_id or "") or None
        self.node_id = str(payload.get("target_node_id") or payload.get("node_id") or self.node_id or "") or None
        if payload.get("assistant_message_id"):
            self.assistant_message_id = str(payload["assistant_message_id"])
        if isinstance(payload.get("usage_info"), dict):
            self.usage_info = dict(payload["usage_info"])
        if payload.get("error"):
            self.error_message = str(payload["error"])

        event_type = str(payload.get("event_type") or payload.get("type") or "")
        self._apply_status(str(payload.get("status") or ""), event_type)

        if event_type == "subagent_result":
            self._promote_answer(str(payload.get("content") or ""))
        elif event_type not in {"run_complete", "run_finished", "tool_result"}:
            reasoning = payload.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                self._append_text("reasoning", reasoning)
            content = payload.get("content")
            if event_type == "reasoning" and isinstance(content, str) and content:
                self._append_text("reasoning", content)
            elif isinstance(content, str) and content and event_type != "process_content":
                self._append_text("content", content)
            elif event_type == "process_content" and isinstance(content, str) and content:
                self._append_text("content", content)

        if event_type in {"tool_calls_committed", "tool_call_start", "tool_call"}:
            self._active_block_type = None
            for index, call in enumerate(self._event_tool_calls(payload)):
                self._upsert_tool_call(call, index)

        if event_type in {"tool_approval_request", "tool_approval_result"}:
            self._active_block_type = None
            self._apply_approval(payload, event_type)

        if event_type == "tool_result":
            call = payload.get("tool_call") if isinstance(payload.get("tool_call"), dict) else {}
            call_id = self._storage_call_id(call.get("tool_call_id") or call.get("id"))
            if call_id:
                self.result_call_ids_seen.add(call_id)

        if event_type == "tool_call_error":
            result = self._event_tool_error(payload)
            if result:
                self.result_call_ids_seen.add(str(result["tool_call_id"]))
                self.result_overrides_by_call_id[str(result["tool_call_id"])] = result

        if self.status in {"stopping", "finalizing", "complete", "error", "stopped"}:
            self._promote_answer("")

    def finish(self, status: str, error: str | None = None) -> None:
        if status in {"complete", "completed"}:
            self.status = "complete"
        elif status in {"error", "failed"}:
            self.status = "error"
        elif status in {"stopped", "cancelled", "interrupted"}:
            self.status = "stopped"
        if error:
            self.error_message = error
        if self.status in {"complete", "error", "stopped"}:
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
        reducer._active_block_type = str(snapshot.get("active_block_type") or "") or None
        reducer.answer = str(state.get("answer") or "")
        reducer.error_message = str(state.get("error_message") or "")
        reducer.usage_info = deepcopy(state.get("usage_info"))
        reducer.result_overrides_by_call_id = deepcopy(
            state.get("result_overrides_by_call_id") or {}
        )
        reducer.result_call_ids_seen = {
            str(call_id) for call_id in snapshot.get("result_call_ids_seen") or []
        }
        return reducer

    def _apply_status(self, status: str, event_type: str) -> None:
        if event_type == "run_finished" and status in {"complete", "completed"}:
            self.status = "complete"
        elif status in {"complete", "completed"}:
            self.status = "finalizing"
        elif status in {"error", "failed"}:
            self.status = "error"
        elif status in {"stopped", "cancelled", "interrupted"}:
            self.status = "stopped"
        elif status == "stopping":
            self.status = "stopping"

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

    def _upsert_tool_call(self, raw_call: dict[str, Any], index: int) -> None:
        function = raw_call.get("function") if isinstance(raw_call.get("function"), dict) else {}
        provider_id = self._provider_call_id(raw_call.get("id") or raw_call.get("tool_call_id"))
        call_id = self._storage_call_id(provider_id)
        if not call_id:
            return
        call = {
            "id": call_id,
            "provider_tool_call_id": provider_id,
            "conversation_id": self.conversation_id,
            "node_id": self.node_id,
            "run_id": self.run_id,
            "name": str(raw_call.get("name") or function.get("name") or ""),
            "args_inline": function.get("arguments") or raw_call.get("arguments") or "",
            "args_preview": str(function.get("arguments") or raw_call.get("arguments") or "")[:4096],
            "call_index": raw_call.get("call_index") if raw_call.get("call_index") is not None else index,
            "status": str(raw_call.get("status") or "running"),
            "created_at": raw_call.get("created_at"),
        }
        if is_housekeeping_tool(call["name"]):
            return
        existing = self._tool_call_by_id.get(call_id)
        if existing is not None:
            existing.update({key: value for key, value in call.items() if value not in (None, "")})
            return
        self._tool_call_by_id[call_id] = call
        self.tool_calls.append(call)
        self.entries.append({"type": "tool_call", "call": call})

    def _apply_approval(self, event: dict[str, Any], event_type: str) -> None:
        approval = event.get("approval") if isinstance(event.get("approval"), dict) else {}
        provider_id = self._provider_call_id(approval.get("tool_call_id"))
        call_id = self._storage_call_id(provider_id)
        if not call_id:
            return
        approval_status = str(approval.get("status") or "")
        call_status = "waiting_approval"
        if event_type == "tool_approval_result":
            call_status = "approved" if approval_status == "approved" else "rejected"
            self.result_call_ids_seen.add(call_id)
            self.result_overrides_by_call_id[call_id] = {
                "id": f"approval-result:{call_id}",
                "tool_call_id": call_id,
                "output_preview": json.dumps({"approval_status": call_status}, ensure_ascii=False),
                "status": "complete",
                "metadata": {},
            }
        self._upsert_tool_call({
            "id": provider_id,
            "name": str(approval.get("tool_name") or ""),
            "arguments": str(approval.get("arguments_preview") or ""),
            "status": call_status,
            "created_at": approval.get("created_at"),
        }, len(self.tool_calls))

    @staticmethod
    def _event_tool_calls(event: dict[str, Any]) -> list[dict[str, Any]]:
        raw_calls = event.get("tool_calls")
        if isinstance(raw_calls, list):
            return [call for call in raw_calls if isinstance(call, dict)]
        raw_call = event.get("tool_call")
        return [raw_call] if isinstance(raw_call, dict) else []

    def _event_tool_error(self, event: dict[str, Any]) -> dict[str, Any] | None:
        call = event.get("tool_call")
        if not isinstance(call, dict):
            return None
        call_id = self._storage_call_id(call.get("tool_call_id") or call.get("id"))
        if not call_id:
            return None
        return {
            "id": f"error:{call_id}",
            "tool_call_id": call_id,
            "output_preview": str(call.get("error") or event.get("error") or "")[:4096],
            "status": "error",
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
