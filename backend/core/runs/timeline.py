from __future__ import annotations

import json
from copy import deepcopy
from itertools import tee
from tempfile import SpooledTemporaryFile
from typing import Any, Iterable, Mapping, TextIO

from backend.core.chat.tool_result_format import tool_result_preview
from backend.core.persistence.blob_store import BlobStore
from backend.core.tool_visibility import is_housekeeping_tool
from .events import RECORD_TYPES, TRANSIENT_EVENT_TYPES, validate_record_payload, validate_transient_event
from .projector import INLINE_TEXT_LIMIT, resolve_text


TIMELINE_SNAPSHOT_VERSION = 3


def is_empty_timeline_delta(payload: dict[str, Any]) -> bool:
    return (
        str(payload.get("event_type") or "")
        in {"reasoning_delta", "process_content_delta"}
        and not str(payload.get("text") or "")
    )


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


class RunTimelineReducer:
    """V3 规范记录与纯实时事件共用的唯一运行投影器。"""

    def __init__(
        self,
        run_id: str,
        *,
        conversation_id: str | None = None,
        node_id: str | None = None,
        run_kind: str | None = None,
        assistant_message_id: str | None = None,
        blobs: BlobStore | None = None,
    ) -> None:
        self.run_id = run_id
        self.run_kind = str(run_kind or "")
        self.conversation_id = str(conversation_id or "") or None
        self.node_id = str(node_id or "") or None
        self.status = "running"
        self.assistant_message_id = assistant_message_id
        self.entries: list[dict[str, Any]] = []
        self.received_input_ids: set[str] = set()
        self._committed_entry_count = 0
        self.tool_calls: list[dict[str, Any]] = []
        self._tool_call_by_ref: dict[int, dict[str, Any]] = {}
        self._active_block_type: str | None = None
        self._text_buffer = SpooledTemporaryFile(
            max_size=INLINE_TEXT_LIMIT, mode="w+", encoding="utf-8", newline="\n",
        )
        self.answer = ""
        self.error_message = ""
        self.provider_status: dict[str, Any] | None = None
        self.usage_info: dict[str, Any] | None = None
        self.generation_rate: dict[str, float] | None = None
        self.command_output = {
            channel: SpooledTemporaryFile(
                max_size=INLINE_TEXT_LIMIT, mode="w+", encoding="utf-8", newline="\n",
            )
            for channel in ("stdout", "stderr")
        }
        self.workflow_phases: list[dict[str, Any]] = []
        self.workflow_logs: list[dict[str, Any]] = []
        self.run_result: dict[str, Any] | None = None
        self.prune_summary: dict[str, Any] | None = None
        self.result_overrides_by_call_id: dict[str, dict[str, Any]] = {}
        self.result_call_ids_seen: set[str] = set()
        self.blobs = blobs

    def __del__(self) -> None:
        for buffer in (self._text_buffer, *self.command_output.values()):
            buffer.close()

    def _current_text(self, buffer: TextIO) -> str:
        buffer.seek(0)
        content = buffer.read()
        buffer.seek(0, 2)
        return content

    def apply(self, event: dict[str, Any]) -> tuple[str, str] | None:
        payload = dict(event)
        payload.pop("stream_revision", None)
        payload.pop("record_index", None)
        event_type = payload.pop("event_type", payload.pop("record_type", None))
        if not isinstance(event_type, str) or not event_type:
            raise ValueError("timeline projector requires event_type or record_type")
        if event_type in RECORD_TYPES:
            validate_record_payload(event_type, payload)
        elif event_type in TRANSIENT_EVENT_TYPES:
            validate_transient_event(event_type, payload)
        else:
            raise ValueError(f"unsupported timeline input: {event_type!r}")

        if event_type == "run_opened":
            self.run_kind = str(payload["kind"])
            self.node_id = str(payload.get("target_node_id") or payload.get("anchor_node_id") or "") or self.node_id
        elif event_type == "run_target_bound":
            self.node_id = str(payload.get("target_node_id") or "") or None
        elif event_type == "assistant_message_bound":
            self.assistant_message_id = str(payload["assistant_message_id"])
        elif event_type == "message_committed":
            self._apply_message(payload)
            self._committed_entry_count = len(self.entries)
        elif event_type == "run_input_received":
            self.received_input_ids.add(str(payload["message_id"]))
        elif event_type == "usage_updated":
            rate = payload.pop("generation_rate", None)
            if rate is not None:
                self.generation_rate = dict(rate)
            self.usage_info = dict(payload)
        elif event_type == "reasoning_delta":
            return self._append_text("reasoning", str(payload["text"]))
        elif event_type in {"content_delta", "process_content_delta"}:
            return self._append_text("content", str(payload["text"]))
        elif event_type == "tool_execution_started":
            self._update_tool(payload, status="running")
        elif event_type == "tool_progress":
            self._update_tool(payload, status="running", progress=payload)
        elif event_type == "tool_approval":
            self._apply_approval(payload)
        elif event_type == "tool_result_committed":
            self._apply_tool_result(payload)
        elif event_type == "command_output_committed":
            channel = str(payload["channel"])
            text = self._text(payload["content"])
            self.command_output[channel].write(text)
            return self._append_text("content", text)
        elif event_type == "workflow_phase":
            self.workflow_phases.append(
                {key: deepcopy(value) for key, value in payload.items() if key in {"state", "name", "data"}}
            )
        elif event_type == "workflow_log":
            self.workflow_logs.append(
                {key: deepcopy(value) for key, value in payload.items() if key in {"message", "data"}}
            )
            return self._append_text("content", str(payload["message"]))
        elif event_type == "run_result":
            self.run_result = {
                key: deepcopy(value) for key, value in payload.items() if key in {"content", "data"}
            }
        elif event_type == "run_status_changed":
            self.status = str(payload["status"])
        elif event_type == "provider_status":
            if payload["phase"] == "retrying":
                del self.entries[self._committed_entry_count:]
                self._active_block_type = None
                self._text_buffer.seek(0)
                self._text_buffer.truncate()
            self.provider_status = payload
        elif event_type == "run_stop_requested":
            self.status = "stopping"
        elif event_type == "run_finished":
            status = str(payload["status"])
            self.status = "complete" if status == "completed" else "error" if status == "failed" else "stopped"
            self.error_message = str(payload.get("error") or "")
            if status != "failed":
                self.provider_status = None
            self._promote_answer("")

    def snapshot(self) -> dict[str, Any]:
        """生成同步展示用状态；跨事件持有的独立快照由 export 复制。"""
        calls = [dict(call) for call in self.tool_calls]
        call_by_id = {str(call.get("id") or ""): call for call in calls}
        entries: list[dict[str, Any]] = []
        for entry in self.entries:
            if entry.get("type") == "tool_call":
                call_id = str((entry.get("call") or {}).get("id") or "")
                entries.append({"type": "tool_call", "call": call_by_id[call_id]})
            elif entry.get("type") == "compact":
                if entry.get("summary_message_id"):
                    entries.append(dict(entry))
            elif entry.get("type") in {"user_message", "assistant_answer"}:
                entries.append(dict(entry))
            else:
                block = dict(entry.get("block") or {})
                if entry is self.entries[-1] and self._active_block_type is not None:
                    block["content"] = self._current_text(self._text_buffer)
                block["streaming"] = self.status == "running"
                entries.append({"type": "block", "block": block})
        return {
            "run_id": self.run_id,
            "status": self.status,
            "assistant_message_id": self.assistant_message_id,
            "entries": entries,
            "received_input_ids": sorted(self.received_input_ids),
            "tool_calls": calls,
            "result_overrides_by_call_id": self.result_overrides_by_call_id,
            "answer": self.answer,
            "error_message": self.error_message or None,
            "provider_status": self.provider_status,
            "usage_info": self.usage_info,
            "generation_rate": self.generation_rate,
            "command_output": {channel: self._current_text(buffer) for channel, buffer in self.command_output.items()},
            "workflow_phases": self.workflow_phases,
            "workflow_logs": self.workflow_logs,
            "run_result": self.run_result,
            "prune_summary": self.prune_summary,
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
            "committed_entry_count": self._committed_entry_count,
            "result_call_ids_seen": sorted(self.result_call_ids_seen),
            "state": deepcopy(self.snapshot()),
        }

    @classmethod
    def restore(cls, snapshot: dict[str, Any]) -> "RunTimelineReducer":
        if int(snapshot.get("version") or 0) != TIMELINE_SNAPSHOT_VERSION:
            raise ValueError("unsupported run timeline projection version")
        state = snapshot.get("state")
        if not isinstance(state, dict):
            raise ValueError("run timeline projection state is missing")
        reducer = cls(
            str(snapshot.get("run_id") or state.get("run_id") or ""),
            conversation_id=snapshot.get("conversation_id"),
            node_id=snapshot.get("node_id"),
            run_kind=snapshot.get("run_kind"),
            assistant_message_id=state.get("assistant_message_id"),
        )
        reducer.status = str(state.get("status") or "running")
        reducer.entries = deepcopy(state.get("entries") or [])
        reducer.received_input_ids = set(state.get("received_input_ids") or [])
        reducer._committed_entry_count = int(snapshot["committed_entry_count"])
        reducer.tool_calls = deepcopy(state.get("tool_calls") or [])
        reducer._tool_call_by_ref = {
            int(call["call_index"]): call
            for call in reducer.tool_calls
            if isinstance(call.get("call_index"), int)
        }
        reducer._active_block_type = str(snapshot.get("active_block_type") or "") or None
        if reducer._active_block_type is not None:
            block = reducer.entries[-1]["block"]
            reducer._text_buffer.write(block["content"])
            block["content"] = ""
        reducer.answer = str(state.get("answer") or "")
        reducer.error_message = str(state.get("error_message") or "")
        reducer.provider_status = deepcopy(state.get("provider_status"))
        reducer.usage_info = deepcopy(state.get("usage_info"))
        reducer.generation_rate = deepcopy(state.get("generation_rate"))
        for channel, text in (state.get("command_output") or {}).items():
            reducer.command_output[channel].write(text)
        reducer.workflow_phases = deepcopy(state.get("workflow_phases") or [])
        reducer.workflow_logs = deepcopy(state.get("workflow_logs") or [])
        reducer.run_result = deepcopy(state.get("run_result"))
        reducer.prune_summary = deepcopy(state.get("prune_summary"))
        reducer.result_overrides_by_call_id = deepcopy(state.get("result_overrides_by_call_id") or {})
        reducer.result_call_ids_seen = set(snapshot.get("result_call_ids_seen") or [])
        return reducer

    def _apply_message(self, payload: Mapping[str, Any]) -> None:
        if payload.get("usage") and payload.get("subtype") != "compact_boundary":
            self.usage_info = deepcopy(payload["usage"])
        if payload.get("subtype") == "compact_boundary":
            self._seal_text()
            self.entries.append({
                "type": "compact",
                "id": f"compact:{payload['message_id']}",
                "conversation_id": self.conversation_id,
                "node_id": self.node_id,
                "created_at": payload["created_at"],
                **{key: payload["data"][key] for key in ("trigger", "pre_tokens", "messages_to_keep")},
            })
            self._active_block_type = None
            return
        if payload.get("subtype") == "compact_summary":
            boundary_id = f"compact:{payload['data']['boundary_message_id']}"
            item = next(entry for entry in reversed(self.entries) if entry.get("id") == boundary_id)
            item.update(summary_message_id=payload["message_id"], content=self._text(payload["content"]))
            return
        if payload.get("subtype") == "prune_summary":
            self.prune_summary = {
                "id": payload["message_id"],
                "node_id": self.node_id,
                "content": self._text(payload["content"]),
                "created_at": payload["created_at"],
                "metadata": {"run_id": self.run_id, **deepcopy(payload["data"])},
            }
            return
        if payload["role"] == "user" and (self.run_kind == "subagent" or payload["message_id"] in self.received_input_ids):
            self._seal_text()
            if self.answer:
                self.entries.append({"type": "assistant_answer", "message_id": self.assistant_message_id,
                                     "content": self.answer})
                self.answer = ""
            self.entries.append({
                "type": "user_message",
                "message_id": str(payload["message_id"]),
                "content": self._text(payload["content"]),
                "created_at": payload["created_at"],
                "import_files": payload.get("import_files", []), "image_refs": payload.get("image_refs", []),
            })
            return
        if payload["role"] != "assistant" or self.prune_summary is not None:
            return
        has_streamed_text = self._active_block_type is not None
        self._seal_text()
        self.assistant_message_id = str(payload["message_id"])
        reasoning = payload.get("reasoning")
        if isinstance(reasoning, Mapping) and not has_streamed_text:
            self._append_text("reasoning", self._text(reasoning))
        content = self._text(payload["content"])
        tool_calls = list(payload.get("tool_calls") or [])
        if content and not has_streamed_text:
            self._append_text("content", content)
        self._seal_text()
        for item in tool_calls:
            ref = int(item["ref"])
            provider_id = str(item["tool_call_id"])
            call_id = str(
                persistent_tool_call_id(
                    provider_id, run_id=self.run_id, run_kind=self.run_kind
                )
                or ""
            )
            call = {
                "id": call_id,
                "provider_tool_call_id": provider_id,
                "conversation_id": self.conversation_id,
                "node_id": self.node_id,
                "run_id": self.run_id,
                "name": str(item["name"]),
                "args_inline": self._text(item["arguments"]),
                "args_preview": self._text(item["arguments"])[:4096],
                "call_index": ref,
                "status": "running",
                "created_at": float(payload["created_at"]),
            }
            self._tool_call_by_ref[ref] = call
            if not is_housekeeping_tool(call["name"]):
                self.tool_calls.append(call)
                self.entries.append({"type": "tool_call", "call": call})
        if not tool_calls and not payload.get("interrupted"):
            self._promote_answer(content)
        self._active_block_type = None

    def _append_text(self, block_type: str, content: str) -> tuple[str, str] | None:
        if not content:
            return
        if self._active_block_type == block_type:
            self._text_buffer.write(content)
            return str(self.entries[-1]["block"]["id"]), content
        self._seal_text()
        block = {
            "type": block_type,
            "id": f"{block_type}:{self.run_id}:{len(self.entries)}",
            "content": "",
            "streaming": True,
        }
        self.entries.append({"type": "block", "block": block})
        self._active_block_type = block_type
        self._text_buffer.write(content)
        return str(block["id"]), content

    def _seal_text(self) -> None:
        if self._active_block_type is not None:
            self.entries[-1]["block"]["content"] = self._current_text(self._text_buffer)
            self._text_buffer.seek(0)
            self._text_buffer.truncate()
            self._active_block_type = None

    def _promote_answer(self, fallback: str) -> None:
        self._seal_text()
        if self.entries:
            block = self.entries[-1].get("block")
            if isinstance(block, dict) and block.get("type") == "content":
                self.entries.pop()
                self.answer = str(block.get("content") or "").strip()
                self._active_block_type = None
                return
        if not self.answer and fallback.strip():
            self.answer = fallback.strip()

    def _update_tool(
        self,
        payload: Mapping[str, Any],
        *,
        status: str,
        progress: Mapping[str, Any] | None = None,
    ) -> None:
        call = self._tool_call_by_ref.get(int(payload["ref"]))
        if call is None:
            return
        call["status"] = status
        if progress is not None:
            call["progress"] = {
                key: deepcopy(value) for key, value in progress.items() if key != "ref"
            }

    def _apply_approval(self, payload: Mapping[str, Any]) -> None:
        call = self._tool_call_by_ref.get(int(payload["ref"]))
        if call is None:
            return
        phase = str(payload["phase"])
        if phase == "requested":
            call["status"] = "waiting_approval"
            call["approval"] = {
                key: deepcopy(value) for key, value in payload.items() if key not in {"ref", "phase"}
            }
        elif phase == "reused" or payload.get("decision") == "approved":
            call["status"] = "approved"
        else:
            call["status"] = "rejected"

    def _apply_tool_result(self, payload: Mapping[str, Any]) -> None:
        call = self._tool_call_by_ref.get(int(payload["ref"]))
        if call is None:
            return
        call_id = str(call["id"])
        status = str(payload["status"])
        call["status"] = "complete" if status == "completed" else "error" if status == "failed" else "stopped"
        self.result_call_ids_seen.add(call_id)
        self.result_overrides_by_call_id[call_id] = {
            "id": str(payload["result_id"]),
            "tool_call_id": call_id,
            "output_preview": tool_result_preview(str(payload.get("output") or payload.get("error") or "")),
            "image_refs": payload.get("image_refs") or [],
            "status": call["status"],
            "metadata": {},
        }

    def _text(self, value: Mapping[str, Any]) -> str:
        if "inline" in value:
            return str(value["inline"])
        if self.blobs is not None:
            return resolve_text(value, self.blobs)
        return str(value.get("preview") or "")


