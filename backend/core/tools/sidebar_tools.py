"""侧边对话通过结构化历史和独立工具信息读取、引导主对话。"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from backend.core.transcript import TranscriptAssembler

from .base import BaseTool
from .item_history import ItemHistory
from .security.capabilities import ToolCapability


def serialize_history(payload: dict[str, Any], budget: int = 8000) -> str:
    """保留轮次、工具引用和分页，优先裁剪文本而不是删除执行证据。"""
    def encode(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    encoded = encode(payload)
    if len(encoded.encode("utf-8")) <= budget:
        return encoded
    payload["truncated"] = True

    def shorten(value, length):
        if isinstance(value, dict):
            result = {}
            truncated = False
            for key, item in value.items():
                if key in {"text", "title", "preview", "arguments", "message", "plan"} and isinstance(item, str):
                    result[key] = item[:length]
                    if len(item) > length:
                        truncated = True
                else:
                    result[key] = shorten(item, length)
            if truncated:
                result["truncated"] = True
            return result
        if isinstance(value, list):
            return [shorten(item, length) for item in value]
        return value

    if len(encode(shorten(payload, 0)).encode("utf-8")) > budget:
        for turn in payload["turns"]:
            answers = [item for item in turn["items"] if item["type"] == "agentMessage"]
            turn["items"] = answers[-1:]
            turn["truncated"] = True
    low, high, fitted = 0, budget, None
    while low <= high:
        length = (low + high) // 2
        candidate = encode(shorten(payload, length))
        if len(candidate.encode("utf-8")) <= budget:
            fitted = candidate
            low = length + 1
        else:
            high = length - 1
    if fitted is None:
        raise ValueError("历史元数据超过输出预算")
    return fitted


class ReadMainConversationTool(BaseTool):
    name = "read_main_conversation"
    description = (
        "Read the bound main conversation before judging progress. Follow its sole active chat run; "
        "when multiple chats are active or none is active, read the selected branch. Supervisors get compact item pages, "
        "starting at the latest turn, in chronological order; no reasoning or per-item identifiers. User text is verbatim. "
        "Tool keys name tools; omitted state/error means the call returned, not task acceptance. Command out is a preview. "
        "Use page.cursor: next continues, current with view=detail expands, newer (compact only) reads new/updated work, "
        "older reads the prior turn. Filter by tool/match/kind/turn. Follow the cursor to finish split text; "
        "changed streaming text must be reopened. Pages are limited to 8000 bytes. "
        "Ordinary sidebars default to the legacy turn view with page.nextCursor and optional output previews."
    )
    capabilities = {ToolCapability.READ_ONLY, ToolCapability.PARALLEL_SAFE}

    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object", "additionalProperties": False,
            "properties": {
                "cursor": {"type": "string", "description": "前次返回的 page.nextCursor。"},
                "turnLimit": {"type": "integer", "minimum": 1, "maximum": 10, "description": "读取轮数，默认 1。"},
                "includeOutputs": {"type": "boolean", "description": "是否返回工具结果预览，默认否。"},
                "maxOutputCharsPerItem": {"type": "integer", "minimum": 0, "maximum": 20000, "description": "每项工具输出的字符上限，默认 2000。"},
                "view": {"type": "string", "enum": ["compact", "detail"], "description": "实验监督默认 compact；detail 用同一工具展开原始参数和结果。普通侧栏未指定时保留原有按轮读取。"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "条目页大小，默认 20，实际还受整页预算限制。"},
                "direction": {"type": "string", "enum": ["next", "current", "newer", "older"], "description": "条目游标方向；newer 返回新增和更新，未读完时继续使用 newer。"},
                "tool": {"type": "string", "description": "只读取指定工具的调用。"},
                "match": {"type": "string", "description": "匹配原文、文件路径或命令参数中的子串。"},
                "kind": {"type": "string", "enum": ["user", "note", "answer", "tool", "event"]},
                "turn": {"type": "integer", "minimum": 0, "description": "无游标时选择轮次，0 为最新轮，1 为上一轮。"},
            },
        }

    async def execute(self, **kwargs) -> str:
        context = kwargs["_runtime_context"]
        chat_manager = context["chat_manager"]
        repository = chat_manager.chat_repository
        sidebar = repository.get_conversation(context["conversation_id"])
        parent_id = json.loads(sidebar["settings_json"])["sidebar_parent_id"]
        try:
            parent = repository.get_conversation(parent_id)
        except KeyError:
            raise ValueError("主对话已删除")
        # 活动投影在事件循环上取快照，数据库读取和序列化交给现有线程池。
        streams = chat_manager.run_manager.conversation_streams(parent_id)
        runs = chat_manager.run_manager.list_active(parent_id)
        main_runs = [run for run in runs if run["kind"] == "chat" and run.get("target_node_id")]
        if len(main_runs) == 1:
            parent = {**parent, "current_node_id": main_runs[0]["target_node_id"]}
        if json.loads(sidebar["settings_json"]).get("supervised") or kwargs.get("view"):
            item_context = {**context, "history_commands": {
                run["run_id"]: {"run": run, **chat_manager.run_manager.timeline_snapshot(run["run_id"])}
                for run in runs if run["kind"] == "command"
            }}
            return await asyncio.to_thread(ItemHistory(item_context, parent, streams, runs).read, dict(kwargs))
        return await asyncio.to_thread(self._execute_sync, dict(kwargs), parent, streams, runs)

    def _execute_sync(self, kwargs, parent, streams, runs) -> str:
        chat_manager = kwargs["_runtime_context"]["chat_manager"]
        parent_id = parent["id"]
        limit = int(kwargs.get("turnLimit", 1))
        page = TranscriptAssembler(chat_manager.chat_repository.persistence).read_turns(
            parent_id, parent["current_node_id"], streams,
            cursor=kwargs.get("cursor"), limit=limit,
        )
        output_limit = int(kwargs.get("maxOutputCharsPerItem", 2000))
        for turn in page["data"]:
            items = []
            for item in turn["items"]:
                if item["type"] == "user_message":
                    text = item["content"]
                    items.append({"type": "userMessage", "id": item["message_id"], "content": [{
                        "type": "text", "text": text[:2000], "truncated": len(text) > 2000,
                    }]})
                elif item["type"] == "assistant_answer":
                    items.append({"type": "agentMessage", "id": item["message_id"], "text": item["content"], "phase": "final"})
                elif item["type"] == "assistant_process":
                    for block in item["blocks"]:
                        if block["type"] == "content":
                            items.append({"type": "agentMessage", "id": block["id"], "text": block["content"], "phase": "commentary"})
                        elif block["type"] == "tool_call":
                            call = {"type": "toolCall", "id": block["tool_call_id"], "name": block["tool_name"],
                                    "arguments": block["args_preview"][:2000], "status": block["status"]}
                            if kwargs.get("includeOutputs", False) and block.get("tool_result_id"):
                                call["tool_result_id"] = block["tool_result_id"]
                                result = chat_manager.run_manager.repository.get_tool_result_slice(
                                    parent_id, block["tool_result_id"], offset=0, limit=max(1, output_limit),
                                )
                                call["output"] = {"text": result["content"][:output_limit],
                                                  "truncated": result["total_chars"] > output_limit,
                                                  "originalChars": result["total_chars"]}
                            items.append(call)
                elif item["type"] in {"plan_question", "plan_approval", "tool_approval", "compact", "prune_summary", "task_notification"}:
                    items.append(item)
            turn["items"] = items[-20:]
        branch_ids = set(page["branch_node_ids"])
        active = [run for run in runs if run.get("target_node_id") in branch_ids]
        return serialize_history({
            "schemaVersion": 1,
            "thread": {"id": parent_id, "nodeId": parent["current_node_id"],
                       "title": parent["title"][:2000],
                       "status": {"type": "active", "activeFlags": ["waitingOnApproval"] if any(run["status"] == "waiting_approval" for run in active) else []} if active else {"type": "idle"},
                       "activeRuns": [{"id": run["run_id"], "status": run["status"]} for run in active]},
            "page": {"order": "newest_first", "limit": limit, "hasMore": page["next_cursor"] is not None, "nextCursor": page["next_cursor"]},
            "turns": page["data"],
        })


class NotifyMainConversationTool(BaseTool):
    name = "notify_main_conversation"
    description = (
        "向关联主对话指定运行中的模型发送来自侧边助手的工具信息。"
        "仅在用户明确要求转达或调整主对话方向时调用，忠实保留用户约束。"
        "消息在下一次模型调用前生效，不中断当前工具，也不授予新的用户权限。"
        "主对话已结束或正在停止时明确失败。"
    )
    capabilities = {ToolCapability.MUTATES_RUNTIME_STATE}

    def parameters_schema(self) -> dict[str, Any]:
        return {"type": "object", "additionalProperties": False,
                "properties": {
                    "message": {"type": "string", "minLength": 1, "description": "用户要求转达的方向、约束或纠正。"},
                    "expectedRunId": {"type": "string", "minLength": 1, "description": "普通侧栏从 thread.activeRuns 读取，实验监督者从 supervise status 的 active_runs 读取；必须是当前执行主运行，变化时发送失败。"},
                }, "required": ["message", "expectedRunId"]}

    async def execute(self, **kwargs) -> str:
        context = kwargs["_runtime_context"]
        chat_manager = context["chat_manager"]
        sidebar = chat_manager.chat_repository.get_conversation(context["conversation_id"])
        result = await chat_manager.send_run_input(
            conversation_id=json.loads(sidebar["settings_json"])["sidebar_parent_id"],
            source_conversation_id=context["conversation_id"], source_run_id=context["run_id"],
            content=kwargs["message"], expected_run_id=kwargs["expectedRunId"],
        )
        return json.dumps(result, ensure_ascii=False)
