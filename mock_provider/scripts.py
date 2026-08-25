"""Mock 上游场景定义：用户消息关键字触发固定输出段序列（无状态、确定性）。

输出段类型与 OpenAI Chat Completions SSE 的 delta 字段一一对应：
- Reasoning   -> delta.reasoning_content
- Content     -> delta.content
- ToolCall    -> delta.tool_calls（参数可拆成多段增量）
- Finish      -> finish_reason
- Fail        -> HTTP 错误注入
- Delay       -> 段间延迟（测超时）
- Abort       -> 流中段（不发 [DONE]）
- Malformed   -> 注入畸形 SSE 行（测解析容错）
- VerifyToolResult -> 断言上一轮 tool 消息内容包含指定子串
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple


# ── 输出段类型 ──────────────────────────────────────────────────────────

@dataclass
class Reasoning:
    text: str


@dataclass
class Content:
    text: str


@dataclass
class ToolCall:
    name: str
    arguments: str = "{}"
    split_args: bool = True


@dataclass
class VerifyToolResult:
    contains: str


@dataclass
class Finish:
    reason: str = "stop"


@dataclass
class Fail:
    status: int = 500
    body: str = "{}"


@dataclass
class Delay:
    # seconds 可为占位符（如 "{sleep}"），materialize 时替换为参数值。
    seconds: Union[float, str] = 0.0


@dataclass
class Abort:
    pass


@dataclass
class Malformed:
    line: str = "data: {not-json"


# ── 内置场景 ────────────────────────────────────────────────────────────
# 每个场景是 {轮次: [输出段]}；轮次 = 已回传的 tool 结果消息数（0 起始）。

SCENARIOS: Dict[str, Dict[int, List[Any]]] = {
    "test1": {0: [Content("这是 test1 的固定回答。"), Finish("stop")]},
    "test2": {
        0: [
            Reasoning("test2 思考：先分析输入，再组织回答。"),
            Content("这是 test2 的回答。"),
            Finish("stop"),
        ],
    },
    "test3": {
        0: [
            Reasoning("test3 思考：需要调用工具。"),
            ToolCall("read", '{"path": "hello.txt"}'),
            Finish("tool_calls"),
        ],
        1: [Content("test3 read 工具执行完成。"), Finish("stop")],
    },
    "test4": {
        0: [ToolCall("read", '{"path": "hello.txt"}'), Finish("tool_calls")],
        1: [
            # 默认校验 read 结果结构（path 键无论文件是否存在都返回）；
            # 需要内容级强校验时用参数 `verify=<子串>` 覆盖。
            VerifyToolResult("path"),
            Content("test4 工具结果校验通过。"),
            Finish("stop"),
        ],
    },
    "test5": {
        0: [ToolCall("read", '{"path": "hello.txt"}'), Finish("tool_calls")],
        1: [ToolCall("read", '{"path": "world.txt"}'), Finish("tool_calls")],
        2: [Content("test5 两次文件读取完成。"), Finish("stop")],
    },
    "test6": {
        0: [
            Fail(429, '{"error": {"message": "mock 429", "type": "rate_limit_error"}}'),
            Content("test6 重试后成功。"),
            Finish("stop"),
        ],
    },
    "test7": {0: [Delay(30.0), Content("test7 迟到的内容。"), Finish("stop")]},
    "test8": {
        0: [
            Content("test8 前半段。"),
            Delay(30.0),
            Content("test8 后半段。"),
            Finish("stop"),
        ],
    },
    "test9": {0: [Content("test9 不完整输出。"), Finish("length")]},
    "test10": {0: [Content("test10 部分输出。"), Abort()]},
    "test11": {0: [Malformed(), Content("test11 正常内容。"), Finish("stop")]},
    "test12": {0: [Content("test12 无 usage 输出。"), Finish("stop")]},
    "test_shell": {
        0: [
            Reasoning("test_shell 思考：需要运行一个长时间命令。"),
            # timeout 是模型尝试传入的额外参数：shell 工具 schema 无此字段，
            # 应被忽略，命令仍按后端默认 shell_initial_wait_seconds 后台化。
            ToolCall("shell", '{"command": "python -c \\"import time; time.sleep(5)\\"", "timeout": 1}'),
            Finish("tool_calls"),
        ],
        1: [Content("test_shell 命令执行完成。"), Finish("stop")],
    },
    # 测 command 推后台时间：sleep 秒数由参数 `sleep=<秒>` 控制（默认 30）。
    # round 0 发长命令触发自动后台化；round 1 用返回的 command_run_id 调 wait_command 收结果。
    "test_command_background": {
        0: [
            Reasoning("test_command_background 思考：运行长时间命令以触发自动后台化。"),
            ToolCall(
                "shell",
                '{"command": "python -c \\"import time; time.sleep({sleep})\\"", "timeout": 1}',
            ),
            Finish("tool_calls"),
        ],
        1: [
            ToolCall("wait_command", '{"command_run_id": "{command_run_id}"}'),
            Finish("tool_calls"),
        ],
        2: [Content("test_command_background 命令已后台化并等待完成。"), Finish("stop")],
    },
    # 测 wait agent 等待时间：wait 秒数由参数 `wait=<秒>` 控制（默认 30）。
    # round 0 spawn 一个 subagent；round 1 用返回的 run_id 调 wait_agent 收结果。
    # subagent 的 prompt 是另一个 mock 可解析的关键字 `test_sleep sleep=<秒>`，
    # 使 subagent 通过 mock 运行指定时长，从而测量 wait_agent 的等待行为。
    "test_wait_agent": {
        0: [
            Reasoning("test_wait_agent 思考：spawn 一个 subagent 并等待其完成。"),
            ToolCall(
                "agent",
                '{"action": "spawn", "agent_name": "explorer", "task": "test_sleep sleep={sleep}"}',
            ),
            Finish("tool_calls"),
        ],
        1: [
            ToolCall("agent", '{"action": "wait", "run_ids": ["{run_id}"], "timeout_seconds": {wait}}'),
            Finish("tool_calls"),
        ],
        2: [Content("test_wait_agent 已完成等待。"), Finish("stop")],
    },
    # 供 subagent 使用的等待场景：收到 `test_sleep sleep=<秒>` 时先等待指定时长再回复，
    # 使 subagent 运行持续约 sleep 秒，用于测量 wait_agent 等待时间。
    "test_sleep": {
        0: [
            Reasoning("test_sleep 思考：等待指定时长后回复。"),
            Delay("{sleep}"),
            Content("test_sleep 等待完成。"),
            Finish("stop"),
        ],
    },
    # subagent timeline：占位延迟提供稳定的工具前/最终回答前暂停点。
    "test_child_timeline": {
        0: [
            Reasoning("test_child_timeline 思考：先读取 hello.txt。"),
            Delay("{pause_before_tool}"),
            ToolCall("read", '{"path": "hello.txt"}'),
            Finish("tool_calls"),
        ],
        1: [
            VerifyToolResult("MOCK_FILE_SENTINEL_HELLO"),
            Reasoning("test_child_timeline 思考：已验证工具结果。"),
            Delay("{pause_before_final}"),
            Content("test_child_timeline 已验证工具结果并完成。"),
            Finish("stop"),
        ],
    },
    "test_long_reasoning": {
        0: [
            Reasoning("R" * 65536),
            Delay("{pause}"),
            Content("test_long_reasoning complete."),
            Finish("stop"),
        ],
    },
    # 回显收到的系统提示词与全部上下文：内容由 server 端用实际请求 messages 填充。
    "test_echo_context": {
        0: [Content(""), Finish("stop")],
    },
}

DEFAULT_SCENARIO = "test1"


# ── 解析与轮次判定 ──────────────────────────────────────────────────────

def parse_command(content: Any) -> Tuple[str, Dict[str, Any]]:
    """解析用户消息为 (关键字, 参数)。格式：`关键字 k=v k=v ...`。"""
    text = str(content or "").strip()
    if not text:
        return "", {}
    if text.startswith("echo:"):
        return "echo", {"text": text[len("echo:"):].strip()}
    parts = text.split()
    params: Dict[str, Any] = {}
    for part in parts[1:]:
        key, sep, value = part.partition("=")
        if sep and key:
            params[key] = value
    return parts[0], params


def _last_user_message(messages: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for message in reversed(messages or []):
        if isinstance(message, dict) and str(message.get("role") or "") == "user":
            return message
    return None


def tool_round_count(messages: List[Dict[str, Any]]) -> int:
    """当前工具轮次：只统计最后一条 user 消息之后的 tool 结果消息。

    多轮对话中 ChatTree 会把完整历史（含此前节点的 tool 结果）一起发送，
    若统计全部 tool 消息会把新一轮误判为高轮次，导致 mock 直接返回最终回复
    而不发工具调用。
    """
    last_user_index = -1
    for index, message in enumerate(messages or []):
        if isinstance(message, dict) and str(message.get("role") or "") == "user":
            last_user_index = index
    return sum(
        1
        for message in (messages or [])[last_user_index + 1:]
        if isinstance(message, dict) and str(message.get("role") or "") == "tool"
    )


def _last_tool_result_field(messages: List[Dict[str, Any]], field: str) -> Optional[str]:
    """从最近一条 tool 结果提取指定字段（用于跨轮次传递 run_id 等）。

    工具结果可能是 JSON（如 read/shell 完成）也可能是纯文本（如 shell 推后台
    的 `Command moved to background. command_run_id: xxx`），两种都支持。
    """
    for message in reversed(messages or []):
        if not (isinstance(message, dict) and str(message.get("role") or "") == "tool"):
            continue
        content = str(message.get("content") or "")
        try:
            parsed = json.loads(content)
            if isinstance(parsed, dict) and parsed.get(field) is not None:
                return str(parsed[field])
        except json.JSONDecodeError:
            pass
        match = re.search(rf"{re.escape(field)}\s*[:：]\s*([^\s.,;，。]+)", content)
        if match:
            return match.group(1)
    return None


def _render_tool_call(tool_call: ToolCall, params: Dict[str, Any], messages: List[Dict[str, Any]]) -> ToolCall:
    """替换 ToolCall 参数中的占位符：{sleep}/{wait} 取参数，{run_id}/{command_run_id} 取上一轮工具结果。"""
    args = tool_call.arguments
    command_run_id = _last_tool_result_field(messages, "command_run_id") or _last_tool_result_field(messages, "run_id") or ""
    replacements = {
        "{sleep}": str(params.get("sleep", "30")),
        "{wait}": str(params.get("wait", "30")),
        "{run_id}": _last_tool_result_field(messages, "run_id") or "",
        "{command_run_id}": command_run_id,
    }
    for placeholder, value in replacements.items():
        args = args.replace(placeholder, value)
    return ToolCall(tool_call.name, args, tool_call.split_args)


def _materialize_segments(
    segments: List[Any],
    params: Dict[str, Any],
    messages: List[Dict[str, Any]],
) -> List[Any]:
    """复制段序列并替换占位符（ToolCall 参数、Delay 秒数），避免污染共享的 SCENARIOS 定义。"""
    out: List[Any] = []
    for segment in segments:
        if isinstance(segment, ToolCall):
            out.append(_render_tool_call(segment, params, messages))
        elif isinstance(segment, Delay) and isinstance(segment.seconds, str):
            placeholder = segment.seconds.strip()
            key = (
                placeholder[1:-1]
                if placeholder.startswith("{") and placeholder.endswith("}")
                else placeholder
            )
            try:
                seconds = float(str(params.get(key, "0")))
            except ValueError:
                seconds = 0.0
            out.append(Delay(seconds))
        else:
            out.append(segment)
    return out


def resolve_scenario(
    messages: List[Dict[str, Any]],
    defaults: Dict[str, Any],
) -> Tuple[str, Dict[str, Any], List[Any]]:
    """从消息列表解析 (关键字, 合并参数, 当前轮次输出段)。"""
    last_user = _last_user_message(messages)
    keyword, params = parse_command(last_user.get("content") if last_user else None)
    params = {**defaults, **params}
    if keyword == "echo":
        return "echo", params, [Content(str(params.get("text") or "")), Finish("stop")]
    if keyword not in SCENARIOS:
        keyword = str(params.get("script") or DEFAULT_SCENARIO)
    round_index = tool_round_count(messages)
    rounds = SCENARIOS.get(keyword, SCENARIOS[DEFAULT_SCENARIO])
    segments = rounds.get(round_index) or rounds.get(0) or []
    return keyword, params, _materialize_segments(segments, params, messages)


def verify_segments(
    segments: List[Any],
    messages: List[Dict[str, Any]],
    params: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """校验段：最近一条 tool 消息内容必须包含目标子串，失败返回错误信息。

    目标子串默认取段内 contains，可被参数 `verify=<子串>` 覆盖。
    """
    params = params or {}
    tool_contents = [
        str(message.get("content") or "")
        for message in (messages or [])
        if isinstance(message, dict) and str(message.get("role") or "") == "tool"
    ]
    for segment in segments:
        if isinstance(segment, VerifyToolResult):
            contains = str(params.get("verify") or segment.contains)
            if not tool_contents or not any(
                contains in content for content in tool_contents
            ):
                return (
                    f"mock verify failed: tool result missing {contains!r} "
                    f"(got {len(tool_contents)} tool messages)"
                )
    return None
