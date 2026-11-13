"""侧边对话通过结构化历史和独立工具信息读取、引导主对话。"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from backend.core.transcript import TranscriptAssembler

from .base import BaseTool
from .security.capabilities import ToolCapability


def serialize_history(payload: dict[str, Any], budget: int = 8000) -> str:
    """优先保留回答；只裁剪文本字段，保持编号、分页与结构完整。"""
    def encode(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    encoded = encode(payload)
    if len(encoded.encode("utf-8")) <= budget:
        return encoded
    payload["truncated"] = True
    for turn in payload["turns"]:
        answers = [item for item in turn["items"] if item["type"] == "agentMessage"]
        turn["items"] = answers[-1:]
        turn["truncated"] = True

    def shorten(value, length):
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                if key in {"text", "title", "preview", "arguments", "message", "plan"} and isinstance(item, str):
                    result[key] = item[:length]
                    if len(item) > length:
                        result["truncated"] = True
                else:
                    result[key] = shorten(item, length)
            return result
        if isinstance(value, list):
            return [shorten(item, length) for item in value]
        return value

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
        "按轮次读取关联主对话的最新结构化历史，包括正在生成的文字、工具调用和运行状态。"
        "只有 1 个活动聊天运行时读取该运行的目标节点；没有活动运行或多个分支同时运行时读取界面选中的分支。"
        "回答当前进展或行为原因前必须重新调用。轮次从新到旧返回，轮内按原顺序排列；"
        "使用 page.nextCursor 继续读取更早轮次。默认不返回工具输出，可通过 includeOutputs 请求。"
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
                    "expectedRunId": {"type": "string", "minLength": 1, "description": "最新读取结果 thread.activeRuns 中当前主运行的编号，变化时发送失败。"},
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
