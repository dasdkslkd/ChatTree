from __future__ import annotations

import json
import time
from collections import defaultdict
from typing import Any

from .perf import get_profiler
from .persistence.blob_store import BlobStore
from .persistence.database import SQLitePersistence
from .chat.tool_result_format import tool_result_preview
from .runs.timeline import RunTimelineReducer, validate_terminal_timeline_snapshot
from .tool_visibility import is_housekeeping_tool


PLAN_QUESTION_TOOLS = {"ask_user_question"}
PLAN_APPROVAL_TOOLS = {"exit_plan_mode"}
PROCESS_MESSAGE_BLOCKS = {
    "assistant_process_reasoning": "reasoning",
    "assistant_round": "content",
}


class TranscriptAssembler:
    def __init__(self, persistence: SQLitePersistence) -> None:
        self.persistence = persistence
        self.blobs = BlobStore(persistence)
        self._revision_by_node: dict[tuple[str, str], int] = {}
        # 每个节点"已推送给前端"的项基线（id -> 序列化值）。按节点共享，
        # 使同一节点的跨 run 会话（如失败 run 的续写子 run）能以它为基础做差量
        # 校正，从而 diff 掉陈旧项（例如失败 run 残留的 run_status 错误项）。
        self._emitted_by_node: dict[tuple[str, str], dict[str, str]] = {}

    def next_revision(self, conversation_id: str, node_id: str | None, floor: int = 0) -> int:
        key = (conversation_id, str(node_id or ""))
        current = max(self._revision_by_node.get(key, 0), int(floor or 0))
        current += 1
        self._revision_by_node[key] = current
        return current

    def snapshot(
        self,
        conversation_id: str,
        node_id: str | None = None,
        active_streams: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        with self.persistence.connect() as conn:
            conversation = conn.execute(
                """
                SELECT id, current_node_id, root_node_id
                FROM conversations
                WHERE id = ?
                """,
                (conversation_id,),
            ).fetchone()
            if conversation is None:
                raise KeyError(conversation_id)
            tip_node_id = node_id or conversation["current_node_id"] or conversation["root_node_id"]
            if not tip_node_id:
                return {
                    "conversation_id": conversation_id,
                    "node_id": None,
                    "revision": self._revision_by_node.get((conversation_id, ""), 0),
                    "items": [],
                }
            branch = self._load_branch(conn, conversation_id, str(tip_node_id))
            if not branch:
                raise KeyError(str(tip_node_id))
            node_ids = [str(row["id"]) for row in branch]
            messages = self._load_messages(conn, conversation_id, node_ids)
            tool_calls = self._load_tool_calls(conn, conversation_id, node_ids)
            tool_results = self._load_tool_results(conn, conversation_id, node_ids)
            plans = self._load_plans(conn, conversation_id)
            runs = self._load_runs(conn, conversation_id, node_ids)
            task_notifications = self._load_task_notifications(conn, conversation_id, node_ids)

        items: list[dict[str, Any]] = []
        result_by_call_id = {
            str(result.get("tool_call_id") or ""): result
            for result in tool_results
            if result.get("tool_call_id")
        }
        plan_by_question = {
            str(plan.get("question_tool_call_id")): plan
            for plan in plans
            if plan.get("question_tool_call_id")
        }
        plan_by_exit = {
            str(plan.get("exit_tool_call_id")): plan
            for plan in plans
            if plan.get("exit_tool_call_id")
        }
        runs_by_node = defaultdict(list)
        for run in runs:
            target = run.get("target_node_id") or run.get("anchor_node_id")
            if target:
                runs_by_node[str(target)].append(run)
        notifications_by_node = defaultdict(list)
        for notification in task_notifications:
            target = notification.get("delivery_node_id") or notification.get("anchor_node_id") or notification.get("target_node_id")
            if target:
                notifications_by_node[str(target)].append(notification)

        active_stream_by_node = {
            str(stream.get("target_node_id") or stream.get("node_id") or ""): stream
            for stream in active_streams or []
            if stream.get("target_node_id") or stream.get("node_id")
        }
        for node in branch:
            node_id_value = str(node["id"])
            node_runs = runs_by_node.get(node_id_value, [])
            items.extend(self._node_items(
                conversation_id=conversation_id,
                node=node,
                messages=messages.get(node_id_value, []),
                tool_calls=tool_calls.get(node_id_value, []),
                result_by_call_id=result_by_call_id,
                plans_by_question=plan_by_question,
                plans_by_exit=plan_by_exit,
                runs=node_runs,
                task_notifications=notifications_by_node.get(node_id_value, []),
                stream=active_stream_by_node.get(node_id_value),
            ))

        return {
            "conversation_id": conversation_id,
            "node_id": str(tip_node_id),
            # 返回当前 patch revision 前沿：快照重载后前端仍能接续 SSE patch 链，
            # 否则 revision 归零会让流式期间的所有 patch 被拒并陷入无限校准
            "revision": self._revision_by_node.get((conversation_id, str(tip_node_id)), 0),
            "items": items,
        }

    def run_snapshot(
        self,
        run: dict[str, Any],
        events: list[dict[str, Any]],
    ) -> dict[str, Any]:
        run_id = str(run.get("run_id") or run.get("id") or "")
        reducer = RunTimelineReducer(
            run_id,
            conversation_id=str(run.get("conversation_id") or ""),
            node_id=str(run.get("anchor_node_id") or "") or None,
            run_kind=str(run.get("kind") or ""),
            assistant_message_id=f"run-answer:{run_id}",
        )
        for event in events:
            reducer.apply(event)
        return self._run_snapshot_from_reducer(run, reducer)

    def restored_run_snapshot(
        self,
        run: dict[str, Any],
        timeline_snapshot: dict[str, Any],
    ) -> dict[str, Any]:
        run_id = str(run.get("run_id") or run.get("id") or "")
        revision = validate_terminal_timeline_snapshot(run, timeline_snapshot)
        reducer = RunTimelineReducer.restore(timeline_snapshot)
        return self._run_snapshot_from_reducer(
            run,
            reducer,
            revision=revision,
        )

    def _run_snapshot_from_reducer(
        self,
        run: dict[str, Any],
        reducer: RunTimelineReducer,
        *,
        revision: int | None = None,
    ) -> dict[str, Any]:
        run_id = str(run.get("run_id") or run.get("id") or "")
        calls, results = self._load_run_tool_data(run)
        return {
            "scope": "run",
            "run_id": run_id,
            "conversation_id": str(run.get("conversation_id") or ""),
            "node_id": None,
            "revision": int(run.get("event_count") if revision is None else revision),
            "status": str(run.get("status") or "running"),
            "items": self._run_items(run, reducer, calls, results, complete=True),
        }

    def run_patch_session(
        self,
        run: dict[str, Any],
        revision_floor: int = 0,
    ) -> "RunTranscriptPatchSession":
        return RunTranscriptPatchSession(self, run, revision_floor)

    def _run_items(
        self,
        run: dict[str, Any],
        reducer: "RunTimelineReducer",
        stored_calls: list[dict[str, Any]],
        stored_results: dict[str, dict[str, Any]],
        *,
        complete: bool,
    ) -> list[dict[str, Any]]:
        run_id = str(run.get("run_id") or run.get("id") or "")
        conversation_id = str(run.get("conversation_id") or "")
        state = reducer.snapshot()
        stored_by_id = {
            str(call.get("id") or ""): call
            for call in stored_calls
            if call.get("id")
        }
        calls: list[dict[str, Any]] = []
        for live_call in state["tool_calls"]:
            call_id = str(live_call.get("id") or "")
            merged = {**live_call, **stored_by_id.get(call_id, {})}
            if live_call.get("provider_tool_call_id"):
                merged["provider_tool_call_id"] = live_call["provider_tool_call_id"]
            calls.append(merged)
        if complete:
            seen_call_ids = {str(call.get("id") or "") for call in calls}
            calls.extend(
                call for call in stored_calls
                if str(call.get("id") or "") not in seen_call_ids
            )
        call_by_id = {str(call.get("id") or ""): call for call in calls}
        state["tool_calls"] = calls
        state["entries"] = [
            {
                **entry,
                "call": call_by_id.get(str((entry.get("call") or {}).get("id") or ""), entry.get("call")),
            }
            if entry.get("type") == "tool_call" and isinstance(entry.get("call"), dict)
            else entry
            for entry in state["entries"]
        ]
        visible_result_ids = set(stored_results) if complete else reducer.result_call_ids_seen
        result_by_call_id = {
            call_id: result
            for call_id, result in stored_results.items()
            if call_id in visible_result_ids
        }
        result_by_call_id.update(state["result_overrides_by_call_id"])
        node_id = str(run.get("anchor_node_id") or run.get("target_node_id") or f"run:{run_id}")
        run_view = {**run, "target_node_id": node_id}
        return self._node_items(
            conversation_id=conversation_id,
            node={
                "id": node_id,
                "parent_id": None,
                "depth": 0,
                "child_order": 0,
                "tool_permission_mode": None,
                "task_context_mode": "detached",
                "created_at": run.get("created_at"),
                "updated_at": run.get("finished_at"),
            },
            messages=[],
            tool_calls=calls,
            result_by_call_id=result_by_call_id,
            plans_by_question={},
            plans_by_exit={},
            runs=[run_view],
            task_notifications=[],
            stream=state,
            include_terminal_stream=True,
        )

    def _load_run_tool_data(
        self,
        run: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        conversation_id = str(run.get("conversation_id") or "")
        run_id = str(run.get("run_id") or run.get("id") or "")
        with self.persistence.connect() as conn:
            call_rows = conn.execute(
                """
                SELECT * FROM tool_calls
                WHERE conversation_id = ? AND run_id = ?
                ORDER BY call_index, created_at, id
                """,
                (conversation_id, run_id),
            ).fetchall()
            result_rows = conn.execute(
                """
                SELECT * FROM tool_results
                WHERE conversation_id = ? AND run_id = ?
                ORDER BY created_at, id
                """,
                (conversation_id, run_id),
            ).fetchall()
        calls = [dict(row) for row in call_rows]
        for call in calls:
            if not call.get("args_preview") and call.get("args_inline"):
                call["args_preview"] = str(call["args_inline"])[:4096]
        results: dict[str, dict[str, Any]] = {}
        for row in result_rows:
            result = self._prepare_tool_result(row)
            call_id = str(result.get("tool_call_id") or "")
            if call_id:
                results[call_id] = result
        return calls, results

    def stream_from_run_events(
        self,
        run: dict[str, Any],
        events: list[dict[str, Any]],
    ) -> dict[str, Any]:
        session = TranscriptPatchSession(self, run)
        for event in events:
            session.feed(event, emit=False)
        return session._stream_state()

    def patch_session(
        self,
        run: dict[str, Any] | str,
        revision_floor: int | None = None,
    ) -> "TranscriptPatchSession":
        run_record = self._run_record(run) if isinstance(run, str) else run
        return TranscriptPatchSession(self, run_record, revision_floor)

    def _run_record(self, run_id: str) -> dict[str, Any]:
        with self.persistence.connect() as conn:
            row = conn.execute(
                """
                SELECT id AS run_id,
                       conversation_id,
                       kind,
                       status,
                       anchor_node_id,
                       target_node_id,
                       event_count
                FROM runs
                WHERE id = ?
                """,
                (run_id,),
            ).fetchone()
        if row is None:
            raise KeyError(run_id)
        return dict(row)

    def live_node_items(
        self,
        conversation_id: str,
        node_id: str,
        stream: dict[str, Any],
        *,
        include_terminal_stream: bool = False,
    ) -> list[dict[str, Any]]:
        with self.persistence.connect() as conn:
            node = conn.execute(
                """
                SELECT id, parent_id, depth, child_order, tool_permission_mode, task_context_mode, created_at, updated_at
                FROM nodes
                WHERE conversation_id = ? AND id = ?
                """,
                (conversation_id, node_id),
            ).fetchone()
            if node is None:
                node = {
                    "id": node_id,
                    "parent_id": None,
                    "depth": 0,
                    "child_order": 0,
                    "tool_permission_mode": None,
                    "task_context_mode": "attached",
                    "created_at": None,
                    "updated_at": None,
                }
            messages = self._load_messages(conn, conversation_id, [node_id]).get(node_id, [])
            tool_calls = self._load_tool_calls(conn, conversation_id, [node_id]).get(node_id, [])
            tool_results = self._load_tool_results(conn, conversation_id, [node_id])
            plans = self._load_plans(conn, conversation_id)
            runs = self._load_runs(conn, conversation_id, [node_id])
            task_notifications = self._load_task_notifications(conn, conversation_id, [node_id])

        result_by_call_id = {
            str(result.get("tool_call_id") or ""): result
            for result in tool_results
            if result.get("tool_call_id")
        }
        stream_status = str(stream.get("status") or "running")
        stream_run_id = str(stream.get("run_id") or "")
        has_canonical_process = any(
            message.get("role") == "assistant"
            and str(message.get("subtype") or "") in PROCESS_MESSAGE_BLOCKS
            and str((message.get("metadata") or {}).get("run_id") or "")
            == stream_run_id
            for message in messages
        )
        use_live_stream = (
            stream_status in {"running", "stopping", "finalizing", "stopped", "error"}
            or (
                include_terminal_stream
                and stream_status == "complete"
                and not has_canonical_process
            )
        )
        if use_live_stream:
            for call_id, result in stream.get("result_overrides_by_call_id", {}).items():
                result_by_call_id[str(call_id)] = result
        calls = (
            self._merge_live_tool_calls(tool_calls, stream.get("tool_calls", []))
            if use_live_stream
            else tool_calls
        )
        return self._node_items(
            conversation_id=conversation_id,
            node=node,
            messages=messages,
            tool_calls=calls,
            result_by_call_id=result_by_call_id,
            plans_by_question={
                str(plan.get("question_tool_call_id")): plan
                for plan in plans
                if plan.get("question_tool_call_id")
            },
            plans_by_exit={
                str(plan.get("exit_tool_call_id")): plan
                for plan in plans
                if plan.get("exit_tool_call_id")
            },
            runs=runs,
            task_notifications=task_notifications,
            stream=stream,
            include_terminal_stream=(
                include_terminal_stream and not has_canonical_process
            ),
        )

    def _node_items(
        self,
        *,
        conversation_id: str,
        node: Any,
        messages: list[dict[str, Any]],
        tool_calls: list[dict[str, Any]],
        result_by_call_id: dict[str, dict[str, Any]],
        plans_by_question: dict[str, dict[str, Any]],
        plans_by_exit: dict[str, dict[str, Any]],
        runs: list[dict[str, Any]],
        task_notifications: list[dict[str, Any]],
        stream: dict[str, Any] | None = None,
        include_terminal_stream: bool = False,
    ) -> list[dict[str, Any]]:
        node_id = str(node["id"] if isinstance(node, dict) else node["id"])
        tool_calls = [call for call in tool_calls if not is_housekeeping_tool(str(call.get("name") or ""))]
        compact = self._compact_item(conversation_id, node, messages)
        if compact:
            return [compact]
        items: list[dict[str, Any]] = [
            self._user_item(conversation_id, node, message)
            for message in messages
            if message.get("role") == "user" and not message.get("hidden")
        ]
        run_by_id = {
            str(run.get("id") or run.get("run_id") or ""): run
            for run in runs
            if run.get("id") or run.get("run_id")
        }
        run_time_by_id = {
            str(run.get("id") or run.get("run_id") or ""): self._order_number(run.get("created_at"), 0.0)
            for run in runs
            if run.get("id") or run.get("run_id")
        }
        process_blocks: list[dict[str, Any]] = []
        process_sequence = 0
        node_own_runs = [run for run in runs if str(run.get("target_node_id") or "") == node_id]
        raw_status = str((stream or {}).get("status") or self._run_status(node_own_runs or runs))
        use_live_stream = stream is not None and (
            raw_status in {"running", "stopping", "finalizing", "stopped", "error"}
            or (include_terminal_stream and raw_status == "complete")
        )
        stream_run_id = str((stream or {}).get("run_id") or "") or None
        latest_run = (node_own_runs or runs)[-1] if runs else {}
        latest_run_metadata = latest_run.get("metadata") if isinstance(latest_run.get("metadata"), dict) else {}
        error_message = str(
            (stream or {}).get("error_message")
            or latest_run_metadata.get("error")
            or ""
        ).strip() or None
        process_run_id: str | None = None

        def append_process_item() -> None:
            nonlocal process_blocks, process_sequence, process_run_id
            if not process_blocks:
                return
            status = self._process_status_for(process_run_id, run_by_id, raw_status, stream_run_id)
            items.append({
                "type": "assistant_process",
                "id": f"process:{node_id}:{process_sequence}",
                "conversation_id": conversation_id,
                "node_id": node_id,
                "run_id": process_run_id,
                "status": status,
                "duration_ms": self._run_duration_ms(
                    [run_by_id[process_run_id]] if process_run_id in run_by_id else runs
                ),
                "blocks": process_blocks,
            })
            process_blocks = []
            process_sequence += 1
            process_run_id = None

        def append_process_block(block: dict[str, Any], run_id: str | None) -> None:
            nonlocal process_run_id
            if run_id and process_run_id and process_run_id != run_id and process_blocks:
                append_process_item()
            if run_id and process_run_id is None:
                process_run_id = run_id
            process_blocks.append({
                key: value
                for key, value in block.items()
                if not key.startswith("_")
            })

        def append_tool_call(call: dict[str, Any]) -> None:
            result = result_by_call_id.get(str(call.get("id") or ""))
            kind = self._participation_kind(call, result)
            if kind == "plan_question":
                append_process_item()
                items.append(self._plan_question_item(
                    conversation_id,
                    call,
                    result,
                    plans_by_question.get(str(call.get("id") or "")),
                ))
            elif kind == "plan_approval":
                append_process_item()
                items.append(self._plan_approval_item(
                    conversation_id,
                    call,
                    result,
                    plans_by_exit.get(str(call.get("id") or "")),
                ))
            elif kind == "tool_approval":
                append_process_item()
                items.append(self._tool_approval_item(conversation_id, call, result))
            else:
                append_process_block(self._tool_block(call, result), str(call.get("run_id") or "") or None)

        timeline: list[tuple[tuple[float, float, float, int], str, dict[str, Any]]] = []
        ordered_process_run_ids = {
            str((message.get("metadata") or {}).get("run_id") or "")
            for message in messages
            if isinstance(message.get("metadata"), dict)
            and (message.get("metadata") or {}).get("order") is not None
        }
        for message in messages:
            if (
                message.get("role") == "assistant"
                and str(message.get("subtype") or "") in PROCESS_MESSAGE_BLOCKS
                and str(message.get("content") or "").strip()
            ):
                metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
                if use_live_stream and str(metadata.get("run_id") or "") == stream_run_id:
                    continue
                timeline.append((self._message_sort_key(message, run_time_by_id), "process_message", message))
        live_entry_tool_call_ids = {
            str(entry.get("call", {}).get("id") or "")
            for entry in (stream or {}).get("entries", [])
            if use_live_stream
            and isinstance(entry, dict)
            and entry.get("type") == "tool_call"
            and isinstance(entry.get("call"), dict)
        }
        for call in tool_calls:
            if str(call.get("id") or "") in live_entry_tool_call_ids:
                continue
            timeline.append((
                self._tool_call_sort_key(call, run_time_by_id, ordered_process_run_ids),
                "tool_call",
                call,
            ))
        if use_live_stream and stream and isinstance(stream.get("entries"), list):
            for index, entry in enumerate(stream["entries"]):
                if not isinstance(entry, dict):
                    continue
                if entry.get("type") == "block" and isinstance(entry.get("block"), dict):
                    timeline.append(((float("inf"), float(index), 0.0, 0), "stream_block", dict(entry["block"])))
                elif entry.get("type") == "tool_call" and isinstance(entry.get("call"), dict):
                    timeline.append(((float("inf"), float(index), 1.0, 0), "tool_call", dict(entry["call"])))
        timeline.sort(key=lambda entry: entry[0])
        for _, kind, payload in timeline:
            if kind == "process_message":
                block_type = PROCESS_MESSAGE_BLOCKS[str(payload.get("subtype") or "")]
                metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
                append_process_block({
                    "type": block_type,
                    "id": f"{block_type}:{payload['id']}",
                    "content": payload.get("content") or "",
                    "streaming": False,
                }, str(metadata.get("run_id") or "") or None)
            elif kind == "stream_block":
                append_process_block(payload, stream_run_id)
            else:
                call = payload
                append_tool_call(call)
        append_process_item()
        stream_usage = (stream or {}).get("usage_info")
        if (
            stream and raw_status in {"stopping", "stopped", "error"}
        ) or (
            raw_status == "error" and error_message
        ) or (
            stream and stream_usage and raw_status == "running"
        ):
            items.append(self._run_status_item(
                conversation_id,
                node_id,
                stream_run_id or self._latest_run_id(node_own_runs or runs),
                raw_status,
                error_message,
                stream_usage,
            ))
        for notification in task_notifications:
            items.append(self._task_notification_item(conversation_id, notification))
        live_assistant_message_id = str((stream or {}).get("assistant_message_id") or "")
        has_canonical_answer = any(
            self._is_visible_assistant_answer(message)
            and (
                not live_assistant_message_id
                or str(message.get("id") or "") == live_assistant_message_id
            )
            for message in messages
        )
        if (
            stream
            and raw_status in {"running", "finalizing", "complete", "stopped", "error"}
            and live_assistant_message_id
            and str(stream.get("answer") or "").strip()
            and not has_canonical_answer
        ):
            items.append({
                "type": "assistant_answer",
                "id": f"message:{live_assistant_message_id}",
                "conversation_id": conversation_id,
                "node_id": node_id,
                "message_id": live_assistant_message_id,
                "content": stream.get("answer") or "",
                "status": self._assistant_answer_status(raw_status),
                "created_at": None,
            })
        visible_answers = [
            message
            for message in messages
            if self._is_visible_assistant_answer(message)
        ]
        continued_content = "".join(
            str(message.get("content") or "")
            for message in messages
            if message.get("role") == "assistant"
            and message.get("subtype") == "assistant_continuation"
        )
        for message in visible_answers:
            item = self._assistant_answer_item(conversation_id, message, run_by_id)
            if message is visible_answers[-1] and continued_content:
                item["content"] = continued_content + str(item.get("content") or "")
            items.append(item)
        return items

    def _merge_live_tool_calls(
        self,
        stored_calls: list[dict[str, Any]],
        live_calls: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        by_id = {str(call.get("id") or ""): call for call in stored_calls if call.get("id")}
        merged = list(stored_calls)
        for call in live_calls:
            call_id = str(call.get("id") or "")
            if not call_id:
                continue
            if call_id in by_id:
                index = next((idx for idx, item in enumerate(merged) if str(item.get("id") or "") == call_id), -1)
                if index >= 0:
                    merged[index] = {**call, **merged[index]}
                continue
            merged.append(call)
        return merged

    def _participation_kind(self, call: dict[str, Any], result: dict[str, Any] | None) -> str:
        name = str(call.get("name") or "")
        if name in PLAN_QUESTION_TOOLS:
            result_payload = self._tool_result_payload(result)
            if not result_payload or result_payload.get("error"):
                return "process_tool"
            return "plan_question"
        if name in PLAN_APPROVAL_TOOLS:
            result_payload = self._tool_result_payload(result)
            if not result_payload or result_payload.get("error"):
                return "process_tool"
            return "plan_approval"
        if self._is_tool_approval_call(call, result):
            return "tool_approval"
        return "process_tool"

    def _load_branch(self, conn: Any, conversation_id: str, tip_node_id: str) -> list[Any]:
        return conn.execute(
            """
            WITH RECURSIVE branch(id, parent_id, depth, child_order, tool_permission_mode, task_context_mode, created_at, updated_at) AS (
              SELECT id, parent_id, depth, child_order, tool_permission_mode, task_context_mode, created_at, updated_at
              FROM nodes
              WHERE conversation_id = ? AND id = ?

              UNION ALL

              SELECT parent.id, parent.parent_id, parent.depth, parent.child_order, parent.tool_permission_mode, parent.task_context_mode, parent.created_at, parent.updated_at
              FROM nodes AS parent
              JOIN branch ON branch.parent_id = parent.id
              WHERE parent.conversation_id = ?
            )
            SELECT *
            FROM branch
            ORDER BY depth, child_order, created_at, id
            """,
            (conversation_id, tip_node_id, conversation_id),
        ).fetchall()

    def _load_messages(self, conn: Any, conversation_id: str, node_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        if not node_ids:
            return {}
        rows = conn.execute(
            f"""
            SELECT *, rowid AS _rowid
            FROM messages
            WHERE conversation_id = ?
              AND node_id IN ({self._placeholders(node_ids)})
            ORDER BY created_at, rowid
            """,
            (conversation_id, *node_ids),
        ).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            message = dict(row)
            message["content"] = self._message_content(message)
            message["metadata"] = self._load_json(message.get("metadata_json")) or {}
            grouped[str(message.get("node_id"))].append(message)
        return grouped

    def _load_tool_calls(self, conn: Any, conversation_id: str, node_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        if not node_ids:
            return {}
        rows = conn.execute(
            f"""
            SELECT *, rowid AS _rowid
            FROM tool_calls
            WHERE conversation_id = ?
              AND node_id IN ({self._placeholders(node_ids)})
            ORDER BY node_id, call_index, created_at, id
            """,
            (conversation_id, *node_ids),
        ).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            call = dict(row)
            if not call.get("args_preview") and call.get("args_inline"):
                call["args_preview"] = str(call["args_inline"])[:4096]
            grouped[str(call.get("node_id"))].append(call)
        return grouped

    def _load_tool_results(self, conn: Any, conversation_id: str, node_ids: list[str]) -> list[dict[str, Any]]:
        if not node_ids:
            return []
        rows = conn.execute(
            f"""
            SELECT *
            FROM tool_results
            WHERE conversation_id = ?
              AND node_id IN ({self._placeholders(node_ids)})
            ORDER BY created_at, id
            """,
            (conversation_id, *node_ids),
        ).fetchall()
        return [self._prepare_tool_result(row) for row in rows]

    def _prepare_tool_result(self, row: Any) -> dict[str, Any]:
        item = dict(row)
        preview = str(item.get("output_preview") or "")
        if (
            item.get("output_blob_id")
            and preview.lstrip().startswith(("{", "["))
            and self._load_json(preview) is None
        ):
            try:
                output = self.blobs.get_text(str(item["output_blob_id"]))
            except KeyError:
                pass
            else:
                item["output_preview"] = tool_result_preview(output)
        item["metadata"] = self._load_json(item.get("metadata_json")) or {}
        return item

    def _load_plans(self, conn: Any, conversation_id: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT *
            FROM plans
            WHERE conversation_id = ?
            ORDER BY updated_at, id
            """,
            (conversation_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def _load_runs(self, conn: Any, conversation_id: str, node_ids: list[str]) -> list[dict[str, Any]]:
        if not node_ids:
            return []
        rows = conn.execute(
            f"""
            SELECT *
            FROM runs
            WHERE conversation_id = ?
              AND (
                    target_node_id IN ({self._placeholders(node_ids)})
                 OR anchor_node_id IN ({self._placeholders(node_ids)})
              )
            ORDER BY created_at, id
            """,
            (conversation_id, *node_ids, *node_ids),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["metadata"] = self._load_json(item.get("metadata_json")) or {}
            result.append(item)
        return result

    def _load_task_notifications(self, conn: Any, conversation_id: str, node_ids: list[str]) -> list[dict[str, Any]]:
        if not node_ids:
            return []
        rows = conn.execute(
            f"""
            SELECT
              task_notifications.*,
              runs.anchor_node_id,
              runs.target_node_id,
              COALESCE(NULLIF(task_notifications.source_run_kind, ''), runs.kind, '') AS resolved_source_run_kind
            FROM task_notifications
            LEFT JOIN runs
              ON runs.conversation_id = task_notifications.conversation_id
             AND runs.id = task_notifications.source_run_id
            WHERE task_notifications.conversation_id = ?
              AND task_notifications.delivery_node_id IN ({self._placeholders(node_ids)})
            ORDER BY task_notifications.created_at, task_notifications.id
            """,
            (conversation_id, *node_ids),
        ).fetchall()
        return [dict(row) for row in rows]

    def _message_content(self, message: dict[str, Any]) -> str:
        if message.get("content_inline") is not None:
            return str(message.get("content_inline") or "")
        blob_id = message.get("content_blob_id")
        return self.blobs.get_text(str(blob_id)) if blob_id else ""

    def _user_item(self, conversation_id: str, node: Any, message: dict[str, Any]) -> dict[str, Any]:
        metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
        parent_node_id = node["parent_id"]
        if parent_node_id == "None":
            parent_node_id = None
        return {
            "type": "user_message",
            "id": f"message:{message['id']}",
            "conversation_id": conversation_id,
            "node_id": message.get("node_id"),
            "parent_node_id": parent_node_id,
            "message_id": message.get("id"),
            "content": message.get("content") or "",
            "import_files": metadata.get("import_files") or [],
            "image_refs": metadata.get("image_refs") or [],
            "tool_permission_mode": node["tool_permission_mode"],
            "task_context_mode": node["task_context_mode"] or "attached",
            "created_at": message.get("created_at"),
        }

    def _assistant_answer_item(
        self,
        conversation_id: str,
        message: dict[str, Any],
        run_by_id: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
        generation = metadata.get("generation_info") if isinstance(metadata.get("generation_info"), dict) else {}
        return {
            "type": "assistant_answer",
            "id": f"message:{message['id']}",
            "conversation_id": conversation_id,
            "node_id": message.get("node_id"),
            "message_id": message.get("id"),
            "content": message.get("content") or "",
            "status": self._message_answer_status(message, run_by_id),
            "finish_reason": generation.get("finish_reason"),
            "created_at": message.get("created_at"),
        }

    def _tool_block(self, call: dict[str, Any], result: dict[str, Any] | None) -> dict[str, Any]:
        status = "running"
        if result is not None:
            payload = self._load_json(result.get("output_preview") or "")
            status = (
                "error"
                if result.get("status") == "error" or (isinstance(payload, dict) and payload.get("error"))
                else "complete"
            )
        elif call.get("status") in {"complete", "done"}:
            status = "complete"
        block: dict[str, Any] = {
            "type": "tool_call",
            "id": f"tool-call:{call['id']}",
            "tool_call_id": call.get("provider_tool_call_id") or call.get("id"),
            "tool_name": call.get("name") or "",
            "args_preview": call.get("args_preview") or "",
            "result_preview": result.get("output_preview") if result else None,
            "status": status,
        }
        if result and (result.get("metadata") or {}).get("diff_before"):
            block["tool_result_id"] = result["id"]
        return block

    def _is_tool_approval_call(self, call: dict[str, Any], result: dict[str, Any] | None) -> bool:
        if str(call.get("status") or "") in {"waiting_approval", "approved", "rejected"}:
            return True
        output = result.get("output_preview") if result else None
        payload = self._load_json(output)
        if not isinstance(payload, dict):
            return False
        return str(payload.get("approval_status") or "") in {"awaiting_approval", "approved", "rejected"}

    def _tool_approval_item(
        self,
        conversation_id: str,
        call: dict[str, Any],
        result: dict[str, Any] | None,
    ) -> dict[str, Any]:
        result_payload = self._tool_result_payload(result)
        status = str(result_payload.get("approval_status") or call.get("status") or result_payload.get("status") or "")
        if status == "waiting_approval":
            status = "awaiting_approval"
        if status in {"approve", "approved"}:
            status = "approved"
        elif status in {"reject", "rejected", "denied"}:
            status = "rejected"
        if status not in {"awaiting_approval", "approved", "rejected"}:
            status = "rejected" if result is not None else "awaiting_approval"
        return {
            "type": "tool_approval",
            "id": f"tool-approval:{call['id']}",
            "conversation_id": conversation_id,
            "node_id": call.get("node_id"),
            "run_id": call.get("run_id"),
            "tool_call_id": call.get("provider_tool_call_id") or call.get("id"),
            "tool_name": call.get("name") or "",
            "args_preview": call.get("args_preview") or "",
            "result_preview": result.get("output_preview") if result else None,
            "status": status,
            "created_at": call.get("created_at"),
        }

    def _run_status_item(
        self,
        conversation_id: str,
        node_id: str,
        run_id: str | None,
        status: str,
        message: str | None,
        usage: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        item = {
            "type": "run_status",
            "id": f"run-status:{run_id or node_id}",
            "conversation_id": conversation_id,
            "node_id": node_id,
            "run_id": run_id,
            "status": status,
        }
        if message:
            item["message"] = message
        if usage:
            item["usage"] = usage
        return item

    def _plan_question_item(
        self,
        conversation_id: str,
        call: dict[str, Any],
        result: dict[str, Any] | None,
        plan: dict[str, Any] | None,
    ) -> dict[str, Any]:
        args = self._tool_args(call)
        result_payload = self._tool_result_payload(result)
        answers = result_payload.get("answers") if isinstance(result_payload, dict) else None
        if not isinstance(answers, list):
            answers = None
        questions = args.get("questions")
        if not isinstance(questions, list):
            single = args.get("question")
            questions = (
                [{"question": single.get("question") if isinstance(single, dict) else single,
                  "options": single.get("options") if isinstance(single, dict) else args.get("options")}]
                if single
                else []
            )
        entries = []
        for raw in questions:
            if not isinstance(raw, dict):
                raw = {"question": raw}
            options = raw.get("options")
            entries.append({
                "question": str(raw.get("question") or ""),
                "options": options if isinstance(options, list) else [],
            })
        return {
            "type": "plan_question",
            "id": f"plan-question:{call['id']}",
            "conversation_id": conversation_id,
            "node_id": call.get("node_id"),
            "run_id": call.get("run_id"),
            "plan_id": (plan or {}).get("id") or args.get("plan_id") or result_payload.get("plan_id") or "",
            "tool_call_id": call.get("id"),
            "status": "answered" if answers is not None else "awaiting_answer",
            "questions": entries,
            "answers": [str(a) for a in answers] if answers is not None else None,
            "created_at": call.get("created_at"),
        }

    def _plan_approval_item(
        self,
        conversation_id: str,
        call: dict[str, Any],
        result: dict[str, Any] | None,
        plan: dict[str, Any] | None,
    ) -> dict[str, Any]:
        args = self._tool_args(call)
        result_payload = self._tool_result_payload(result)
        status = str(result_payload.get("status") or "")
        if status in {"approve", "approved"}:
            status = "approved"
        elif status in {"reject", "rejected", "denied"}:
            status = "rejected"
        elif status != "awaiting_approval":
            status = "awaiting_approval" if result is None else "approved"
        return {
            "type": "plan_approval",
            "id": f"plan-approval:{call['id']}",
            "conversation_id": conversation_id,
            "node_id": call.get("node_id"),
            "run_id": call.get("run_id"),
            "plan_id": (plan or {}).get("id") or args.get("plan_id") or result_payload.get("plan_id") or "",
            "tool_call_id": call.get("id"),
            "status": status,
            "plan": str(args.get("plan") or ""),
            "feedback": (
                str(result_payload.get("feedback"))
                if result_payload.get("feedback") is not None
                else None
            ),
            "created_at": call.get("created_at"),
        }

    def _task_notification_item(
        self,
        conversation_id: str,
        notification: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "type": "task_notification",
            "id": f"task-notification:{notification['id']}",
            "conversation_id": conversation_id,
            "node_id": notification.get("delivery_node_id") or notification.get("anchor_node_id") or notification.get("target_node_id"),
            "notification_id": notification.get("id"),
            "source_run_id": notification.get("source_run_id"),
            "source_run_kind": notification.get("resolved_source_run_kind") or notification.get("source_run_kind") or "",
            "status": notification.get("status") or "unbound",
            "summary": notification.get("summary") or "",
            "content": notification.get("content") or "",
            "delivery_run_id": notification.get("delivery_run_id"),
            "created_at": notification.get("created_at"),
        }

    def _compact_item(self, conversation_id: str, node: Any, messages: list[dict[str, Any]]) -> dict[str, Any] | None:
        boundary = next(
            (message for message in messages if message.get("role") == "system" and message.get("subtype") == "compact_boundary"),
            None,
        )
        if boundary is None:
            return None
        summary = next(
            (message for message in messages if message.get("role") == "assistant" and message.get("subtype") == "compact_summary"),
            None,
        )
        metadata = boundary.get("metadata") if isinstance(boundary.get("metadata"), dict) else {}
        return {
            "type": "compact",
            "id": f"compact:{node['id']}",
            "conversation_id": conversation_id,
            "node_id": node["id"],
            "summary_message_id": summary.get("id") if summary else None,
            "content": (summary or boundary).get("content") or "",
            "trigger": metadata.get("trigger") or "manual",
            "pre_tokens": metadata.get("pre_tokens"),
            "messages_to_keep": metadata.get("messages_to_keep"),
            "created_at": node["created_at"],
        }

    def _is_visible_assistant_answer(self, message: dict[str, Any]) -> bool:
        if message.get("role") != "assistant" or message.get("hidden"):
            return False
        if not str(message.get("content") or "").strip():
            return False
        subtype = message.get("subtype")
        return subtype in {None, "", "assistant_answer"}

    def _tool_args(self, call: dict[str, Any]) -> dict[str, Any]:
        raw = call.get("args_inline")
        if raw is None and call.get("args_blob_id"):
            raw = self.blobs.get_text(str(call["args_blob_id"]))
        payload = self._load_json(raw)
        return payload if isinstance(payload, dict) else {}

    def _tool_result_payload(self, result: dict[str, Any] | None) -> dict[str, Any]:
        if not result:
            return {}
        output = result.get("output_preview")
        if result.get("output_blob_id"):
            output = self.blobs.get_text(str(result["output_blob_id"]))
        payload = self._load_json(output)
        return payload if isinstance(payload, dict) else {"content": output or ""}

    def _latest_run_id(self, runs: list[dict[str, Any]]) -> str | None:
        if not runs:
            return None
        return str(runs[-1].get("id") or runs[-1].get("run_id") or "") or None

    def _run_status(self, runs: list[dict[str, Any]]) -> str:
        if not runs:
            return "complete"
        status = str(runs[-1].get("status") or "complete")
        if status == "failed":
            return "error"
        if status in {"completed", "complete"}:
            return "complete"
        if status in {"cancelled", "interrupted"}:
            return "stopped"
        return status

    def _process_status_for(
        self,
        run_id: str | None,
        run_by_id: dict[str, dict[str, Any]],
        stream_status: str,
        stream_run_id: str | None,
    ) -> str:
        if run_id and run_id == stream_run_id:
            return self._assistant_process_status(stream_status)
        if run_id and run_id in run_by_id:
            return self._assistant_process_status(self._run_status([run_by_id[run_id]]))
        return "complete"

    def _assistant_process_status(self, status: str) -> str:
        if status in {"running", "complete", "stopped", "error"}:
            return status
        if status in {"completed"}:
            return "complete"
        if status in {"failed"}:
            return "error"
        if status in {'stopping', "cancelled", "interrupted"}:
            return "stopped"
        return "complete"

    def _assistant_answer_status(self, status: str) -> str:
        status = self._assistant_process_status(status)
        return status if status in {"complete", "stopped", "error"} else "complete"

    def _message_answer_status(
        self,
        message: dict[str, Any],
        run_by_id: dict[str, dict[str, Any]],
    ) -> str:
        metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
        run_id = str(metadata.get("run_id") or "") or None
        if run_id and run_id in run_by_id:
            return self._assistant_answer_status(self._run_status([run_by_id[run_id]]))
        generation = metadata.get("generation_info") if isinstance(metadata.get("generation_info"), dict) else {}
        return self._assistant_answer_status(str(generation.get("status") or "complete"))

    def _run_duration_ms(self, runs: list[dict[str, Any]]) -> int | None:
        if not runs:
            return None
        run = runs[-1]
        start = run.get("created_at")
        end = run.get("finished_at")
        if isinstance(start, (int, float)):
            end_ms = end if isinstance(end, (int, float)) else time.time()
            return max(0, int((end_ms - start) * 1000))
        return None

    def _message_sort_key(self, message: dict[str, Any], run_time_by_id: dict[str, float]) -> tuple[float, float, float, int]:
        metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
        run_id = str(metadata.get("run_id") or "")
        if metadata.get("order") is not None:
            return (
                run_time_by_id.get(run_id, 0.0) if run_id else 0.0,
                self._order_number(metadata.get("order"), 0.0),
                0.0,
                int(self._order_number(message.get("_rowid"), 0.0)),
            )
        return (
            self._order_number(message.get("created_at"), 0.0),
            run_time_by_id.get(run_id, 1_000_000.0),
            0.0,
            int(self._order_number(message.get("_rowid"), 0.0)),
        )

    def _tool_call_sort_key(
        self,
        call: dict[str, Any],
        run_time_by_id: dict[str, float],
        ordered_process_run_ids: set[str],
    ) -> tuple[float, float, float, int]:
        run_id = str(call.get("run_id") or "")
        if run_id in ordered_process_run_ids:
            return (
                run_time_by_id.get(run_id, 0.0) if run_id else 0.0,
                self._order_number(call.get("call_index"), 0.0),
                1.0,
                0,
            )
        return (
            self._order_number(call.get("created_at"), 0.0),
            run_time_by_id.get(run_id, 1_000_000.0),
            1.0,
            int(self._order_number(call.get("call_index"), 0.0)),
        )

    @staticmethod
    def _placeholders(values: list[str]) -> str:
        return ", ".join("?" for _ in values)

    @staticmethod
    def _load_json(value: Any) -> Any:
        if value is None or value == "":
            return None
        if isinstance(value, (dict, list)):
            return value
        try:
            return json.loads(str(value))
        except (TypeError, json.JSONDecodeError):
            return None

    @staticmethod
    def _order_number(value: Any, default: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default


class TranscriptPatchSession:
    def __init__(
        self,
        assembler: TranscriptAssembler,
        run: dict[str, Any],
        revision_floor: int | None = None,
    ) -> None:
        self.assembler = assembler
        self.run_id = str(run.get("run_id") or run.get("id") or "")
        if not self.run_id:
            raise ValueError("transcript patch session requires run_id")
        self.revision_floor = int(revision_floor or 0)
        self.conversation_id = str(run.get("conversation_id") or "") or None
        self.node_id = str(
            run.get("target_node_id") or run.get("anchor_node_id") or ""
        ) or None
        self.reducer = RunTimelineReducer(
            self.run_id,
            conversation_id=self.conversation_id,
            node_id=self.node_id,
            run_kind=str(run.get("kind") or ""),
            assistant_message_id=f"run-answer:{self.run_id}",
        )

    def feed(self, event: dict[str, Any], *, emit: bool = True) -> dict[str, Any] | None:
        self.reducer.apply(event)
        self.conversation_id = self.reducer.conversation_id
        self.node_id = self.reducer.node_id
        return self._build_patch(
            emit=emit,
            force=event.get("event_type") == "run_finished",
        )

    def restore(self, snapshot: dict[str, Any]) -> None:
        self.reducer = RunTimelineReducer.restore(snapshot)
        self.conversation_id = self.reducer.conversation_id
        self.node_id = self.reducer.node_id

    def restored_patch(self) -> dict[str, Any] | None:
        return self._build_patch(emit=True, force=True)

    def _build_patch(
        self,
        *,
        emit: bool,
        force: bool,
    ) -> dict[str, Any] | None:
        if not emit or not self.conversation_id or not self.node_id:
            return None
        profiler = get_profiler()
        with profiler.span(
            "transcript.patch.feed",
            run_id=self.run_id,
            conversation_id=self.conversation_id,
            node_id=self.node_id,
        ):
            with profiler.span("transcript.patch.state"):
                stream = self._stream_state()
            stream["node_id"] = self.node_id
            stream["target_node_id"] = self.node_id
            with profiler.span("transcript.patch.live_items"):
                items = self.assembler.live_node_items(
                    self.conversation_id,
                    self.node_id,
                    stream,
                    include_terminal_stream=self.reducer.status == "complete",
                )
            with profiler.span("transcript.patch.snapshot"):
                snapshot_items = self.assembler.snapshot(
                    self.conversation_id,
                    self.node_id,
                    active_streams=[stream],
                )["items"]
            index_by_id = {
                str(item.get("id") or ""): index
                for index, item in enumerate(snapshot_items)
                if item.get("id")
            }
            # snapshot 中缺失项的插入位置：放在同节点已知项之前，避免用户消息追加到流式内容末尾
            fallback_index = next(
                (
                    index
                    for index, candidate in enumerate(snapshot_items)
                    if str(candidate.get("node_id") or "") == str(self.node_id)
                ),
                len(snapshot_items),
            )
            current_ids = {str(item.get("id") or "") for item in items if item.get("id")}
            emitted = self.assembler._emitted_by_node.setdefault((self.conversation_id, self.node_id), {})
            remove_ids = set(emitted) - current_ids
            operations = [{"op": "remove", "id": item_id} for item_id in sorted(remove_ids)]
            fallback_offset = 0
            for item in items:
                item_id = str(item.get("id") or "")
                if not item_id:
                    continue
                serialized = json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                if emitted.get(item_id) != serialized:
                    index = index_by_id.get(item_id)
                    if index is None:
                        index = fallback_index + fallback_offset
                        fallback_offset += 1
                    operations.append({
                        "op": "upsert",
                        "item": item,
                        "index": index,
                    })
            emitted.clear()
            emitted.update({
                str(item.get("id") or ""): json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                for item in items
                if item.get("id")
            })
            if not operations and not force:
                return None
            with profiler.span("transcript.patch.revision"):
                revision = self.assembler.next_revision(
                    self.conversation_id,
                    self.node_id,
                    self.revision_floor,
                )
            return {
                "type": "transcript_patch",
                "conversation_id": self.conversation_id,
                "node_id": self.node_id,
                "revision": revision,
                "operations": operations,
            }

    def _stream_state(self) -> dict[str, Any]:
        return self.reducer.snapshot()


class RunTranscriptPatchSession:
    """Incremental run projection whose revision is the applied journal event count."""

    def __init__(
        self,
        assembler: TranscriptAssembler,
        run: dict[str, Any],
        revision_floor: int = 0,
    ) -> None:
        self.assembler = assembler
        self.run = dict(run)
        self.revision = max(0, int(revision_floor or 0))
        run_id = str(run.get("run_id") or run.get("id") or "")
        self.reducer = RunTimelineReducer(
            run_id,
            conversation_id=str(run.get("conversation_id") or ""),
            node_id=str(run.get("anchor_node_id") or "") or None,
            run_kind=str(run.get("kind") or ""),
            assistant_message_id=f"run-answer:{run_id}",
        )
        self.stored_calls, self.stored_results = assembler._load_run_tool_data(run)
        self.items: list[dict[str, Any]] = []

    def prime(self, events: list[dict[str, Any]]) -> None:
        for event in events:
            self.reducer.apply(event)
        self.items = self._items()

    def feed(
        self,
        event: dict[str, Any],
        *,
        run: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if run is not None:
            self.run = dict(run)
        event_index = event.get("event_index")
        if not isinstance(event_index, int):
            raise ValueError("run transcript event requires event_index")
        if event_index != self.revision:
            raise ValueError(
                f"run transcript event gap: expected {self.revision}, got {event_index}"
            )
        self.revision = event_index + 1
        self.reducer.apply(event)
        event_type = str(event.get("event_type") or "")
        if event_type in {
            "tool_call_declared",
            "tool_call_arguments",
            "tool_calls_committed",
            "tool_execution_started",
            "tool_progress",
            "tool_result",
            "tool_approval",
        }:
            self.stored_calls, self.stored_results = self.assembler._load_run_tool_data(self.run)
        next_items = self._items()
        previous_by_id = {
            str(item.get("id") or ""): item
            for item in self.items
            if item.get("id")
        }
        next_ids = {str(item.get("id") or "") for item in next_items if item.get("id")}
        operations: list[dict[str, Any]] = [
            {"op": "remove", "id": item_id}
            for item_id in previous_by_id
            if item_id not in next_ids
        ]
        for index, item in enumerate(next_items):
            item_id = str(item.get("id") or "")
            if not item_id:
                continue
            previous = previous_by_id.get(item_id)
            if previous != item:
                operations.append({"op": "upsert", "item": item, "index": index})
        self.items = next_items
        run_id = str(self.run.get("run_id") or self.run.get("id") or "")
        return {
            "type": "transcript_patch",
            "scope": "run",
            "run_id": run_id,
            "conversation_id": str(self.run.get("conversation_id") or ""),
            "node_id": None,
            "revision": self.revision,
            "status": str(self.run.get("status") or "running"),
            "operations": operations,
        }

    def _items(self) -> list[dict[str, Any]]:
        complete = (
            self.reducer.status in {"complete", "error", "stopped"}
            and self.revision >= int(self.run.get("event_count") or 0)
        )
        return self.assembler._run_items(
            self.run,
            self.reducer,
            self.stored_calls,
            self.stored_results,
            complete=complete,
        )
