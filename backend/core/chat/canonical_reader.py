"""从 V3 run records 批量投影消息、工具历史与模型状态。"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

from ..config.types import Message, Role
from ..persistence.blob_store import BlobStore
from ..runs.projector import is_prune_summary_run, load_node_run_records, resolve_text
from .tool_result_format import reference_embedded_binary


BLOCKING_PLAN_TOOLS = {"ask_user_question", "exit_plan_mode"}


def _tool_result_payload(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def has_blocking_plan_participation_result(messages: List[Dict[str, Any]]) -> bool:
    for message in messages:
        if str(message.get("name") or "") not in BLOCKING_PLAN_TOOLS:
            continue
        payload = _tool_result_payload(
            message.get("raw_content") or message.get("content")
        )
        if str(payload.get("status") or "") in {
            "awaiting_approval",
            "awaiting_question",
        }:
            return True
    return False


def _node_records(chat_repository: Any, conversation_id: str, node_ids: List[str]):
    if chat_repository is None or not node_ids:
        return {}
    return load_node_run_records(
        chat_repository.persistence,
        conversation_id,
        node_ids,
    )


def messages_by_node(
    chat_repository: Any,
    conversation_id: str,
    node_ids: List[str],
) -> Dict[str, List[Message]]:
    records_by_node = _node_records(chat_repository, conversation_id, node_ids)
    if not records_by_node:
        return {}
    blobs = BlobStore(chat_repository.persistence)
    grouped: Dict[str, List[Message]] = {}
    for node_id, runs in records_by_node.items():
        messages: List[Message] = []
        for run_id, records in runs:
            received = {record["message_id"] for record in records if record["record_type"] == "run_input_received"}
            applied = {record["message_id"] for record in records if record["record_type"] == "message_committed"}
            prune_run = is_prune_summary_run(records)
            completed = bool(records and records[-1].get("record_type") == "run_finished"
                             and records[-1]["status"] == "completed")
            stopped_output = next((
                record for record in reversed(records) if record["record_type"] == "message_committed"
            ), None) if records and records[-1].get("status") == "cancelled" else None
            for record in records:
                pending_input = record.get("record_type") == "run_input_received"
                if pending_input and record["message_id"] in applied:
                    continue
                if record.get("record_type") != "message_committed" and not pending_input:
                    continue
                if prune_run and (not completed or record.get("subtype") != "prune_summary"):
                    continue
                role = Role(str(record["role"]))
                audience = "transcript" if pending_input else str(record["audience"])
                message = Message({
                    "id": str(record["message_id"]),
                    "role": role,
                    "content": resolve_text(record["content"], blobs),
                    "timestamp": float(record["created_at"]),
                    "node_id": node_id,
                    "run_id": run_id,
                    "record_index": int(record["record_index"]),
                    "audience": audience,
                })
                if audience in {"model", "internal"}:
                    message["is_hidden_from_transcript"] = True
                if audience == "transcript":
                    message["is_visible_in_transcript_only"] = True
                if record["message_id"] in received:
                    message["input_status"] = "accepted" if pending_input else "applied"
                if record.get("subtype"):
                    message["subtype"] = str(record["subtype"])
                if isinstance(record.get("data"), dict):
                    message.update(record["data"])
                for field_name in (
                    "import_files",
                    "image_refs",
                    "slash_command",
                    "active_skill_names",
                    "name",
                ):
                    if field_name in record:
                        message[field_name] = record[field_name]
                if role == Role.ASSISTANT:
                    if record.get("interrupted"):
                        message["interrupted"] = True
                    # 停止时的最后一段正文仍单独展示；中断标记只阻止把它当作已完成回答续跑。
                    if record.get("interrupted") and record is not stopped_output:
                        message["subtype"] = "assistant_round"
                    if record.get("reasoning") is not None:
                        message["reasoning"] = resolve_text(record["reasoning"], blobs)
                    if record.get("round_index") is not None:
                        message["model_round_index"] = int(record["round_index"])
                    if record.get("model_route_id"):
                        message["model_route_id"] = str(record["model_route_id"])
                    if record.get("tool_calls"):
                        message["tool_calls"] = [
                            {
                                "id": str(call["tool_call_id"]),
                                "type": "function",
                                "function": {
                                    "name": str(call["name"]),
                                    "arguments": resolve_text(call["arguments"], blobs),
                                },
                            }
                            for call in record["tool_calls"]
                        ]
                    if record.get("usage"):
                        usage = dict(record["usage"])
                        message["generation_info"] = {
                            "tokens_used": int(usage.get("total_tokens") or 0),
                            "usage_info": usage,
                            "status": "completed",
                        }
                messages.append(message)
        if messages:
            grouped[node_id] = messages
    return grouped


def model_state_items_by_node(
    chat_repository: Any,
    conversation_id: str,
    node_ids: List[str],
) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for node_id, runs in _node_records(
        chat_repository, conversation_id, node_ids
    ).items():
        items: List[Dict[str, Any]] = []
        for _, records in runs:
            for record in records:
                if record.get("record_type") != "message_committed":
                    continue
                message_id = str(record["message_id"])
                route_id = str(record.get("model_route_id") or "")
                round_index = int(record.get("round_index") or 0)
                for index, state in enumerate(record.get("model_state_items") or []):
                    items.append({
                        "id": f"{message_id}:{index}",
                        "assistant_message_id": message_id,
                        "route_id": route_id,
                        "index": index,
                        "round_index": round_index,
                        "kind": str(state["kind"]),
                        "native_payload": state["payload"],
                    })
        if items:
            grouped[node_id] = items
    return grouped


def compact_metadata_by_node(
    chat_repository: Any,
    conversation_id: str,
    node_ids: List[str],
) -> Dict[str, Dict[str, Any]]:
    compact: Dict[str, Dict[str, Any]] = {}
    for node_id, messages in messages_by_node(
        chat_repository, conversation_id, node_ids
    ).items():
        for message in reversed(messages):
            if message.get("subtype") != "compact_boundary":
                continue
            compact[node_id] = {
                key: value
                for key, value in dict(message).items()
                if key not in {
                    "id",
                    "role",
                    "content",
                    "timestamp",
                    "node_id",
                    "run_id",
                    "record_index",
                    "audience",
                    "subtype",
                    "is_hidden_from_transcript",
                }
            }
            break
    return compact


def prune_summaries_by_node(
    chat_repository: Any,
    conversation_id: str,
    node_ids: List[str],
) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for node_id, messages in messages_by_node(
        chat_repository, conversation_id, node_ids
    ).items():
        for message in messages:
            if message.get("subtype") != "prune_summary":
                continue
            record = {
                key: value
                for key, value in dict(message).items()
                if key not in {
                    "role",
                    "timestamp",
                    "node_id",
                    "run_id",
                    "audience",
                    "is_hidden_from_transcript",
                }
            }
            record.update({
                "id": str(message.get("id") or ""),
                "summary": str(message.get("content") or ""),
                "created_at": message["timestamp"],
                "type": "prune_summary",
                "status": "completed",
            })
            grouped.setdefault(node_id, []).append(record)
    for summaries in grouped.values():
        summaries.reverse()
    return grouped


def latest_assistant_answer(
    chat_repository: Any,
    conversation_id: str,
    node_id: str,
) -> Optional[Message]:
    for message in reversed(
        messages_by_node(chat_repository, conversation_id, [node_id]).get(node_id, [])
    ):
        if message.get("role") == Role.ASSISTANT and not message.get("tool_calls"):
            return message
    return None


def tool_history_by_node(
    chat_repository: Any,
    conversation_id: str,
    node_ids: List[str],
) -> Dict[str, List[Tuple[Message, Message]]]:
    records_by_node = _node_records(chat_repository, conversation_id, node_ids)
    if not records_by_node:
        return {}
    blobs = BlobStore(chat_repository.persistence)
    grouped: Dict[str, List[Tuple[Message, Message]]] = {}
    for node_id, runs in records_by_node.items():
        pairs: List[Tuple[Message, Message]] = []
        for run_id, records in runs:
            calls: dict[int, tuple[str, dict[str, Any], float, int]] = {}
            results: dict[int, dict[str, Any]] = {}
            for record in records:
                if record.get("record_type") == "message_committed":
                    for call in record.get("tool_calls") or []:
                        calls[int(call["ref"])] = (
                            str(record["message_id"]),
                            call,
                            float(record["created_at"]),
                            int(record["record_index"]),
                        )
                elif record.get("record_type") == "tool_result_committed":
                    results[int(record["ref"])] = record
            for ref, (assistant_id, call, created_at, record_index) in calls.items():
                result = results.get(ref)
                if result is None:
                    continue
                call_id = str(call["tool_call_id"])
                name = str(call["name"])
                output = str(result["output"])
                arguments = resolve_text(call["arguments"], blobs)
                # 未生成过预览的历史结果，其原文就是 output；已有预览不改写原文偏移。
                visible = output
                if not result.get("raw_ref") and not (
                    name == "read" and _tool_result_payload(arguments).get("tool_result_id")
                ):
                    visible = reference_embedded_binary(output, str(result["result_id"]))
                pairs.append((
                    Message({
                        "id": assistant_id,
                        "assistant_message_id": assistant_id,
                        "record_index": record_index,
                        "run_id": run_id,
                        "node_id": node_id,
                        "role": Role.ASSISTANT,
                        "content": "",
                        "timestamp": int(created_at),
                        "tool_calls": [{
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": arguments,
                            },
                        }],
                    }),
                    Message({
                        "id": str(result["result_id"]),
                        "role": Role.TOOL,
                        "content": output,
                        "model_visible_content": visible,
                        "name": name,
                        "tool_call_id": call_id,
                        "tool_result_id": str(result["result_id"]),
                        "timestamp": int(float(result["created_at"])),
                        "status": str(result["status"]),
                        "data": result.get("data") or {},
                        **({"image_refs": result["image_refs"]} if result.get("image_refs") else {}),
                    }),
                ))
        if pairs:
            grouped[node_id] = pairs
    return grouped


def tool_context_by_node(
    chat_repository: Any,
    conversation_id: str,
    node_ids: List[str],
) -> Dict[str, List[Dict[str, Any]]]:
    return {
        node_id: [dict(result) for _, result in pairs]
        for node_id, pairs in tool_history_by_node(
            chat_repository, conversation_id, node_ids
        ).items()
    }
