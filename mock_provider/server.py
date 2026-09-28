"""测试用 OpenAI Chat Completions 模拟上游服务。

用户消息关键字触发固定输出场景（见 scripts.py）；`/__mock__/` 前缀提供
配置、运行指标与请求日志控制端点。协议端严格对齐 ChatTree 的
OpenAICompatibleProvider SSE 解析器（delta.content / reasoning_content /
tool_calls / finish_reason / [DONE]）。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .scripts import (
    SCENARIOS,
    Abort,
    Content,
    Delay,
    Fail,
    Finish,
    Malformed,
    Reasoning,
    ToolCall,
    resolve_scenario,
    verify_segments,
)

DEFAULT_CONFIG: Dict[str, Any] = {
    "script": "test1",
    "chars_per_second": 0.0,  # 0 = 不限速
    "inter_chunk_delay_ms": 0.0,
    "first_token_delay_ms": 0.0,
    "chunk_size": 8,
    "idle_gap_ms": 0.0,
    "fail_first": 1,  # 前 N 次流式请求注入 Fail（测重试）
    "include_usage": True,
}


class MockState:
    """进程内状态：全局默认配置、请求日志与运行指标。"""

    def __init__(self) -> None:
        self.config: Dict[str, Any] = dict(DEFAULT_CONFIG)
        self.lock = threading.Lock()
        self.requests: List[Dict[str, Any]] = []
        self.request_count = 0
        self.stream_request_count = 0
        self.active_streams = 0
        self.peak_streams = 0
        self.bytes_sent = 0
        self.errors = 0

    def reset(self) -> None:
        with self.lock:
            self.config = dict(DEFAULT_CONFIG)
            self.requests.clear()
            self.request_count = 0
            self.stream_request_count = 0
            self.active_streams = 0
            self.peak_streams = 0
            self.bytes_sent = 0
            self.errors = 0

    def log_request(self, body: Dict[str, Any], headers: Dict[str, str]) -> None:
        with self.lock:
            self.request_count += 1
            if body.get("stream"):
                self.stream_request_count += 1
            self.requests.append({
                "index": self.request_count,
                "time": time.time(),
                "stream": bool(body.get("stream")),
                "model": body.get("model"),
                "messages": body.get("messages"),
                "tools": body.get("tools"),
                "user_agent": headers.get("user-agent"),
            })

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "config": dict(self.config),
                "request_count": self.request_count,
                "stream_request_count": self.stream_request_count,
                "active_streams": self.active_streams,
                "peak_streams": self.peak_streams,
                "bytes_sent": self.bytes_sent,
                "errors": self.errors,
                "requests": list(self.requests),
            }


def create_app() -> FastAPI:
    app = FastAPI(title="ChatTree Mock Provider")
    state = MockState()
    app.state.mock_state = state

    def get_state(request: Request) -> MockState:
        return request.app.state.mock_state

    # ── 协议端点 ──────────────────────────────────────────────────────

    @app.get("/v1/models")
    async def list_models() -> Dict[str, Any]:
        return {
            "object": "list",
            "data": [
                {"id": model, "object": "model", "owned_by": "mock"}
                for model in ("mock-model", "kimi-k2.6")
            ],
        }

    @app.post("/v1/chat/completions")
    async def chat_completions(
        request: Request,
        mock_state: MockState = Depends(get_state),
    ):
        body = await request.json()
        mock_state.log_request(body, dict(request.headers))
        messages = body.get("messages") or []
        keyword, params, segments = resolve_scenario(
            messages, {**mock_state.config, "request_index": mock_state.stream_request_count}
        )

        # 回显系统提示词、全部上下文与工具 schema：把实际请求内容作为回复输出。
        if keyword == "test_echo_context":
            segments = [Content(_format_messages(messages, body.get("tools"))), Finish("stop")]

        if error := verify_segments(segments, messages, params):
            mock_state.errors += 1
            return JSONResponse(
                status_code=400,
                content={"error": {"message": error, "type": "mock_verify_failed"}},
            )

        failure = next((s for s in segments if isinstance(s, Fail)), None)
        if failure is not None and mock_state.stream_request_count <= int(
            params.get("fail_first", 0)
        ):
            mock_state.errors += 1
            try:
                content = json.loads(failure.body)
            except json.JSONDecodeError:
                content = {"error": {"message": failure.body}}
            return JSONResponse(status_code=failure.status, content=content)

        if body.get("stream"):
            return StreamingResponse(
                _stream_segments(segments, params, mock_state),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache"},
            )
        return _non_stream_response(segments, params)

    # ── 控制端点 ──────────────────────────────────────────────────────

    @app.get("/__mock__/config")
    async def get_config(mock_state: MockState = Depends(get_state)) -> Dict[str, Any]:
        return mock_state.config

    @app.post("/__mock__/config")
    async def update_config(
        payload: Dict[str, Any],
        mock_state: MockState = Depends(get_state),
    ) -> Dict[str, Any]:
        mock_state.config.update(payload)
        return mock_state.config

    @app.get("/__mock__/status")
    async def get_status(mock_state: MockState = Depends(get_state)) -> Dict[str, Any]:
        return mock_state.snapshot()

    @app.get("/__mock__/requests")
    async def get_requests(
        mock_state: MockState = Depends(get_state),
    ) -> List[Dict[str, Any]]:
        return list(mock_state.requests)

    @app.delete("/__mock__/requests")
    async def clear_requests(mock_state: MockState = Depends(get_state)) -> Dict[str, str]:
        with mock_state.lock:
            mock_state.requests.clear()
        return {"cleared": "true"}

    @app.get("/__mock__/scripts")
    async def list_scripts() -> Dict[str, Any]:
        return {
            name: {
                str(round_index): [type(seg).__name__ for seg in segments]
                for round_index, segments in rounds.items()
            }
            for name, rounds in SCENARIOS.items()
        }

    return app


# ── SSE 流式生成 ───────────────────────────────────────────────────────

def _chunk_delay(params: Dict[str, Any]) -> float:
    """每段增量之间的发送间隔（秒）。"""
    if float(params.get("inter_chunk_delay_ms") or 0) > 0:
        return float(params["inter_chunk_delay_ms"]) / 1000.0
    rate = float(params.get("chars_per_second") or params.get("rate") or 0)
    if rate > 0:
        chunk_size = max(1, int(params.get("chunk_size") or 8))
        return chunk_size / rate
    return 0.0


def _delta(delta: Dict[str, Any], finish_reason: Optional[str] = None) -> str:
    event = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


def _format_messages(
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """把请求 messages 与工具 schema 格式化为可读文本。

    系统提示词单独列出，其余消息按角色逐条输出（跳过 system 避免重复），
    最后输出请求携带的工具 schema（ChatTree 通过 body.tools 注入）。
    """
    system_parts = [
        str(message.get("content") or "")
        for message in messages
        if isinstance(message, dict) and str(message.get("role") or "") == "system"
    ]
    lines: List[str] = []
    lines.append("===== 系统提示词 =====")
    lines.append("\n\n".join(part for part in system_parts if part) or "(无)")
    lines.append("")
    lines.append("===== 全部上下文 =====")
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "")
        # 系统提示词已在顶部单独完整展示，全部上下文区跳过 system 消息避免重复。
        if role == "system":
            continue
        header = f"--- message {index} [{role}]"
        name = message.get("name")
        tool_call_id = message.get("tool_call_id")
        if name:
            header += f" name={name}"
        if tool_call_id:
            header += f" tool_call_id={tool_call_id}"
        lines.append(header)
        content = message.get("content")
        if content is not None:
            lines.append(str(content))
        tool_calls = message.get("tool_calls")
        if tool_calls:
            lines.append("tool_calls: " + json.dumps(tool_calls, ensure_ascii=False))
        lines.append("")
    lines.append("===== 工具 Schema =====")
    if not tools:
        lines.append("(无)")
    else:
        for index, tool in enumerate(tools):
            if not isinstance(tool, dict):
                continue
            function = tool.get("function") if isinstance(tool.get("function"), dict) else {}
            lines.append(f"--- tool {index} [{function.get('name') or tool.get('type') or '?'}]")
            lines.append(json.dumps(function, ensure_ascii=False, indent=1))
            lines.append("")
    return "\n".join(lines)


async def _emit(line: str, state: MockState, delay: float) -> str:
    state.bytes_sent += len(line.encode("utf-8"))
    if delay > 0:
        await asyncio.sleep(delay)
    return line


def _usage(finish: Finish, params: Dict[str, Any]) -> Dict[str, int]:
    prompt = int(params.get("prompt_tokens", finish.prompt_tokens))
    completion = int(params.get("completion_tokens", finish.completion_tokens))
    return {"prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": prompt + completion}


async def _stream_segments(
    segments: List[Any],
    params: Dict[str, Any],
    state: MockState,
) -> AsyncIterator[str]:
    with state.lock:
        state.active_streams += 1
        state.peak_streams = max(state.peak_streams, state.active_streams)
    try:
        first_delay = float(params.get("first_token_delay_ms") or 0) / 1000.0
        if first_delay > 0:
            await asyncio.sleep(first_delay)
        delay = _chunk_delay(params)
        idle_gap = float(params.get("idle_gap_ms") or 0) / 1000.0
        tool_index = 0
        for segment in segments:
            if isinstance(segment, Reasoning):
                yield await _emit(_delta({"reasoning_content": segment.text}), state, delay)
            elif isinstance(segment, Content):
                chunk_size = max(1, int(params.get("chunk_size") or 8))
                for offset in range(0, len(segment.text), chunk_size):
                    piece = segment.text[offset:offset + chunk_size]
                    yield await _emit(_delta({"content": piece}), state, delay)
            elif isinstance(segment, ToolCall):
                name = str(params.get("tool") or segment.name)
                arguments = str(params.get("args") or segment.arguments)
                # tool_call id 用 UUID 保证全局唯一：ChatTree 的 add_tool_call 按
                # (conversation_id, id) 冲突覆盖，若 id 跨节点/跨 mock 重启复用，会
                # 覆盖前一轮或前一个节点的工具调用记录，导致 transcript 工具调用丢失。
                call_id = f"call_{uuid.uuid4().hex}"
                call = {
                    "index": tool_index,
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": arguments},
                }
                if segment.split_args and len(arguments) > 1:
                    mid = len(arguments) // 2
                    first = dict(call)
                    first["function"] = {"name": name, "arguments": arguments[:mid]}
                    second = {"index": tool_index, "function": {"arguments": arguments[mid:]}}
                    yield await _emit(_delta({"tool_calls": [first]}), state, delay)
                    yield await _emit(_delta({"tool_calls": [second]}), state, delay)
                else:
                    yield await _emit(_delta({"tool_calls": [call]}), state, delay)
                tool_index += 1
            elif isinstance(segment, Delay):
                await asyncio.sleep(segment.seconds)
            elif isinstance(segment, Malformed):
                state.bytes_sent += len(segment.line) + 2
                yield f"{segment.line}\n\n"
            elif isinstance(segment, Finish):
                yield await _emit(_delta({}, segment.reason), state, delay)
                if params.get("include_usage", True):
                    usage = {
                        "choices": [],
                        "usage": _usage(segment, params),
                    }
                    yield await _emit(
                        f"data: {json.dumps(usage, ensure_ascii=False)}\n\n",
                        state,
                        0.0,
                    )
                yield "data: [DONE]\n\n"
                return
            elif isinstance(segment, Abort):
                return
            if idle_gap > 0:
                await asyncio.sleep(idle_gap)
    finally:
        with state.lock:
            state.active_streams -= 1


def _non_stream_response(segments: List[Any], params: Dict[str, Any]) -> JSONResponse:
    """非流式响应：聚合所有段为单个 chat.completion JSON。"""
    content_parts: List[str] = []
    tool_calls: List[Dict[str, Any]] = []
    finish = Finish()
    tool_index = 0
    for segment in segments:
        if isinstance(segment, Content):
            content_parts.append(segment.text)
        elif isinstance(segment, ToolCall):
            name = str(params.get("tool") or segment.name)
            arguments = str(params.get("args") or segment.arguments)
            tool_calls.append({
                "id": f"call_{tool_index}",
                "type": "function",
                "function": {"name": name, "arguments": arguments},
            })
            tool_index += 1
        elif isinstance(segment, Finish):
            finish = segment
    message: Dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
    if tool_calls:
        message["tool_calls"] = tool_calls
    payload = {
        "id": "mock-chat-completion",
        "object": "chat.completion",
        "created": int(time.time()),
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": finish.reason,
        }],
    }
    if params.get("include_usage", True):
        payload["usage"] = _usage(finish, params)
    return JSONResponse(payload)