def project_timeline(
    run: dict[str, Any],
    records: list[dict[str, Any]],
    *,
    transient_events: Iterable[dict[str, Any]] | None = None,
    blobs: BlobStore | None = None,
) -> dict[str, Any]:
    run_id = str(run.get("run_id") or run.get("id") or "")
    reducer = RunTimelineReducer(
        run_id,
        conversation_id=str(run.get("conversation_id") or ""),
        node_id=str(run.get("target_node_id") or run.get("anchor_node_id") or "") or None,
        run_kind=str(run.get("kind") or ""),
        assistant_message_id=f"run-answer:{run_id}",
        blobs=blobs,
    )
    source: Iterable[dict[str, Any]] = records
    if transient_events is not None:
        source, probe = tee(transient_events)
        first_record = next((item["record_index"] for item in probe if "record_index" in item), len(records))
        del probe
        # 创建或重试时已有的规范记录不在实时流中；只补齐这段前缀，避免重复回放。
        for item in records[:first_record]:
            reducer.apply(item)
    revision = 0
    for item in source:
        reducer.apply(item)
        revision += 1
    return reducer.export(revision)


__all__ = [
    "RunTimelineReducer",
    "TIMELINE_SNAPSHOT_VERSION",
    "is_empty_timeline_delta",
    "persistent_tool_call_id",
    "project_timeline",
]
