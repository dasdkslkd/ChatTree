from __future__ import annotations

import json
import time
from collections import defaultdict
from typing import Any

from .perf import get_profiler
from .persistence.blob_store import BlobStore
from .persistence.database import SQLitePersistence
from .persistence.repository import ChatRepository
from .persistence.run_repository import SQLiteRunRepository
from .chat.canonical_reader import messages_by_node, tool_history_by_node
from .runs.journal import RunJournal
from .runs.projector import project_run, resolve_text
from .runs.timeline import RunTimelineReducer, persistent_tool_call_id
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

    def snapshot(
        self,
        conversation_id: str,
        node_id: str | None = None,
        active_streams: list[dict[str, Any]] | None = None,
        *,
        before: str | None = None,
        budget_bytes: int | None = None,
    ) -> dict[str, Any]:
        with self.persistence.connect() as conn:
            conversation = conn.execute(
                "SELECT id, current_node_id, root_node_id FROM conversations WHERE id = ? AND deleted_at IS NULL",
                (conversation_id,),
            ).fetchone()
            if conversation is None:
                raise KeyError(conversation_id)
            tip_node_id = node_id or conversation["current_node_id"] or conversation["root_node_id"]
            branch = self._load_branch(conn, conversation_id, str(tip_node_id)) if tip_node_id else []
        if tip_node_id and not branch:
            raise KeyError(str(tip_node_id))
        if budget_bytes is None:
            return self._snapshot_nodes(conversation_id, tip_node_id, branch, active_streams)

        branch_ids = [str(node["id"]) for node in branch]
        if before is not None and before not in branch_ids:
            raise ValueError("历史游标不属于当前分支")
        end = branch_ids.index(before) if before is not None else len(branch)
        items: list[dict[str, Any]] = []
        run_revisions: dict[str, int | None] = {}
        loaded_ids: list[str] = []
        used = 0
        # 完整节点是取数单位。只投影候选节点，首个非空节点允许独占超预算的一页。
        for node in reversed(branch[:end]):
            snapshot = self._snapshot_nodes(conversation_id, tip_node_id, [node], active_streams)
            node_items = snapshot["items"]
            size = len(json.dumps(node_items, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            if items and used + size > budget_bytes:
                break
            items = node_items + items
            loaded_ids.insert(0, str(node["id"]))
            run_revisions.update(snapshot["run_revisions"])
            used += size
            if items and used >= budget_bytes:
                break
        return {
            "conversation_id": conversation_id,
            "node_id": tip_node_id,
            "revision": 0,
            "run_revisions": run_revisions,
            "items": items,
            "node_ids": loaded_ids,
            "branch_node_ids": branch_ids,
            "next_cursor": loaded_ids[0] if loaded_ids and branch_ids.index(loaded_ids[0]) > 0 else None,
        }

    def read_turns(
        self, conversation_id: str, node_id: str,
        active_streams: list[dict[str, Any]], *, cursor: str | None = None, limit: int = 1,
    ) -> dict[str, Any]:
        """按完整轮次读取，消息事实与界面共用同一个投影。"""
        with self.persistence.connect() as conn:
            branch = [dict(row) for row in conn.execute(
                """
                WITH RECURSIVE branch AS (
                    SELECT * FROM nodes WHERE conversation_id = ? AND id = ?
                    UNION ALL
                    SELECT n.* FROM nodes AS n JOIN branch AS b ON n.id = b.parent_id
                    WHERE n.conversation_id = ?
                )
                SELECT * FROM branch ORDER BY depth
                """, (conversation_id, node_id, conversation_id),
            ).fetchall()]
        branch_ids = [str(node["id"]) for node in branch]
        if cursor is not None and cursor not in branch_ids:
            raise ValueError("历史游标不属于当前分支")
        end = branch_ids.index(cursor) if cursor is not None else len(branch)
        turns = []
        next_cursor = None
        for index in range(end - 1, -1, -1):
            node = branch[index]
            with self.persistence.connect() as conn:
                node_runs = self._load_runs(conn, conversation_id, [str(node["id"])])
            latest = node_runs[-1] if node_runs else {}
            metadata = latest.get("metadata") or {}
            node["tool_permission_mode"] = metadata.get("permission_mode")
            node["task_context_mode"] = metadata.get("task_context_mode")
            page = self._snapshot_nodes(conversation_id, node_id, [node], active_streams, runs=node_runs)
            if not page["items"]:
                continue
            status = str(latest.get("status") or "completed")
            turns.append({
                "id": str(node["id"]),
                "status": "inProgress" if status in {"queued", "running", "waiting_approval", "stopping"} else status,
                "error": (latest.get("metadata") or {}).get("error"),
                "startedAt": latest.get("created_at", node["created_at"]),
                "completedAt": latest.get("finished_at"),
                "items": page["items"],
            })
            if len(turns) == limit:
                next_cursor = str(node["id"]) if index > 1 else None
                break
        return {"data": turns, "next_cursor": next_cursor, "branch_node_ids": branch_ids}

    def _snapshot_nodes(
        self,
        conversation_id: str,
        tip_node_id: str | None,
        branch: list[Any],
        active_streams: list[dict[str, Any]] | None,
        *,
        runs: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        node_ids = [str(row["id"]) for row in branch]
        with self.persistence.connect() as conn:
            messages = self._load_messages(conn, conversation_id, node_ids)
            tool_calls, tool_results = self._load_tool_data(conversation_id, node_ids)
            plans = self._load_plans(conn, conversation_id)
            if runs is None:
                runs = self._load_runs(conn, conversation_id, node_ids)
            task_notifications = self._load_task_notifications(conn, conversation_id, node_ids)

        items: list[dict[str, Any]] = []
        result_by_call_id = {
            str(result.get("tool_call_id") or ""): result
            for result in tool_results
            if result.get("tool_call_id")
        }
        plans_by_id = {str(plan["id"]): plan for plan in plans}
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
                plans_by_id=plans_by_id,
                runs=node_runs,
                task_notifications=notifications_by_node.get(node_id_value, []),
                stream=active_stream_by_node.get(node_id_value),
            ))

        return {
            "conversation_id": conversation_id,
            "node_id": tip_node_id,
            "revision": 0,
            "run_revisions": {
                **{str(run.get("run_id") or run.get("id")): None for run in runs
                   if run.get("committed_at") is not None},
                **{
                str(stream["run_id"]): int(stream["revision"])
                for stream in active_streams or []
                if str(stream.get("node_id") or stream.get("target_node_id")) in node_ids
                },
            },
            "items": items,
        }

    def run_snapshot(
        self,
        run: dict[str, Any],
        events: list[dict[str, Any]],
        *,
        initial_records: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        run_id = str(run.get("run_id") or run.get("id") or "")
        reducer = RunTimelineReducer(
            run_id,
            conversation_id=str(run.get("conversation_id") or ""),
            node_id=str(run.get("anchor_node_id") or "") or None,
            run_kind=str(run.get("kind") or ""),
            assistant_message_id=f"run-answer:{run_id}",
            blobs=self.blobs,
        )
        for record in initial_records or []:
            reducer.apply(record)
        for event in events:
            reducer.apply(event)
        return self._run_snapshot_from_reducer(run, reducer, revision=len(events))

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
            "revision": int(
                revision if revision is not None else run.get("stream_revision") or 0
            ),
            "run_revisions": {run_id: int(
                revision if revision is not None else run.get("stream_revision") or 0
            )},
            "status": str(run.get("status") or "running"),
            "items": self._run_items(run, reducer, calls, results, complete=True),
        }

    def run_patch_session(
        self,
        run: dict[str, Any],
        revision_floor: int = 0,
        *,
        initial_records: list[dict[str, Any]] | None = None,
    ) -> "RunTranscriptPatchSession":
        return RunTranscriptPatchSession(self, run, revision_floor, initial_records=initial_records)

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
        # 运行级摘要也参与消息排序，正文仍由流状态中的压缩条目渲染。
        messages = [
            {
                "id": entry["summary_message_id"] if entry["type"] == "compact" else entry["message_id"],
                "role": "user",
                "node_id": node_id,
                "content": entry["content"],
                "created_at": entry["created_at"],
                "metadata": {"run_id": run_id},
                **({"subtype": "compact_summary"} if entry["type"] == "compact" else {}),
            }
            for entry in state["entries"]
            if entry.get("type") in {"user_message", "compact"}
        ]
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
            messages=messages,
            tool_calls=calls,
            result_by_call_id=result_by_call_id,
            plans_by_id={},
            runs=[run_view],
            task_notifications=[],
            stream=state,
            include_terminal_stream=True,
        )

    def _load_run_tool_data(
        self,
        run: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        run_id = str(run.get("run_id") or run.get("id") or "")
        if not run_id or run.get("committed_at") is None:
            return [], {}
        records = SQLiteRunRepository(self.persistence).read_records(run_id)
        return self._tool_projection_from_records(
            run_id,
            str(run.get("target_node_id") or run.get("anchor_node_id") or ""),
            records,
        )

    def _tool_projection_from_records(
        self,
        run_id: str,
        node_id: str,
        records: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        calls: list[dict[str, Any]] = []
        call_by_ref: dict[int, dict[str, Any]] = {}
        approval_status: dict[int, str] = {}
        results: dict[str, dict[str, Any]] = {}
        run_kind = ""
        for record in records:
            record_type = str(record.get("record_type") or "")
            if record_type == "run_opened":
                run_kind = str(record["kind"])
            elif record_type == "message_committed":
                for call in record.get("tool_calls") or []:
                    arguments = resolve_text(call["arguments"], self.blobs)
                    provider_tool_call_id = str(call["tool_call_id"])
                    item = {
                        "id": persistent_tool_call_id(
                            provider_tool_call_id,
                            run_id=run_id,
                            run_kind=run_kind,
                        ),
                        "provider_tool_call_id": provider_tool_call_id,
                        "assistant_message_id": str(record["message_id"]),
                        "node_id": node_id,
                        "run_id": run_id,
                        "name": str(call["name"]),
                        "args_inline": arguments,
                        "args_preview": arguments[:4096],
                        "call_index": int(call["ref"]),
                        "record_index": int(record["record_index"]),
                        "created_at": record["created_at"],
                        "status": "running",
                    }
                    calls.append(item)
                    call_by_ref[int(call["ref"])] = item
            elif record_type == "tool_approval":
                phase = str(record["phase"])
                if phase == "requested":
                    approval_status[int(record["ref"])] = "waiting_approval"
                elif phase == "resolved":
                    approval_status[int(record["ref"])] = (
                        "approved" if record.get("decision") == "approved" else "rejected"
                    )
                elif phase == "reused":
                    approval_status[int(record["ref"])] = "approved"
            elif record_type == "tool_result_committed":
                ref = int(record["ref"])
                call = call_by_ref.get(ref)
                if call is None:
                    continue
                call["status"] = approval_status.get(ref) or "complete"
                call_id = str(call["id"])
                status = str(record["status"])
                results[call_id] = {
                    "id": str(record["result_id"]),
                    "node_id": node_id,
                    "run_id": run_id,
                    "tool_call_id": call_id,
                    "status": "error" if status == "failed" else "complete" if status == "completed" else status,
                    "output_preview": str(record["output"]),
                    "image_refs": record.get("image_refs") or [],
                    "metadata": record.get("data") or {},
                    "created_at": record["created_at"],
                }
        for ref, status in approval_status.items():
            if ref in call_by_ref and call_by_ref[ref]["status"] == "running":
                call_by_ref[ref]["status"] = status
        return calls, results

    def patch_session(
        self,
        run: dict[str, Any] | str,
    ) -> "TranscriptPatchSession":
        run_record = self._run_record(run) if isinstance(run, str) else run
        return TranscriptPatchSession(self, run_record)

    @staticmethod
    def _active_text_target(
        items: list[dict[str, Any]], reducer: RunTimelineReducer,
    ) -> tuple[str, str] | None:
        if reducer._active_block_type is None:
            return None
        block_id = reducer.entries[-1]["block"]["id"]
        for item in reversed(items):
            if item["type"] == "assistant_process" and any(
                block["id"] == block_id for block in item["blocks"]
            ):
                return str(item["id"]), str(block_id)
        return None

    def _run_record(self, run_id: str) -> dict[str, Any]:
        run = SQLiteRunRepository(self.persistence).get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        return run

    def live_node_items(
        self,
        conversation_id: str,
        node_id: str,
        stream: dict[str, Any],
        *,
        include_terminal_stream: bool = False,
        projection: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        projected = projection or self._load_node_projection(
            conversation_id, node_id
        )
        node = projected["node"]
        messages = projected["messages"]
        tool_calls = projected["tool_calls"]
        tool_results = projected["tool_results"]
        plans = projected["plans"]
        runs = projected["runs"]
        task_notifications = projected["task_notifications"]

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
            plans_by_id={str(plan["id"]): plan for plan in plans},
            runs=runs,
            task_notifications=task_notifications,
            stream=stream,
            include_terminal_stream=(
                include_terminal_stream and not has_canonical_process
            ),
        )

    def _load_node_projection(
        self, conversation_id: str, node_id: str
    ) -> dict[str, Any]:
        with self.persistence.connect() as conn:
            node = next(
                (
                    item
                    for item in ChatRepository(self.persistence).list_nodes(conversation_id, tip_node_id=node_id)
                    if str(item["id"]) == node_id
                ),
                None,
            )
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
            calls_by_node, tool_results = self._load_tool_data(conversation_id, [node_id])
            tool_calls = calls_by_node.get(node_id, [])
            plans = self._load_plans(conn, conversation_id)
            runs = self._load_runs(conn, conversation_id, [node_id])
            task_notifications = self._load_task_notifications(conn, conversation_id, [node_id])
        return {
            "node": node,
            "messages": messages,
            "tool_calls": tool_calls,
            "tool_results": tool_results,
            "plans": plans,
            "runs": runs,
            "task_notifications": task_notifications,
        }

    def _node_items(
        self,
        *,
        conversation_id: str,
        node: Any,
        messages: list[dict[str, Any]],
        tool_calls: list[dict[str, Any]],
        result_by_call_id: dict[str, dict[str, Any]],
        plans_by_id: dict[str, dict[str, Any]],
        runs: list[dict[str, Any]],
        task_notifications: list[dict[str, Any]],
        stream: dict[str, Any] | None = None,
        include_terminal_stream: bool = False,
    ) -> list[dict[str, Any]]:
        node_id = str(node["id"] if isinstance(node, dict) else node["id"])
        tool_calls = [call for call in tool_calls if not is_housekeeping_tool(str(call.get("name") or ""))]
        result_by_call_id = dict(result_by_call_id)
        for message in messages:
            if message.get("role") != "user" or not message.get("hidden"):
                continue
            action = self._load_json(message.get("content"))
            if isinstance(action, dict) and action.get("plan_id") and action.get("tool_call_id") in result_by_call_id:
                call_id = action["tool_call_id"]
                result_by_call_id[call_id] = {
                    **result_by_call_id[call_id],
                    "output_preview": message["content"],
                }
        items: list[dict[str, Any]] = []
        items.extend(
            self._user_item(conversation_id, node, message)
            for message in messages
            if message.get("role") == "user" and not message.get("hidden")
            and message.get("subtype") not in {"compact_summary", "prune_summary"}
            and not (message.get("metadata") or {}).get("input_status")
        )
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
        has_steering = any((message.get("metadata") or {}).get("input_status") for message in messages)
        latest_run = (node_own_runs or runs)[-1] if runs else {}
        latest_run_metadata = latest_run.get("metadata") if isinstance(latest_run.get("metadata"), dict) else {}
        provider_status = (stream if stream is not None else latest_run_metadata).get("provider_status")
        provider_waiting = raw_status == "running" and provider_status is not None and provider_status["phase"] in {"waiting", "retry_wait"}
        generating_prune = raw_status == "running" and (
            latest_run_metadata.get("slash_command") or {}
        ).get("name") == "prune-summary"
        error_message = str(
            (stream.get("error_message") if stream is not None else latest_run_metadata.get("error"))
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
                    plans_by_id.get(self._tool_result_payload(result).get("plan_id")),
                ))
            elif kind == "plan_approval":
                append_process_item()
                items.append(self._plan_approval_item(
                    conversation_id,
                    call,
                    result,
                    plans_by_id.get(self._tool_result_payload(result).get("plan_id")),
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
        messages_by_id = {message["id"]: message for message in messages}
        for message in messages:
            metadata = message.get("metadata") or {}
            live_message = use_live_stream and metadata.get("run_id") == stream_run_id
            if metadata.get("input_status"):
                if not live_message or metadata["input_status"] == "accepted":
                    key = ((float("inf"), float("inf"), float(message["created_at"]), 0)
                           if live_message else self._message_sort_key(message, run_time_by_id))
                    timeline.append((key, "user_message", message))
            if message.get("subtype") == "delegation":
                timeline.append((self._message_sort_key(message, run_time_by_id), "sidebar_notification", message))
            if has_steering and self._is_visible_assistant_answer(message) and not live_message:
                timeline.append((self._message_sort_key(message, run_time_by_id), "assistant_answer", message))
            if message.get("subtype") == "compact_summary":
                metadata = message["metadata"]
                if use_live_stream and str(metadata.get("run_id") or "") == stream_run_id:
                    continue
                boundary = messages_by_id[metadata["boundary_message_id"]]
                timeline.append((
                    self._message_sort_key(message, run_time_by_id), "compact",
                    self._compact_item(conversation_id, node, boundary, message),
                ))
            if (
                message.get("role") == "assistant"
                and str(message.get("subtype") or "") in PROCESS_MESSAGE_BLOCKS
                and str(message.get("content") or "").strip()
            ):
                metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
                if use_live_stream and message.get("role") == "assistant" and str(metadata.get("run_id") or "") == stream_run_id:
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
                elif entry.get("type") == "compact":
                    timeline.append(((float("inf"), float(index), 0.0, 0), "compact", dict(entry)))
                elif entry.get("type") == "user_message":
                    message = messages_by_id.get(entry["message_id"])
                    if message and (message.get("metadata") or {}).get("input_status"):
                        timeline.append(((float("inf"), float(index), 0.0, 0), "user_message", message))
                elif entry.get("type") == "assistant_answer" and has_steering:
                    message = messages_by_id[entry["message_id"]]
                    timeline.append(((float("inf"), float(index), 0.0, 0), "assistant_answer", message))
        timeline.sort(key=lambda entry: entry[0])
        for _, kind, payload in timeline:
            if kind == "user_message":
                append_process_item()
                item = self._user_item(conversation_id, node, payload)
                if raw_status not in {"running", "stopping", "finalizing"} and item.get("input_status") == "accepted":
                    item["input_status"] = "unapplied"
                items.append(item)
            elif kind == "sidebar_notification":
                append_process_item()
                items.append({
                    "type": kind, "id": f"message:{payload['id']}", "message_id": payload["id"],
                    "conversation_id": conversation_id, "node_id": node_id, "content": payload["content"],
                })
            elif kind == "assistant_answer":
                append_process_item()
                items.append(self._assistant_answer_item(conversation_id, payload, run_by_id))
            elif kind == "process_message":
                block_type = PROCESS_MESSAGE_BLOCKS[str(payload.get("subtype") or "")]
                metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
                append_process_block({
                    "type": block_type,
                    "id": f"{block_type}:{payload['id']}",
                    "content": payload.get("content") or "",
                    "streaming": False,
                }, str(metadata.get("run_id") or "") or None)
            elif kind == "stream_block":
                if str(payload.get("content") or "").strip():
                    append_process_block(payload, stream_run_id)
            elif kind == "compact":
                append_process_item()
                items.append(payload)
            else:
                call = payload
                append_tool_call(call)
        append_process_item()
        for notification in task_notifications:
            items.append(self._task_notification_item(conversation_id, notification))
        live_assistant_message_id = str((stream or {}).get("assistant_message_id") or "")
        visible_answers = [message for message in messages if self._is_visible_assistant_answer(message)]
        answer_items = [] if has_steering else [self._assistant_answer_item(conversation_id, message, run_by_id) for message in visible_answers]
        has_canonical_answer = any(
            not live_assistant_message_id or str(message.get("id") or "") == live_assistant_message_id
            for message in visible_answers
        )
        if (
            stream
            and raw_status in {"running", "finalizing", "complete", "stopped", "error"}
            and live_assistant_message_id
            and str(stream.get("answer") or "").strip()
            and (not has_canonical_answer or (has_steering and use_live_stream))
        ):
            answer_items.append({
                "type": "assistant_answer",
                "id": f"message:{live_assistant_message_id}",
                "conversation_id": conversation_id,
                "node_id": node_id,
                "message_id": live_assistant_message_id,
                "content": stream.get("answer") or "",
                "status": self._assistant_answer_status(raw_status),
                "created_at": None,
            })
            if has_steering and has_canonical_answer:
                canonical_answer = next(message for message in visible_answers if message["id"] == live_assistant_message_id)
                answer_items[-1] = self._assistant_answer_item(conversation_id, canonical_answer, run_by_id)
        if answer_items:
            # 同节点续写共用一个可见回答；保留末次生成的标识和段尾信息。
            item = {**answer_items[-1], "content": "".join(answer["content"] for answer in answer_items)}
            message_order = {message["id"]: index for index, message in enumerate(messages)}
            answer_order = message_order.get(item["message_id"], len(messages))
            insert_at = next((index for index, entry in enumerate(items)
                              if entry["type"] == "compact"
                              and message_order[entry["summary_message_id"]] > answer_order), len(items))
            items.insert(insert_at, item)
        summaries = [message for message in messages if message.get("subtype") == "prune_summary"]
        live_summary = (stream or {}).get("prune_summary")
        if raw_status == "complete" and live_summary and not any(
            message["id"] == live_summary["id"] for message in summaries
        ):
            summaries.append(live_summary)
        items.extend(self._prune_summary_item(conversation_id, message) for message in summaries)
        # 规范消息已按 node_runs.ordinal 排列；同一运行内沿用现有用户、过程、回答顺序。
        message_runs = {message["id"]: (message.get("metadata") or {}).get("run_id") for message in messages}
        run_order = {run_id: index for index, run_id in enumerate(dict.fromkeys(message_runs.values()))}
        items.sort(key=lambda item: run_order.get(
            item.get("run_id") or message_runs.get(item.get("message_id") or item.get("summary_message_id")),
            len(run_order),
        ))
        stream_usage = (stream or {}).get("usage_info")
        if provider_waiting or generating_prune or raw_status in {"stopping", "stopped", "error"} or (
            stream and stream_usage and raw_status == "running"
        ):
            items.append(self._run_status_item(
                conversation_id,
                node_id,
                stream_run_id or self._latest_run_id(node_own_runs or runs),
                raw_status,
                error_message or ("正在生成剪枝摘要" if generating_prune else None),
                stream_usage,
                (stream or {}).get("generation_rate"),
                provider_status if provider_waiting or raw_status == "error" else None,
            ))
        return items

    def _merge_live_tool_calls(
        self,
        stored_calls: list[dict[str, Any]],
        live_calls: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        by_id = {str(call["id"]): index for index, call in enumerate(stored_calls) if call.get("id")}
        merged = list(stored_calls)
        for call in live_calls:
            call_id = str(call.get("id") or "")
            if not call_id:
                continue
            if call_id in by_id:
                index = by_id[call_id]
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
        nodes = {
            str(node["id"]): node
            for node in ChatRepository(self.persistence).list_nodes(conversation_id, tip_node_id=tip_node_id)
        }
        branch: list[dict[str, Any]] = []
        current = nodes.get(tip_node_id)
        while current is not None:
            branch.append(current)
            parent_id = current.get("parent_id")
            current = nodes.get(str(parent_id)) if parent_id not in {None, "None"} else None
        branch.reverse()
        return branch

    def _load_messages(self, conn: Any, conversation_id: str, node_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for node_id, source in messages_by_node(
            ChatRepository(self.persistence), conversation_id, node_ids
        ).items():
            for item in source:
                role = str(getattr(item.get("role"), "value", item.get("role")))
                metadata = {
                    "run_id": item.get("run_id"),
                    "generation_info": item.get("generation_info") or {},
                    "import_files": item.get("import_files") or [],
                    "image_refs": item.get("image_refs") or [],
                    "order": item["record_index"],
                }
                metadata.update({
                    key: value
                    for key, value in item.items()
                    if key not in {
                        "id", "role", "content", "timestamp", "node_id", "run_id",
                        "subtype", "audience", "is_hidden_from_transcript",
                        "is_visible_in_transcript_only", "reasoning", "tool_calls",
                        "model_round_index", "model_route_id", "generation_info",
                        "import_files", "image_refs",
                    }
                })
                base = {
                    "id": str(item["id"]),
                    "conversation_id": conversation_id,
                    "node_id": node_id,
                    "role": role,
                    "content": str(item.get("content") or ""),
                    "subtype": item.get("subtype"),
                    "hidden": bool(item.get("is_hidden_from_transcript")),
                    "transcript_only": bool(item.get("is_visible_in_transcript_only")),
                    "model_round_index": item.get("model_round_index"),
                    "created_at": item.get("timestamp"),
                    "metadata": metadata,
                }
                if role == "assistant" and item.get("reasoning") and not base["hidden"]:
                    grouped[node_id].append({
                        **base,
                        "id": f"{item['id']}:reasoning",
                        "content": str(item["reasoning"]),
                        "subtype": "assistant_process_reasoning",
                    })
                if role == "assistant" and item.get("tool_calls"):
                    if item.get("content"):
                        grouped[node_id].append({
                            **base,
                            "id": f"{item['id']}:content",
                            "subtype": "assistant_round",
                        })
                    continue
                grouped[node_id].append(base)
        return grouped

    def _load_tool_data(
        self, conversation_id: str, node_ids: list[str],
    ) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        results: list[dict[str, Any]] = []
        for node_id, pairs in tool_history_by_node(
            ChatRepository(self.persistence), conversation_id, node_ids
        ).items():
            for call_index, (call_message, result_message) in enumerate(pairs):
                call = (call_message.get("tool_calls") or [{}])[0]
                function = call.get("function") or {}
                arguments = str(function.get("arguments") or "")
                grouped[node_id].append({
                    "id": str(call.get("id") or ""),
                    "provider_tool_call_id": str(call.get("id") or ""),
                    "assistant_message_id": call_message.get("assistant_message_id"),
                    "conversation_id": conversation_id,
                    "node_id": node_id,
                    "run_id": call_message.get("run_id"),
                    "name": str(function.get("name") or ""),
                    "args_inline": arguments,
                    "args_preview": arguments[:4096],
                    "call_index": call_index,
                    "record_index": call_message["record_index"],
                    "created_at": call_message.get("timestamp"),
                    "status": "complete",
                })
                status = str(result_message.get("status") or "completed")
                results.append({
                    "id": str(result_message.get("tool_result_id") or result_message.get("id") or ""),
                    "conversation_id": conversation_id,
                    "node_id": node_id,
                    "run_id": call_message.get("run_id"),
                    "tool_call_id": str(call.get("id") or ""),
                    "status": "error" if status == "failed" else "complete" if status == "completed" else status,
                    "output_preview": str(result_message.get("content") or ""),
                    "image_refs": result_message.get("image_refs") or [],
                    "metadata": result_message.get("data") or {},
                    "created_at": result_message.get("timestamp"),
                })
        return grouped, results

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
        journal = RunJournal(self.persistence.home / "conversations")
        return [
            run if run["committed_at"] is not None else project_run(
                run_id=run["id"],
                conversation_id=conversation_id,
                created_at=run["created_at"],
                committed_at=None,
                records=journal.read_records(conversation_id, run["id"]),
            )
            for run in SQLiteRunRepository(self.persistence).list_runs(conversation_id, node_ids=node_ids)
        ]

    def _load_task_notifications(self, conn: Any, conversation_id: str, node_ids: list[str]) -> list[dict[str, Any]]:
        if not node_ids:
            return []
        rows = conn.execute(
            f"""
            SELECT
              task_notifications.*,
              task_notifications.source_run_kind AS resolved_source_run_kind
            FROM task_notifications
            WHERE task_notifications.conversation_id = ?
              AND task_notifications.delivery_node_id IN ({self._placeholders(node_ids)})
            ORDER BY task_notifications.created_at, task_notifications.id
            """,
            (conversation_id, *node_ids),
        ).fetchall()
        return [dict(row) for row in rows]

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
            **({"input_status": metadata["input_status"]} if metadata.get("input_status") else {}),
        }

    def _prune_summary_item(self, conversation_id: str, message: dict[str, Any]) -> dict[str, Any]:
        metadata = message["metadata"]
        return {
            "type": "prune_summary",
            "id": f"prune-summary:{message['id']}",
            "conversation_id": conversation_id,
            "node_id": message["node_id"],
            "run_id": metadata["run_id"],
            "message_id": message["id"],
            "content": message["content"],
            "created_at": message["created_at"],
            "covered_node_ids": metadata["covered_node_ids"],
            "covered_direct_child_ids": metadata["covered_direct_child_ids"],
            "coverage_notes": metadata["coverage_notes"],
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
            "args_preview": (call.get("args_inline") if call.get("name") in {"edit", "write", "patch"} else call.get("args_preview")) or "",
            "result_preview": result.get("output_preview") if result else None,
            "status": status,
        }
        if result:
            block["tool_result_id"] = result["id"]
            if result.get("image_refs"):
                block["image_refs"] = result["image_refs"]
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
            "args_preview": (call.get("args_inline") if call.get("name") in {"edit", "write", "patch"} else call.get("args_preview")) or "",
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
        generation_rate: dict[str, float] | None = None,
        provider_status: dict[str, Any] | None = None,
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
        if generation_rate is not None:
            item["generation_rate"] = generation_rate
        if provider_status is not None:
            item["provider_status"] = provider_status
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
        if status == "awaiting_approval" and plan is not None:
            if plan.get("exit_tool_call_id") != call["id"]:
                status = "superseded"
            elif plan.get("status") in {"approved", "cancelled"}:
                status = plan["status"]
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

    def _compact_item(
        self, conversation_id: str, node: Any, boundary: dict[str, Any], summary: dict[str, Any],
    ) -> dict[str, Any]:
        metadata = boundary.get("metadata") if isinstance(boundary.get("metadata"), dict) else {}
        return {
            "type": "compact",
            "id": f"compact:{boundary['id']}",
            "conversation_id": conversation_id,
            "node_id": node["id"],
            "summary_message_id": summary["id"],
            "content": summary.get("content") or "",
            "trigger": metadata.get("trigger") or "manual",
            "pre_tokens": metadata.get("pre_tokens"),
            "messages_to_keep": metadata.get("messages_to_keep"),
            "created_at": boundary["created_at"],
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
        payload = self._load_json(raw)
        return payload if isinstance(payload, dict) else {}

    def _tool_result_payload(self, result: dict[str, Any] | None) -> dict[str, Any]:
        if not result:
            return {}
        output = result.get("output_preview")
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
                self._order_number(call["record_index"], 0.0),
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
    ) -> None:
        self.assembler = assembler
        self.run_id = str(run.get("run_id") or run.get("id") or "")
        if not self.run_id:
            raise ValueError("transcript patch session requires run_id")
        self.revision = 0
        self._emitted_revision: int | None = None
        self._emitted: dict[str, dict[str, Any]] = {}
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
            blobs=assembler.blobs,
        )
        self._node_projection: dict[str, Any] | None = None
        self._text_target: tuple[str, str] | None = None

    def feed(self, event: dict[str, Any], *, emit: bool = True) -> dict[str, Any] | None:
        self.revision = int(event["stream_revision"]) + 1
        text_delta = self.reducer.apply(event)
        self.conversation_id = self.reducer.conversation_id
        self.node_id = self.reducer.node_id
        if emit and text_delta and self._text_target and self._text_target[1] == text_delta[0]:
            return self._patch([{
                "op": "append_text", "id": self._text_target[0],
                "block_id": text_delta[0], "text": text_delta[1],
            }])
        if emit and event.get("event_type") == "usage_updated" and self._node_projection is not None:
            emitted = self._emitted
            item_id = f"run-status:{self.run_id}"
            previous = emitted.get(item_id, {})
            item = self.assembler._run_status_item(
                self.conversation_id, self.node_id, self.run_id, self.reducer.status,
                previous.get("message"), self.reducer.usage_info,
                self.reducer.generation_rate, previous.get("provider_status"),
            )
            index = len(emitted) - int(item_id in emitted)
            emitted[item_id] = item
            return self._patch([{"op": "upsert", "item": item, "index": index}])
        return self._build_patch(
            emit=emit,
            force=event.get("event_type") == "run_finished",
            # 是否落日志与是否改变节点历史是两回事；运行状态由 reducer 更新。
            refresh_static=(
                event.get("event_type") in {
                    "message_committed", "run_input_received", "tool_result_committed", "tool_approval",
                    "run_anchor_bound", "run_target_bound", "permission_mode_changed", "run_finished",
                }
                or (event.get("event_type") == "provider_status" and event.get("phase") == "retrying")
            ),
        )

    def restore(self, snapshot: dict[str, Any]) -> None:
        self.reducer = RunTimelineReducer.restore(snapshot)
        self.reducer.blobs = self.assembler.blobs
        self.conversation_id = self.reducer.conversation_id
        self.node_id = self.reducer.node_id
        self._text_target = None
        self.revision = int(snapshot["revision"])
        self._emitted_revision = None
        self._emitted.clear()

    def restored_patch(self) -> dict[str, Any] | None:
        return self._build_patch(emit=True, force=True, refresh_static=True)

    def _build_patch(
        self,
        *,
        emit: bool,
        force: bool,
        refresh_static: bool,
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
            refresh_static = (
                refresh_static
                or self._node_projection is None
            )
            if refresh_static:
                self._node_projection = self.assembler._load_node_projection(
                    self.conversation_id, self.node_id
                )
            with profiler.span("transcript.patch.live_items"):
                items = self.assembler.live_node_items(
                    self.conversation_id,
                    self.node_id,
                    stream,
                    include_terminal_stream=self.reducer.status == "complete",
                    projection=self._node_projection,
                )
            current_ids = {str(item.get("id") or "") for item in items if item.get("id")}
            self._text_target = self.assembler._active_text_target(items, self.reducer)
            emitted = self._emitted
            remove_ids = set(emitted) - current_ids
            operations = [{"op": "remove", "id": item_id} for item_id in sorted(remove_ids)]
            for item_offset, item in enumerate(items):
                item_id = str(item.get("id") or "")
                if not item_id:
                    continue
                if force or emitted.get(item_id) != item:
                    operations.append({
                        "op": "upsert",
                        "item": item,
                        "index": item_offset,
                    })
            emitted.clear()
            emitted.update({
                str(item.get("id") or ""): item
                for item in items
                if item.get("id")
            })
            if not operations and not force:
                return None
            return self._patch(operations)

    def _patch(self, operations: list[dict[str, Any]]) -> dict[str, Any]:
        with get_profiler().span("transcript.patch.revision"):
            base_revision = self._emitted_revision
            self._emitted_revision = self.revision
        terminal = self.reducer.status in {"complete", "error", "stopped"}
        return {
            "type": "transcript_patch",
            "run_id": self.run_id,
            "conversation_id": self.conversation_id,
            "node_id": self.node_id,
            "revision": self.revision,
            "base_revision": base_revision,
            "reset": base_revision is None or terminal,
            "terminal": terminal,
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
        *,
        initial_records: list[dict[str, Any]] | None = None,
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
            blobs=assembler.blobs,
        )
        for record in initial_records or []:
            self.reducer.apply(record)
        self.stored_calls, self.stored_results = assembler._load_run_tool_data(run)
        self.items: list[dict[str, Any]] = []
        self._text_target: tuple[str, str] | None = None

    def prime(self, events: list[dict[str, Any]]) -> None:
        for event in events:
            self.reducer.apply(event)
        self.items = self._items()
        self._text_target = self.assembler._active_text_target(self.items, self.reducer)

    def feed(
        self,
        event: dict[str, Any],
        *,
        run: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if run is not None:
            self.run = dict(run)
        stream_revision = event.get("stream_revision")
        if not isinstance(stream_revision, int):
            raise ValueError("run transcript event requires stream_revision")
        if stream_revision != self.revision:
            raise ValueError(
                f"run transcript event gap: expected {self.revision}, got {stream_revision}"
            )
        self.revision = stream_revision + 1
        text_delta = self.reducer.apply(event)
        event_type = str(event.get("event_type") or "")
        if text_delta and self._text_target and self._text_target[1] == text_delta[0]:
            return self._patch([{
                "op": "append_text", "id": self._text_target[0],
                "block_id": text_delta[0], "text": text_delta[1],
            }])
        if event_type == "usage_updated" and self.items:
            previous = self.items[-1] if self.items[-1]["type"] == "run_status" else {}
            item = self.assembler._run_status_item(
                self.reducer.conversation_id, self.reducer.node_id or f"run:{self.reducer.run_id}",
                self.reducer.run_id, self.reducer.status, previous.get("message"),
                self.reducer.usage_info, self.reducer.generation_rate, previous.get("provider_status"),
            )
            index = len(self.items) - int(bool(previous))
            if previous:
                self.items[index] = item
            else:
                self.items.append(item)
            return self._patch([{"op": "upsert", "item": item, "index": index}])
        if event_type in {
            "message_committed",
            "tool_execution_started",
            "tool_result_committed",
            "tool_approval",
            "run_finished",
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
        self._text_target = self.assembler._active_text_target(next_items, self.reducer)
        return self._patch(operations)

    def _patch(self, operations: list[dict[str, Any]]) -> dict[str, Any]:
        run_id = str(self.run.get("run_id") or self.run.get("id") or "")
        terminal = self.reducer.status in {"complete", "error", "stopped"}
        if terminal:
            operations = [{"op": "upsert", "item": item, "index": index}
                          for index, item in enumerate(self.items)]
        return {
            "type": "transcript_patch",
            "scope": "run",
            "run_id": run_id,
            "conversation_id": str(self.run.get("conversation_id") or ""),
            "node_id": None,
            "revision": self.revision,
            "base_revision": self.revision - 1,
            "reset": terminal,
            "terminal": terminal,
            "status": str(self.run.get("status") or "running"),
            "operations": operations,
        }

    def _items(self) -> list[dict[str, Any]]:
        complete = (
            self.reducer.status in {"complete", "error", "stopped"}
            and self.revision >= int(self.run.get("stream_revision") or 0)
        )
        return self.assembler._run_items(
            self.run,
            self.reducer,
            self.stored_calls,
            self.stored_results,
            complete=complete,
        )
