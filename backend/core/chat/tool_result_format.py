"""工具结果格式化：将原始工具输出转换为模型可见的紧凑形式。"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from ..config.config import cfg
from ..config.types import Message


def tool_result_preview_chars() -> int:
    tools_config = cfg.data.get("tools", {}) if isinstance(cfg.data, dict) else {}
    return int(tools_config.get("max_result_length", 8000))


def tool_result_preview(output: str, limit: int = 4096) -> str:
    value = output or ""
    if len(value) <= limit:
        return value
    try:
        payload = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return value[:limit]
    if not isinstance(payload, (dict, list)):
        return value[:limit]

    def compact(item: Any, string_limit: int, item_limit: int) -> Any:
        if isinstance(item, dict):
            compacted = {}
            for key, child in item.items():
                child_limit = item_limit
                if key == "files" and isinstance(child, list) and all(
                    isinstance(entry, dict) for entry in child
                ):
                    child_limit = len(child)
                compacted[key] = compact(child, string_limit, child_limit)
            return compacted
        if isinstance(item, list):
            return [compact(child, string_limit, item_limit) for child in item[:item_limit]]
        if isinstance(item, str) and len(item) > string_limit:
            return f"{item[:max(0, string_limit - 1)]}…"
        return item

    for string_limit, item_limit in (
        (1024, 20),
        (512, 10),
        (256, 5),
        (128, 3),
        (64, 2),
        (32, 1),
    ):
        preview = json.dumps(
            compact(payload, string_limit, item_limit),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        if len(preview) <= limit:
            return preview

    fallback = {"truncated": True, "preview": value[:limit // 2]}
    preview = json.dumps(fallback, ensure_ascii=False, separators=(",", ":"))
    while len(preview) > limit:
        fallback["preview"] = fallback["preview"][:-(len(preview) - limit)]
        preview = json.dumps(fallback, ensure_ascii=False, separators=(",", ":"))
    return preview


def round_tool_result_budget_chars() -> int:
    tools_config = cfg.data.get("tools", {}) if isinstance(cfg.data, dict) else {}
    default_budget = tool_result_preview_chars() * 4
    return int(tools_config.get("max_round_result_length", default_budget))


def read_tool_result_hint(tool_result_id: str, offset: int = 0) -> str:
    args = json.dumps(
        {"tool_result_id": tool_result_id, "offset": offset},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return f"read({args})"


def format_persisted_tool_result(
    *,
    raw_result: str,
    tool_result_id: str,
) -> str:
    preview_chars = tool_result_preview_chars()
    if len(raw_result) <= preview_chars:
        return raw_result
    preview = raw_result[:preview_chars]
    payload: Dict[str, Any] = {
        "tool_result_id": tool_result_id,
        "total_chars": len(raw_result),
        "truncated": True,
        "preview": preview,
        "read_more": read_tool_result_hint(tool_result_id, len(preview)),
    }
    return json.dumps(payload, ensure_ascii=False)


def _parse_json_object(raw_result: str) -> Optional[Dict[str, Any]]:
    try:
        parsed = json.loads(raw_result)
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _extract_diff_snapshot(raw_result: str) -> Optional[Dict[str, Any]]:
    """从写类工具的原始结果提取内容快照：{绝对路径: {before, existed, after?}}。"""
    parsed = _parse_json_object(raw_result)
    if parsed is None or "before" not in parsed:
        return None

    def entry(p: Any) -> Dict[str, Any]:
        item: Dict[str, Any] = {"before": str(p.get("before") or ""), "existed": bool(p.get("existed"))}
        if "after" in p:
            item["after"] = str(p.get("after") or "")
        return item

    before_path = parsed.get("before_path")
    if isinstance(before_path, str):
        return {before_path: entry(parsed)}
    if isinstance(parsed.get("before"), dict):
        before_map = parsed["before"]
        existed_map = parsed.get("existed") or {}
        after_map = parsed.get("after") if isinstance(parsed.get("after"), dict) else {}
        return {
            str(file_path): {"before": str(content or ""), "existed": bool(existed_map.get(file_path)), **({"after": str(after_map[file_path])} if file_path in after_map else {})}
            for file_path, content in before_map.items()
        }
    return None


def _strip_diff_snapshot(raw_result: str) -> str:
    """从原始结果中去掉内容快照字段；无快照时原样返回，避免改动其格式化。"""
    parsed = _parse_json_object(raw_result)
    if parsed is None or not any(key in parsed for key in ("before", "existed", "before_path", "after")):
        return raw_result
    for key in ("before", "existed", "before_path", "after"):
        parsed.pop(key, None)
    return json.dumps(parsed, ensure_ascii=False)


def persist_model_visible_tool_result(
    chat_repository,
    *,
    raw_result: str,
    name: str,
    conversation_id: str,
    node_id: Optional[str],
    tool_call_id: Optional[str],
    run_id: Optional[str] = None,
) -> Dict[str, Optional[str]]:
    if chat_repository is None:
        return {"content": raw_result, "tool_result_id": None}

    if tool_call_id and not chat_repository.tool_call_exists(
        conversation_id,
        tool_call_id,
        run_id=run_id,
    ):
        call_kwargs: Dict[str, Any] = {
            "tool_call_id": tool_call_id,
            "name": name,
            "arguments": None,
            "status": "running",
        }
        if run_id is not None:
            call_kwargs["run_id"] = run_id
        chat_repository.add_tool_call(conversation_id, node_id, **call_kwargs)
    metadata: Dict[str, Any] = {"tool_name": name}
    content = raw_result
    diff_before = _extract_diff_snapshot(raw_result)
    if diff_before is not None:
        metadata["diff_before"] = diff_before
        content = _strip_diff_snapshot(raw_result)
    result_kwargs: Dict[str, Any] = {
        "conversation_id": conversation_id,
        "node_id": node_id,
        "tool_call_id": tool_call_id,
        "output": content,
        "metadata": metadata,
    }
    if run_id is not None:
        result_kwargs["run_id"] = run_id
    tool_result_id = chat_repository.add_tool_result(**result_kwargs)
    return {
        "content": format_persisted_tool_result(
            raw_result=content,
            tool_result_id=tool_result_id,
        ),
        "tool_result_id": tool_result_id,
    }


def build_model_visible_tool_result(
    chat_repository,
    *,
    raw_result: str,
    name: str,
    conversation_id: str,
    node_id: Optional[str],
    tool_call_id: Optional[str],
    run_id: Optional[str] = None,
) -> str:
    return str(
        persist_model_visible_tool_result(
            chat_repository,
            raw_result=raw_result,
            name=name,
            conversation_id=conversation_id,
            node_id=node_id,
            tool_call_id=tool_call_id,
            run_id=run_id,
        )["content"]
    )


def summarize_persisted_tool_result(message: Message) -> str:
    tool_result_id = message.get("tool_result_id")
    if not tool_result_id:
        return str(message.get("content") or "")
    return "\n".join([
        f"persisted: {tool_result_id}",
        f"read_more: {read_tool_result_hint(str(tool_result_id), 0)}",
    ])


def apply_round_tool_result_budget(tool_messages: List[Message]) -> List[Message]:
    budget = round_tool_result_budget_chars()
    if budget <= 0:
        return [Message(dict(message)) for message in tool_messages]

    out = [Message(dict(message)) for message in tool_messages]

    def visible_len(message: Message) -> int:
        return len(str(message.get("model_visible_content") or message.get("content") or ""))

    total = sum(visible_len(message) for message in out)
    while total > budget:
        candidates = [
            (visible_len(message), index)
            for index, message in enumerate(out)
            if (
                message.get("tool_result_id")
                and not message.get("_round_budget_shortened")
                and len(summarize_persisted_tool_result(message)) < visible_len(message)
            )
        ]
        if not candidates:
            break
        _, index = max(candidates)
        if "raw_content" not in out[index]:
            out[index]["raw_content"] = str(
                out[index].get("model_visible_content") or out[index].get("content") or ""
            )
        shortened = summarize_persisted_tool_result(out[index])
        out[index]["content"] = shortened
        out[index]["model_visible_content"] = shortened
        out[index]["_round_budget_shortened"] = True
        new_total = sum(visible_len(message) for message in out)
        if new_total >= total:
            break
        total = new_total
    for message in out:
        message.pop("_round_budget_shortened", None)
    return out
