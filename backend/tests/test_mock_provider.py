"""Mock 上游服务测试：场景引擎单测 + 真实 HTTP 端到端 + ChatManager 全链路。"""

import asyncio
import json
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

sys.path.insert(0, ".")

from mock_provider.scripts import (
    Reasoning,
    VerifyContext,
    VerifyToolResult,
    parse_command,
    resolve_scenario,
    tool_round_count,
    verify_segments,
)
from mock_provider.server import create_app

from backend.api.routes import messages as messages_route
from backend.core.agents import AgentMailbox
from backend.api.routes.messages import SendMessageRequest
from backend.core.agents.runtime import AgentRuntime
from backend.core.agents.subagent_executor import SubagentExecutor
from backend.core.agents.types import AgentSource
from backend.core.capabilities.registry import CapabilityRegistry
from backend.core.capabilities.types import AgentDefinition
from backend.core.chat.chat_manager import ChatManager
from backend.tests.run_journal_support import stream_run
from backend.core.command_runtime import CommandExecutor
from backend.core.config.config import DEFAULT_MODEL_TRANSPORT, cfg
from backend.core.config.types import Message, ModelRoute, Role, StreamStatus
from backend.core.model.model_manager import ModelManager
from backend.core.model.providers.openai_compatible import OpenAICompatibleProvider
from backend.core.notifications import TaskNotificationService
from backend.core.persistence.database import SQLitePersistence
from backend.core.persistence.repository import ChatRepository
from backend.core.persistence.run_repository import SQLiteRunRepository
from backend.core.runs import (
    RunJournal,
    RunKind,
    RunManager,
    RunStartCoordinator,
    RunStatus,
    canonical_run_record,
)
from backend.core.storage.chat_storage import ChatStorage
from backend.core.storage.prompt_storage import PromptStorage
from backend.core.tools.code.common import CodeToolConfig
from backend.core.tools.code.run_command import RunCommandTool
from backend.core.tools.agent_tools import register_agent_management_tools
from backend.core.tools.tool_manager import ToolManager
from backend.core.transcript import TranscriptAssembler
from backend.core.workflows import WorkflowManager


# ── 场景引擎单测 ────────────────────────────────────────────────────────

def test_parse_command_plain_keyword():
    assert parse_command("test3") == ("test3", {})


def test_parse_command_with_params():
    assert parse_command("test3 rate=5 tool=read") == ("test3", {"rate": "5", "tool": "read"})


def test_parse_command_echo():
    assert parse_command("echo:hello world") == ("echo", {"text": "hello world"})


def test_parse_command_empty():
    assert parse_command("") == ("", {})
    assert parse_command(None) == ("", {})


def test_tool_round_count():
    messages = [
        {"role": "user", "content": "test3"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call_0"}]},
        {"role": "tool", "content": "result"},
    ]
    assert tool_round_count(messages) == 1


def test_tool_round_count_treats_parallel_results_as_one_tool_round():
    messages = [
        {"role": "user", "content": "test_parallel_tool_calls"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_hello"}, {"id": "call_world"}],
        },
        {"role": "tool", "content": '{"path":"hello.txt"}'},
        {"role": "tool", "content": '{"path":"world.txt"}'},
    ]
    assert tool_round_count(messages) == 1


def test_tool_round_count_ignores_historical_tool_messages():
    """新节点重发场景：最后一条 user 消息之前的历史 tool 消息不计入当前轮次。"""
    messages = [
        {"role": "user", "content": "test5"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call_7"}]},
        {"role": "tool", "content": "MOCK_FILE_SENTINEL_HELLO"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call_8"}]},
        {"role": "tool", "content": "MOCK_FILE_SENTINEL_WORLD"},
        {"role": "assistant", "content": "test5 两次文件读取完成。"},
        {"role": "user", "content": "test5"},
    ]
    assert tool_round_count(messages) == 0
    keyword, params, segments = resolve_scenario(messages, {})
    assert keyword == "test5"
    assert [type(s).__name__ for s in segments] == ["ToolCall", "Finish"]
    assert segments[0].name == "read"


def test_resolve_scenario_rounds():
    keyword, params, segments = resolve_scenario(
        [{"role": "user", "content": "test3"}], {}
    )
    assert keyword == "test3"
    assert [type(s).__name__ for s in segments] == ["Reasoning", "ToolCall", "Finish"]

    messages = [
        {"role": "user", "content": "test3"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call_0"}]},
        {"role": "tool", "content": "ok"},
    ]
    keyword, params, segments = resolve_scenario(messages, {})
    assert keyword == "test3"
    assert [type(s).__name__ for s in segments] == ["Delay", "Content", "Finish"]
    assert segments[0].seconds == 0.0


def test_resolve_scenario_default_fallback():
    keyword, params, segments = resolve_scenario(
        [{"role": "user", "content": "ping"}], {"script": "test2"}
    )
    assert keyword == "test2"
    assert type(segments[0]) is Reasoning


def test_resolve_scenario_echo():
    keyword, params, segments = resolve_scenario(
        [{"role": "user", "content": "echo:hi"}], {}
    )
    assert keyword == "echo"
    assert segments[0].text == "hi"


def test_wait_agent_spawns_sleep_scenario_task():
    """test_wait_agent 的 spawn task 必须是另一个 mock 可解析的关键字字符串。"""
    keyword, params, segments = resolve_scenario(
        [{"role": "user", "content": "test_wait_agent sleep=5 wait=60"}], {}
    )
    assert keyword == "test_wait_agent"
    spawn = segments[1]
    assert spawn.name == "agent"
    payload = json.loads(spawn.arguments)
    assert payload["action"] == "spawn"
    # task 是 mock 可解析的关键字，而非自然语言
    assert payload["task"] == "test_sleep sleep=5"


def test_child_timeline_has_deterministic_tool_rounds():
    keyword, _params, segments = resolve_scenario(
        [{
            "role": "user",
            "content": (
                "test_child_timeline pause_before_tool=0.25 "
                "pause_before_final=0.5"
            ),
        }],
        {},
    )
    assert keyword == "test_child_timeline"
    assert [type(segment).__name__ for segment in segments] == [
        "Reasoning",
        "Delay",
        "ToolCall",
        "Finish",
    ]
    assert segments[1].seconds == 0.25
    assert segments[2].name == "read"
    assert json.loads(segments[2].arguments) == {"path": "hello.txt"}

    messages = [
        {
            "role": "user",
            "content": (
                "test_child_timeline pause_before_tool=0.25 "
                "pause_before_final=0.5"
            ),
        },
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call_child"}]},
        {"role": "tool", "content": "MOCK_FILE_SENTINEL_HELLO"},
    ]
    _keyword, params, final_segments = resolve_scenario(messages, {})
    assert verify_segments(final_segments, messages, params) is None
    assert [type(segment).__name__ for segment in final_segments] == [
        "VerifyToolResult",
        "Reasoning",
        "Delay",
        "Content",
        "Finish",
    ]
    assert final_segments[2].seconds == 0.5


def test_parallel_tool_calls_scenario_has_one_parallel_tool_round():
    keyword, params, segments = resolve_scenario(
        [{"role": "user", "content": "test_parallel_tool_calls"}],
        {},
    )
    assert keyword == "test_parallel_tool_calls"
    assert [type(segment).__name__ for segment in segments] == [
        "Reasoning",
        "ToolCall",
        "ToolCall",
        "Finish",
    ]
    assert [json.loads(segment.arguments) for segment in segments[1:3]] == [
        {"path": "hello.txt"},
        {"path": "world.txt"},
    ]

    messages = [
        {"role": "user", "content": "test_parallel_tool_calls"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_hello"}, {"id": "call_world"}],
        },
        {"role": "tool", "content": '{"path":"hello.txt"}'},
        {"role": "tool", "content": '{"path":"world.txt"}'},
    ]
    _keyword, _params, final_segments = resolve_scenario(messages, {})
    assert verify_segments(final_segments, messages, params) is None
    assert [type(segment).__name__ for segment in final_segments] == [
        "VerifyToolResult",
        "Delay",
        "Content",
        "Finish",
    ]
    assert final_segments[1].seconds == 0.0


@pytest.mark.parametrize(
    ("keyword", "expected_types"),
    [
        ("test_long_content", ["Content", "Delay", "Finish"]),
        ("test_approval_side_effect", ["ToolCall", "Finish"]),
        ("test_command_stream", ["ToolCall", "Finish"]),
    ],
)
def test_p0_supplemental_scenarios_are_deterministic(keyword, expected_types):
    resolved, _params, segments = resolve_scenario(
        [{"role": "user", "content": keyword}],
        {},
    )
    assert resolved == keyword
    assert [type(segment).__name__ for segment in segments] == expected_types
    if keyword == "test_long_content":
        assert len(segments[0].text) == 32768
        assert segments[1].seconds == 0.0
    else:
        assert segments[0].name == "shell"


def test_sleep_scenario_delay_placeholder():
    """test_sleep 场景的 Delay 秒数由参数替换，subagent 因此运行指定时长。"""
    from mock_provider.scripts import Delay

    keyword, params, segments = resolve_scenario(
        [{"role": "user", "content": "test_sleep sleep=5"}], {}
    )
    assert keyword == "test_sleep"
    delay = next(segment for segment in segments if isinstance(segment, Delay))
    assert delay.seconds == 5.0


def test_format_messages_returns_system_and_full_context():
    """_format_messages 格式化系统提示词与全部上下文（纯函数，中文断言）。"""
    from mock_provider.server import _format_messages

    messages = [
        {"role": "system", "content": "系统提示词内容"},
        {"role": "user", "content": "test_echo_context"},
        {"role": "assistant", "content": "之前回答", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
        {"role": "tool", "content": "工具结果", "name": "read", "tool_call_id": "c1"},
    ]
    text = _format_messages(messages)
    assert "===== 系统提示词 =====" in text
    assert "系统提示词内容" in text
    assert "===== 全部上下文 =====" in text
    assert "[user]" in text and "test_echo_context" in text
    assert "[tool] name=read tool_call_id=c1" in text
    assert "工具结果" in text


def test_echo_context_returns_system_and_full_context(asgi_client):
    """test_echo_context 场景经 HTTP 回显收到的上下文（拼接 SSE content 断言）。"""
    import json as _json

    messages = [
        {"role": "system", "content": "system prompt ABC"},
        {"role": "user", "content": "test_echo_context"},
        {"role": "assistant", "content": "prev", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
        {"role": "tool", "content": "tool result", "name": "read", "tool_call_id": "c1"},
    ]
    response = asgi_client.post(
        "/v1/chat/completions",
        json={"model": "mock-model", "messages": messages, "stream": True},
    )
    assert response.status_code == 200
    body = response.content.decode("utf-8", errors="replace")
    events = [
        _json.loads(line[6:])
        for line in body.splitlines()
        if line.startswith("data: ") and line[6:] != "[DONE]"
    ]
    content = "".join(
        event["choices"][0]["delta"].get("content", "")
        for event in events
        if event.get("choices")
    )
    assert "===== 系统提示词 =====" in content
    assert "system prompt ABC" in content
    assert "===== 全部上下文 =====" in content
    assert "[user]" in content and "test_echo_context" in content
    assert "[tool] name=read tool_call_id=c1" in content
    assert "tool result" in content


def test_format_messages_includes_tools_schema():
    """_format_messages 输出请求携带的工具 schema（ChatTree 经 body.tools 注入）。"""
    from mock_provider.server import _format_messages

    messages = [{"role": "user", "content": "test_echo_context"}]
    tools = [{
        "type": "function",
        "function": {"name": "read", "description": "Read files.", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}},
    ]
    text = _format_messages(messages, tools)
    assert "===== 工具 Schema =====" in text
    assert "--- tool 0 [read]" in text
    assert '"name": "read"' in text
    assert '"description": "Read files."' in text


def test_verify_segments_pass_and_fail():
    segments = [VerifyToolResult("MOCK_TOOL_RESULT")]
    assert (
        verify_segments(segments, [{"role": "tool", "content": "abc MOCK_TOOL_RESULT def"}])
        is None
    )
    error = verify_segments(segments, [{"role": "tool", "content": "abc"}])
    assert error and "MOCK_TOOL_RESULT" in error
    assert verify_segments(segments, []) is not None
    # 参数 verify 覆盖段内 contains
    assert verify_segments([VerifyToolResult("a")], [{"role": "tool", "content": "b"}], {"verify": "b"}) is None


# ── 控制端点（进程内 ASGI）──────────────────────────────────────────────

@pytest.fixture()
def asgi_client():
    return TestClient(create_app())


def test_models_endpoint(asgi_client):
    response = asgi_client.get("/v1/models")
    assert response.status_code == 200
    assert [model["id"] for model in response.json()["data"]] == ["mock-model", "kimi-k2.6"]


def test_control_endpoints(asgi_client):
    config = asgi_client.get("/__mock__/config").json()
    assert config["script"] == "test1"

    updated = asgi_client.post("/__mock__/config", json={"script": "test2"}).json()
    assert updated["script"] == "test2"

    scripts = asgi_client.get("/__mock__/scripts").json()
    assert "test3" in scripts and "Reasoning" in scripts["test3"]["0"]

    status = asgi_client.get("/__mock__/status").json()
    assert status["request_count"] == 0

    assert asgi_client.delete("/__mock__/requests").json() == {"cleared": "true"}


def test_chat_completions_non_stream(asgi_client):
    response = asgi_client.post(
        "/v1/chat/completions",
        json={
            "model": "mock-model",
            "messages": [{"role": "user", "content": "test1"}],
            "stream": False,
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["choices"][0]["message"]["content"] == "这是 test1 的固定回答。"
    assert payload["choices"][0]["finish_reason"] == "stop"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("command,expected", [
    ("test_auto_compact", {"prompt_tokens": 179_999, "completion_tokens": 1, "total_tokens": 180_000}),
    ("test9 prompt_tokens=123 completion_tokens=17", {"prompt_tokens": 123, "completion_tokens": 17, "total_tokens": 140}),
])
def test_mock_usage_matches_wire_protocol(asgi_client, stream, command, expected):
    response = asgi_client.post("/v1/chat/completions", json={
        "model": "mock-model", "stream": stream,
        "messages": [{"role": "user", "content": command}],
    })
    assert response.status_code == 200
    if stream:
        lines = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
        assert lines[-1] == "[DONE]"
        events = [json.loads(line) for line in lines[:-1]]
        assert events[-1] == {"choices": [], "usage": expected}
        reason = events[-2]["choices"][0]["finish_reason"]
    else:
        assert response.json()["usage"] == expected
        reason = response.json()["choices"][0]["finish_reason"]
    assert reason == ("length" if command.startswith("test9") else "stop")


def test_mock_abrupt_eof_has_no_terminal_or_fabricated_usage(asgi_client):
    response = asgi_client.post("/v1/chat/completions", json={
        "model": "mock-model", "stream": True,
        "messages": [{"role": "user", "content": "test10"}],
    })
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert "".join(event["choices"][0]["delta"]["content"] for event in events) == "test10 部分输出。"
    assert all(event["choices"][0]["finish_reason"] is None for event in events)
    assert all("usage" not in event for event in events)
    assert "[DONE]" not in response.text


@pytest.mark.parametrize("scenario,history,missing", [
    ("test_after_compact", [], "MOCK_COMPACT_MEMORY"),
    ("test_compact_summary", [], "detailed summary"),
    ("test_skill_context", [], "MOCK_SKILL_BODY"),
    ("test_skill_isolation", [{"role": "system", "content": "MOCK_SKILL_BODY"}], "unexpected"),
    ("test_reasoning_replay", [{"role": "assistant", "content": "MOCK_REASONING_STEP_1 MOCK_REASONING_STEP_2"}], "reasoning_content"),
    ("test_review_context", [], "Review target:"),
    ("test_refer_context", [], "Explicit /refer context"),
    ("test_prune_summary", [], "structured ChatTree branch packets"),
])
def test_mock_context_validation_rejects_missing_or_misplaced_data(asgi_client, scenario, history, missing):
    response = asgi_client.post("/v1/chat/completions", json={
        "model": "mock-model", "stream": True,
        "messages": [*history, {"role": "user", "content": scenario}],
    })
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "mock_verify_failed"
    assert missing in response.json()["error"]["message"]


def test_context_validation_cannot_be_satisfied_by_user_echo():
    check = VerifyContext("system", "MOCK_SKILL_BODY")
    assert verify_segments([check], [{"role": "user", "content": "MOCK_SKILL_BODY"}])
    assert verify_segments([check], [{"role": "system", "content": "MOCK_SKILL_BODY"}]) is None


def test_chat_completions_stream_sse_format(asgi_client):
    with asgi_client.stream(
        "POST",
        "/v1/chat/completions",
        json={
            "model": "mock-model",
            "messages": [{"role": "user", "content": "test2"}],
            "stream": True,
        },
    ) as response:
        assert response.status_code == 200
        lines = [line for line in response.iter_lines() if line]
    sse = [line for line in lines if line.startswith("data: ")]
    assert sse[-1] == "data: [DONE]"
    events = [json.loads(line[6:]) for line in sse[:-1]]
    delta_events = [event for event in events if event.get("choices")]
    deltas = [event["choices"][0]["delta"] for event in delta_events]
    assert any("reasoning_content" in delta for delta in deltas)
    assert any("content" in delta for delta in deltas)
    assert delta_events[-1]["choices"][0]["finish_reason"] == "stop"


def test_chat_completions_429_fail_first(asgi_client):
    first = asgi_client.post(
        "/v1/chat/completions",
        json={
            "model": "mock-model",
            "messages": [{"role": "user", "content": "test6"}],
            "stream": True,
        },
    )
    assert first.status_code == 429
    second = asgi_client.post(
        "/v1/chat/completions",
        json={
            "model": "mock-model",
            "messages": [{"role": "user", "content": "test6"}],
            "stream": True,
        },
    )
    assert second.status_code == 200


def test_chat_completions_verify_failure(asgi_client):
    response = asgi_client.post(
        "/v1/chat/completions",
        json={
            "model": "mock-model",
            "messages": [
                {"role": "user", "content": "test4"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "call_0"}]},
                {"role": "tool", "content": "wrong result"},
            ],
            "stream": True,
        },
    )
    assert response.status_code == 400
    assert "path" in response.json()["error"]["message"]


# ── 真实 HTTP 端到端（uvicorn 线程 + OpenAICompatibleProvider）──────────


def _route() -> ModelRoute:
    return ModelRoute(
        route_id="mock:model",
        provider_id="mock",
        model_id="mock-model",
        protocol="openai_chat_completions",
        endpoint="/chat/completions",
        reasoning_profile={
            "name": "none",
            "carrier": "none",
            "history_policy": "drop",
            "strict": False,
        },
    )


def _provider_config(base_url: str, extra: dict | None = None) -> dict:
    config = {
        "api_key": "mock",
        "base_url": base_url,
        "model_transport": {
            **DEFAULT_MODEL_TRANSPORT,
            "first_event_timeout_seconds": 5.0,
            "stream_idle_timeout_seconds": 5.0,
            "retry_base_delay_seconds": 0.0,
            "retry_max_delay_seconds": 0.0,
            "retry_jitter_fraction": 0.0,
            "max_stream_retries": 1,
        },
    }
    if extra:
        config.update(extra)
    return config


def _stream_chunks(provider, text: str, **kwargs):
    messages = [Message({"id": "m1", "role": Role.USER, "content": text, "timestamp": 1})]
    return provider.generate_response_stream("mock-model", messages, **kwargs)


async def _collect(agen):
    return [dict(chunk) async for chunk in agen]


def _run(coro):
    return asyncio.run(coro)


def _content_of(chunks) -> str:
    return "".join(
        c.get("text") or ""
        for c in chunks
        if c.get("event_type") in {"content_delta", "process_content_delta"}
    )


def _complete_of(chunks):
    return [c for c in chunks if c["status"] == StreamStatus.COMPLETE]


def test_provider_test1_plain_content(mock_server):
    base_url, _state = mock_server
    provider = OpenAICompatibleProvider(_provider_config(base_url), _route())
    chunks = _run(_collect(_stream_chunks(provider, "test1")))
    assert _content_of(chunks) == "这是 test1 的固定回答。"
    assert not any(c.get("event_type") == "reasoning_delta" for c in chunks)
    complete = _complete_of(chunks)
    assert complete and complete[0]["metadata"]["finish_reason"] == "stop"


def test_provider_test2_reasoning_and_content(mock_server):
    base_url, _state = mock_server
    provider = OpenAICompatibleProvider(_provider_config(base_url), _route())
    chunks = _run(_collect(_stream_chunks(provider, "test2")))
    reasoning = "".join(
        c.get("text") or ""
        for c in chunks
        if c.get("event_type") == "reasoning_delta"
    )
    assert "思考" in reasoning
    assert _content_of(chunks) == "这是 test2 的回答。"
    complete = _complete_of(chunks)
    assert complete and complete[0]["metadata"]["finish_reason"] == "stop"


def test_provider_test3_tool_calls_merged(mock_server):
    base_url, _state = mock_server
    provider = OpenAICompatibleProvider(_provider_config(base_url), _route())
    chunks = _run(_collect(_stream_chunks(provider, "test3")))
    tool_chunks = [c for c in chunks if c.get("tool_calls")]
    assert tool_chunks
    calls = tool_chunks[-1]["tool_calls"]
    assert calls[0]["function"]["name"] == "read"
    # 参数被拆成两段增量，provider 必须合并回完整 JSON
    assert json.loads(calls[0]["function"]["arguments"]) == {"path": "hello.txt"}
    complete = _complete_of(chunks)
    assert complete and complete[0]["metadata"]["finish_reason"] == "tool_calls"


def test_provider_parallel_tool_calls_are_merged_into_one_response(mock_server):
    base_url, _state = mock_server
    provider = OpenAICompatibleProvider(_provider_config(base_url), _route())
    chunks = _run(_collect(_stream_chunks(provider, "test_parallel_tool_calls")))

    tool_chunks = [chunk for chunk in chunks if chunk.get("tool_calls")]
    assert tool_chunks
    calls = tool_chunks[-1]["tool_calls"]
    assert [call["function"]["name"] for call in calls] == ["read", "read"]
    assert [json.loads(call["function"]["arguments"]) for call in calls] == [
        {"path": "hello.txt"},
        {"path": "world.txt"},
    ]
    complete = _complete_of(chunks)
    assert complete and complete[0]["metadata"]["finish_reason"] == "tool_calls"


def test_provider_test6_retry_after_429(mock_server):
    base_url, state = mock_server
    provider = OpenAICompatibleProvider(_provider_config(base_url), _route())
    chunks = _run(_collect(_stream_chunks(provider, "test6")))
    assert _content_of(chunks) == "test6 重试后成功。"
    complete = _complete_of(chunks)
    assert complete and complete[0]["metadata"]["finish_reason"] == "stop"
    assert state.stream_request_count == 2  # 首次 429 + 重试成功


def test_provider_test9_finish_length(mock_server):
    base_url, _state = mock_server
    provider = OpenAICompatibleProvider(_provider_config(base_url), _route())
    chunks = _run(_collect(_stream_chunks(provider, "test9")))
    complete = _complete_of(chunks)
    assert complete and complete[0]["metadata"]["finish_reason"] == "length"


def test_provider_test10_abort_mid_stream(mock_server):
    base_url, _state = mock_server
    provider = OpenAICompatibleProvider(_provider_config(base_url), _route())
    chunks = _run(_collect(_stream_chunks(provider, "test10")))
    assert _content_of(chunks) == "test10 部分输出。"
    complete = _complete_of(chunks)
    assert complete and complete[0]["metadata"]["finish_reason"] == "unknown"


def test_provider_test11_malformed_sse_tolerated(mock_server):
    base_url, _state = mock_server
    provider = OpenAICompatibleProvider(_provider_config(base_url), _route())
    chunks = _run(_collect(_stream_chunks(provider, "test11")))
    assert _content_of(chunks) == "test11 正常内容。"
    complete = _complete_of(chunks)
    assert complete and complete[0]["metadata"]["finish_reason"] == "stop"


def test_provider_test12_usage_fallback(mock_server):
    base_url, state = mock_server
    state.config["include_usage"] = False
    provider = OpenAICompatibleProvider(_provider_config(base_url), _route())
    chunks = _run(_collect(_stream_chunks(provider, "test12")))
    complete = _complete_of(chunks)
    assert complete
    assert complete[0].get("usage_info") is not None  # 未收到 usage 时回退估算
    assert complete[0]["tokens_used"] > 0


def test_provider_test8_idle_timeout(mock_server):
    base_url, _state = mock_server
    transport = {
        **DEFAULT_MODEL_TRANSPORT,
        "first_event_timeout_seconds": 0.8,
        "stream_idle_timeout_seconds": 0.8,
        "retry_base_delay_seconds": 0.0,
        "retry_max_delay_seconds": 0.0,
        "retry_jitter_fraction": 0.0,
        "max_stream_retries": 1,
    }
    provider = OpenAICompatibleProvider(
        _provider_config(base_url, {"model_transport": transport}), _route()
    )
    chunks = _run(_collect(_stream_chunks(provider, "test8")))
    errors = [c for c in chunks if c["status"] == StreamStatus.ERROR]
    assert errors and "idle" in (errors[0].get("error") or "")


def test_provider_test7_first_event_timeout(mock_server):
    base_url, _state = mock_server
    transport = {
        **DEFAULT_MODEL_TRANSPORT,
        "first_event_timeout_seconds": 0.6,
        "stream_idle_timeout_seconds": 0.6,
        "retry_base_delay_seconds": 0.0,
        "retry_max_delay_seconds": 0.0,
        "retry_jitter_fraction": 0.0,
        "max_stream_retries": 1,
    }
    provider = OpenAICompatibleProvider(
        _provider_config(base_url, {"model_transport": transport}), _route()
    )
    chunks = _run(_collect(_stream_chunks(provider, "test7")))
    errors = [c for c in chunks if c["status"] == StreamStatus.ERROR]
    assert errors and "timed out" in (errors[0].get("error") or "")


def test_provider_rate_limited_stream(mock_server):
    base_url, _state = mock_server
    provider = OpenAICompatibleProvider(_provider_config(base_url), _route())
    started = time.time()
    chunks = _run(_collect(_stream_chunks(provider, "test1 rate=20")))
    elapsed = time.time() - started
    assert _content_of(chunks) == "这是 test1 的固定回答。"
    assert elapsed >= 1.0  # 15 字符按 8 字符/块拆 2 块，rate=20 → 至少 2*0.4s


# ── ChatManager 全链路（真实 read 工具执行 + 结果回传校验）─────────────

@pytest.fixture()
def mock_config(mock_server):
    """把 cfg.data 指向 mock 提供商，测试后恢复。"""
    base_url, state = mock_server
    previous = cfg.data
    cfg.data = {
        "provider": {
            "mock": {
                "name": "Mock",
                "base_url": base_url,
                "api_key": "mock",
                "models": ["mock-model"],
                "enabled": True,
            },
        },
        "default_provider": "mock",
        "default_model": "mock-model",
        "default_reasoning_effort": None,
        "default_thinking_enabled": None,
        "context_window": None,
        "model_transport": {
            **DEFAULT_MODEL_TRANSPORT,
            "connect_timeout_seconds": 2.0,
            # test_parallel_tool_calls 在第二轮会静默等待五秒再发送最终回复，
            # 这里必须保留略高的传输预算，避免测试夹具把合法等待误判为断流。
            "first_event_timeout_seconds": 7.0,
            "stream_idle_timeout_seconds": 7.0,
            "retry_base_delay_seconds": 0.0,
            "retry_max_delay_seconds": 0.0,
            "retry_jitter_fraction": 0.0,
            "max_stream_retries": 1,
        },
        "dev_environment": {},
        "projects": {},
        "memory": {"enabled": True},
    }
    yield base_url, state
    cfg.data = previous


def _make_chat_manager(
    tmp_path: Path,
    *,
    create_files: bool = True,
    shell_enabled: bool = False,
    shell_initial_wait_seconds: float = 1.0,
) -> ChatManager:
    if create_files:
        (tmp_path / "hello.txt").write_text("MOCK_FILE_SENTINEL_HELLO\n", encoding="utf-8")
        (tmp_path / "world.txt").write_text("MOCK_FILE_SENTINEL_WORLD\n", encoding="utf-8")
    tools = {
        "enabled": True,
        "web_search": {"enabled": False},
        "code": {"enabled": True},
        "command": {"enabled": False},
    }
    if shell_enabled:
        tools["code"] = {
            "enabled": True,
            "shell_initial_wait_seconds": shell_initial_wait_seconds,
        }
        tools["command"] = {"enabled": True}
    tool_manager = ToolManager({"tools": tools})
    persistence = SQLitePersistence(tmp_path / "sqlite")
    persistence.initialize()
    repository = ChatRepository(persistence)
    run_manager = RunManager(repository=SQLiteRunRepository(persistence))
    manager = ChatManager(
        model_manager=ModelManager(),
        storage=ChatStorage(str(tmp_path / "conversations")),
        prompts=PromptStorage(str(tmp_path / "prompts")),
        tool_manager=tool_manager,
        chat_repository=repository,
        run_manager=run_manager,
    )
    if shell_enabled:
        tool_manager.command_executor = CommandExecutor(run_manager)

    return manager


def _register_agent_runtime(
    manager: ChatManager,
    agents: list[AgentDefinition],
) -> tuple[RunManager, SubagentExecutor, WorkflowManager]:
    run_manager = manager.run_manager
    registry = CapabilityRegistry()
    registry.add_agents(agents)
    subagent_executor = SubagentExecutor(
        chat_manager=manager,
        run_manager=run_manager,
        capability_registry=registry,
        run_start_coordinator=RunStartCoordinator(run_manager),
    )
    workflow_manager = WorkflowManager(
        run_manager=run_manager,
        subagent_executor=subagent_executor,
    )
    agent_runtime = AgentRuntime(
        run_manager=run_manager,
        mailbox=AgentMailbox(),
        subagent_executor=subagent_executor,
        workflow_manager=workflow_manager,
        capability_registry=registry,
    )
    workflow_manager.agent_runtime = agent_runtime
    register_agent_management_tools(
        manager.tool_manager,
        agent_runtime=agent_runtime,
    )
    return run_manager, subagent_executor, workflow_manager


def _create_conversation(manager: ChatManager, tmp_path: Path, title: str):
    return manager.create_conversation(
        title,
        workspace={"cwd": str(tmp_path), "workspace_roots": [str(tmp_path)]},
    )


def _tool_results_in(state) -> list[str]:
    results = []
    for request in state.requests:
        for message in request.get("messages") or []:
            if isinstance(message, dict) and message.get("role") == "tool":
                results.append(str(message.get("content") or ""))
    return results


def test_chat_manager_tool_execution_round_trip(tmp_path, mock_config):
    base_url, state = mock_config
    manager = _make_chat_manager(tmp_path)
    conversation = _create_conversation(manager, tmp_path, "mock e2e tool")

    chunks = asyncio.run(_collect(stream_run(manager,
        conversation.metadata["id"],
        "test3",
        model_id="mock-model",
        provider_id="mock",
        parent_node_id=conversation.current_node_id,
    )))

    content = _content_of(chunks)
    assert "test3 read 工具执行完成。" in content
    # 真实 read 工具执行，文件内容回传给下一轮请求
    assert any("MOCK_FILE_SENTINEL_HELLO" in result for result in _tool_results_in(state))


def test_chat_manager_parallel_tool_calls_round_trip(tmp_path, mock_config):
    _base_url, state = mock_config
    manager = _make_chat_manager(tmp_path)
    conversation = _create_conversation(manager, tmp_path, "mock e2e parallel tools")

    chunks = asyncio.run(_collect(stream_run(manager,
        conversation.metadata["id"],
        "test_parallel_tool_calls",
        model_id="mock-model",
        provider_id="mock",
        parent_node_id=conversation.current_node_id,
    )))

    assert "test_parallel_tool_calls 两个并行读取请求均已返回。" in _content_of(chunks)
    tool_results = _tool_results_in(state)
    assert any("MOCK_FILE_SENTINEL_HELLO" in result for result in tool_results)
    assert any("MOCK_FILE_SENTINEL_WORLD" in result for result in tool_results)
    continuation_requests = [
        request
        for request in state.requests
        if any(
            isinstance(message, dict) and message.get("role") == "tool"
            for message in request.get("messages") or []
        )
    ]
    assert len(continuation_requests) == 1
    tool_messages = [
        message
        for message in continuation_requests[0]["messages"]
        if isinstance(message, dict) and message.get("role") == "tool"
    ]
    assert len(tool_messages) == 2


def test_parallel_tool_calls_do_not_require_workspace_fixture_files(tmp_path, mock_config):
    _base_url, state = mock_config
    manager = _make_chat_manager(tmp_path, create_files=False)
    conversation = _create_conversation(manager, tmp_path, "mock e2e parallel tools without fixtures")

    started = time.perf_counter()
    chunks = asyncio.run(_collect(stream_run(manager,
        conversation.metadata["id"],
        "test_parallel_tool_calls pause=5",
        model_id="mock-model",
        provider_id="mock",
        parent_node_id=conversation.current_node_id,
    )))

    assert time.perf_counter() - started >= 4.5
    assert "test_parallel_tool_calls 两个并行读取请求均已返回。" in _content_of(chunks)
    continuation_requests = [
        request
        for request in state.requests
        if any(
            isinstance(message, dict) and message.get("role") == "tool"
            for message in request.get("messages") or []
        )
    ]
    assert len(continuation_requests) == 1
    assert sum(
        isinstance(message, dict) and message.get("role") == "tool"
        for message in continuation_requests[0]["messages"]
    ) == 2


def test_chat_manager_tool_result_verified(tmp_path, mock_config):
    base_url, state = mock_config
    manager = _make_chat_manager(tmp_path)
    conversation = _create_conversation(manager, tmp_path, "mock e2e verify")

    chunks = asyncio.run(_collect(stream_run(manager,
        conversation.metadata["id"],
        "test4 verify=MOCK_FILE_SENTINEL_HELLO",
        model_id="mock-model",
        provider_id="mock",
        parent_node_id=conversation.current_node_id,
    )))

    content = _content_of(chunks)
    assert "test4 工具结果校验通过。" in content
    assert any("MOCK_FILE_SENTINEL_HELLO" in result for result in _tool_results_in(state))


@pytest.mark.parametrize(
    ("scenario", "expected_exit_code", "expected_output"),
    [
        ("test_command_success", 0, "MOCK_COMMAND_OK"),
        ("test_command_nonzero", 7, "MOCK_COMMAND_NONZERO"),
        ("test_command_stream", 0, "MOCK_STREAM_3"),
        ("test_command_quoting", 0, "MOCK_PWSH_QUOTES_OK"),
        ("test_command_invalid_quote", 1, "UNCLOSED"),
    ],
)
def test_mock_provider_command_preserves_v3_result_projection(
    tmp_path,
    mock_config,
    scenario,
    expected_exit_code,
    expected_output,
):
    _base_url, state = mock_config
    manager = _make_chat_manager(
        tmp_path,
        shell_enabled=True,
        shell_initial_wait_seconds=30.0,
    )
    try:
        conversation = _create_conversation(manager, tmp_path, scenario)
        chunks = asyncio.run(_collect(stream_run(manager,
            conversation.metadata["id"],
            scenario,
            model_id="mock-model",
            provider_id="mock",
            parent_node_id=conversation.current_node_id,
        )))

        assert scenario in _content_of(chunks)
        assert any(expected_output in result for result in _tool_results_in(state))
        public_results = [
            json.loads(result)
            for result in _tool_results_in(state)
            if expected_output in result
        ]
        assert public_results
        assert all(set(result) <= {
            "status",
            "exit_code",
            "stdout",
            "stderr",
            "duration_seconds",
            "error",
            "task_outcome",
        } for result in public_results)
        assert all(result["status"] == (
            "completed" if expected_exit_code == 0 else "failed"
        ) for result in public_results)
        command_runs = [
            run
            for run in manager.tool_manager.command_executor.run_manager.list_runs()
            if run["kind"] == RunKind.COMMAND.value
        ]
        assert len(command_runs) == 1
        command_run = command_runs[0]
        snapshot = manager.tool_manager.command_executor.snapshot(command_run["run_id"])
        assert snapshot is not None
        assert snapshot["exit_code"] == expected_exit_code
        assert expected_output in (snapshot.get("stdout", "") + snapshot.get("stderr", ""))
        timeline = manager.tool_manager.command_executor.run_manager.timeline_snapshot(
            command_run["run_id"]
        )
        assert timeline["state"]["run_result"]["data"]["exit_code"] == expected_exit_code
        events = manager.tool_manager.command_executor.run_manager.read_records(
            command_run["run_id"]
        )
        event_types = [event["record_type"] for event in events]
        assert events[0]["context"]["shell_id"] == "pwsh"
        assert events[0]["context"]["shell"] == manager.tool_manager.command_executor.shell_profile.executable
        assert event_types.index("command_started") < event_types.index(
            "command_output_committed"
        )
        assert event_types.index("command_output_committed") < event_types.index(
            "run_result"
        )
        assert events[-1]["record_type"] == "run_finished"
        assert events[-1]["status"] == (
            "completed" if expected_exit_code == 0 else "failed"
        )
        if scenario == "test_command_stream":
            output = "".join(
                event["content"]["inline"]
                for event in events
                if event["record_type"] == "command_output_committed"
            )
            assert all(f"MOCK_STREAM_{index}" in output for index in range(1, 4))

        restarted_run_manager = RunManager(
            repository=SQLiteRunRepository(manager.chat_repository.persistence),
            journal=RunJournal(tmp_path / "restart-command-journal"),
        )
        restarted_snapshot = CommandExecutor(restarted_run_manager).snapshot(
            command_run["run_id"]
        )
        assert restarted_snapshot == snapshot
    finally:
        asyncio.run(manager.tool_manager.command_executor.close(timeout=5))


def test_mock_provider_command_wait_10_runs_to_terminal_result(tmp_path, mock_config):
    _base_url, state = mock_config
    manager = _make_chat_manager(tmp_path, shell_enabled=True)
    try:
        conversation = _create_conversation(manager, tmp_path, "mock command wait 10")
        started = time.perf_counter()
        chunks = asyncio.run(_collect(stream_run(manager,
            conversation.metadata["id"],
            "test_command_wait_10",
            model_id="mock-model",
            provider_id="mock",
            parent_node_id=conversation.current_node_id,
        )))
        elapsed = time.perf_counter() - started

        assert "test_command_wait_10 命令已等待并完成。" in _content_of(chunks)
        assert elapsed >= 9.5
        assert any(
            "MOCK_COMMAND_WAIT_10" in result
            for result in _tool_results_in(state)
        )
        command_runs = [
            run
            for run in manager.tool_manager.command_executor.run_manager.list_runs()
            if run["kind"] == RunKind.COMMAND.value
        ]
        assert len(command_runs) == 1
        snapshot = manager.tool_manager.command_executor.snapshot(command_runs[0]["run_id"])
        assert snapshot is not None
        assert snapshot["exit_code"] == 0
        assert "MOCK_COMMAND_WAIT_10" in snapshot["stdout"]
    finally:
        asyncio.run(manager.tool_manager.command_executor.close(timeout=5))


@pytest.mark.parametrize(
    ("keyword", "expected_status", "phase_name"),
    [
        ("test_workflow_success", "completed", "invoke_mock_agent"),
        (
            "test_workflow_provider_failure",
            "failed",
            "invoke_failing_mock_agent",
        ),
        ("test_workflow_cancel", "cancelled", "wait_for_mock_agent"),
    ],
)
def test_mock_provider_workflow_keyword_uses_chat_tool_entrypoint(
    tmp_path,
    mock_config,
    keyword,
    expected_status,
    phase_name,
):
    _base_url, state = mock_config
    manager = _make_chat_manager(tmp_path)
    run_manager, _subagent_executor, workflow_manager = _register_agent_runtime(manager, [AgentDefinition(
        name="workflow-worker",
        system_prompt="Execute the deterministic mock task.",
        tools=[],
        permission_mode="auto_approve",
    )])
    notification_service = TaskNotificationService(manager.chat_repository.persistence)
    run_manager.add_finish_listener(notification_service.create_from_finished_run)
    conversation = _create_conversation(manager, tmp_path, keyword)
    request_keyword = (
        keyword
        if keyword == "test_workflow_cancel"
        else f"{keyword} sleep=0.01"
    )

    async def run_keyword():
        chunks = await _collect(stream_run(manager,
            conversation.metadata["id"],
            request_keyword,
            model_id="mock-model",
            provider_id="mock",
            parent_node_id=conversation.current_node_id,
        ))
        chat_run = next(
            run
            for run in run_manager.list_runs(conversation.metadata["id"])
            if run["kind"] == RunKind.CHAT.value
        )
        workflow_runs = [
            run
            for run in run_manager.list_runs(conversation.metadata["id"])
            if run["kind"] == RunKind.WORKFLOW.value
            and run.get("created_by_run_id") == chat_run["run_id"]
        ]
        assert len(workflow_runs) == 1
        workflow_run = workflow_runs[0]
        if keyword == "test_workflow_cancel":
            for _ in range(100):
                if any(
                    message.get("role") == "user"
                    and message.get("content") == "test_sleep sleep=30"
                    for request in state.requests
                    for message in request.get("messages") or []
                ):
                    break
                await asyncio.sleep(0.02)
            else:
                raise AssertionError("workflow child did not reach the mock provider")
            assert await workflow_manager.stop(workflow_run["run_id"])
        result = await run_manager.wait_for_terminal_result(
            workflow_run["run_id"],
            timeout=10,
        )
        return chunks, workflow_run, result

    chunks, workflow_run, result = asyncio.run(run_keyword())
    assert f"{keyword} 已启动 workflow" in _content_of(chunks)
    assert result["status"] == expected_status
    workflow_records = run_manager.read_records(workflow_run["run_id"], 0)
    workflow_record_types = [record["record_type"] for record in workflow_records]
    phase_records = [
        record
        for record in workflow_records
        if record["record_type"] == "workflow_phase"
    ]
    child_runs = [
        run
        for run in run_manager.list_runs(conversation.metadata["id"])
        if run.get("created_by_run_id") == workflow_run["run_id"]
    ]
    assert child_runs
    assert {run["kind"] for run in child_runs} == {RunKind.WORKFLOW_STEP.value}
    assert phase_records[0]["state"] == "started"
    assert phase_records[0]["name"] == phase_name
    if expected_status == RunStatus.CANCELLED.value:
        assert len(phase_records) == 1
    else:
        assert phase_records[-1]["state"] == "finished"
        assert phase_records[-1]["name"] == phase_name
    assert workflow_record_types.count("child_run_started") == len(child_runs)
    assert workflow_records[-1]["record_type"] == "run_finished"
    assert workflow_records[-1]["status"] == expected_status
    if expected_status == RunStatus.COMPLETED.value:
        assert workflow_record_types[-2:] == ["run_result", "run_finished"]
        assert workflow_record_types.index("workflow_log") < workflow_record_types.index(
            "workflow_phase"
        )
        workflow_result = workflow_records[-2]
        assert workflow_result["data"] == {"child_content": "test_sleep 等待完成。"}
    else:
        assert "run_result" not in workflow_record_types
    for child in child_runs:
        child_records = run_manager.read_records(child["run_id"], 0)
        assert child_records[0]["record_type"] == "run_opened"
        assert child_records[1]["record_type"] == "message_committed"
        assert child_records[1]["role"] == "user"
        assert child_records[-1]["record_type"] == "run_finished"

    notifications = notification_service.list(conversation.metadata["id"])
    assert [notification["source_run_id"] for notification in notifications] == [
        workflow_run["run_id"]
    ]
    assert notifications[0]["source_run_kind"] == RunKind.WORKFLOW.value

    restarted = RunManager(
        repository=SQLiteRunRepository(manager.chat_repository.persistence),
        journal=RunJournal(tmp_path / "restart-journal"),
    )
    assert restarted.read_records(workflow_run["run_id"], 0) == workflow_records
    assert {
        restarted.get_run(child["run_id"])["kind"]
        for child in child_runs
    } == {RunKind.WORKFLOW_STEP.value}
    for child in child_runs:
        assert restarted.read_records(child["run_id"], 0) == run_manager.read_records(
            child["run_id"], 0
        )
    timeline = run_manager.timeline_snapshot(workflow_run["run_id"])
    assert timeline is not None
    assert timeline["state"]["workflow_phases"][0] == {
        "state": "started",
        "name": phase_name,
    }
    assert any(
        message.get("role") == "user" and message.get("content") == request_keyword
        for request in state.requests
        for message in request.get("messages") or []
    )


def test_mock_provider_wait_agent_uses_compact_tool_result_contract(tmp_path, mock_config):
    _base_url, state = mock_config
    manager = _make_chat_manager(tmp_path)
    run_manager, subagent_executor, workflow_manager = _register_agent_runtime(manager, [AgentDefinition(
        name="explorer",
        system_prompt="Execute the deterministic mock task.",
        tools=[],
        permission_mode="auto_approve",
    )])
    conversation = _create_conversation(manager, tmp_path, "mock wait agent contract")
    keyword = "test_wait_agent sleep=0.01 wait=2"

    async def run_keyword():
        coordinator = RunStartCoordinator(run_manager)
        request = Request({
            "type": "http",
            "method": "POST",
            "path": f"/api/v1/conversations/{conversation.metadata['id']}/messages/runs",
            "headers": [],
            "query_string": b"",
            "server": ("test", 80),
            "client": ("test", 123),
            "scheme": "http",
            "root_path": "",
            "http_version": "1.1",
            "state": {"request_id": "mock-wait-agent-contract"},
        })
        response = await messages_route.start_message_run(
            conversation_id=conversation.metadata["id"],
            body=SendMessageRequest(
                content=keyword,
                parent_node_id=conversation.current_node_id,
                provider_id="mock",
                model_id="mock-model",
                tool_permission_mode="auto_approve",
            ),
            http_request=request,
            idempotency_key="mock-wait-agent-contract",
            chat_manager=manager,
            run_manager=run_manager,
            coordinator=coordinator,
            subagent_executor=subagent_executor,
            workflow_manager=workflow_manager,
        )
        started = json.loads(response.body)
        producer = coordinator.producer_registry.task_for(started["run_id"])
        assert producer is not None
        await producer
        return started

    started = asyncio.run(run_keyword())
    parent_run = run_manager.get_run(started["run_id"])
    assert parent_run is not None
    assert parent_run["status"] == "completed"

    parent_requests = [
        request
        for request in state.requests
        if any(
            message.get("role") == "user" and message.get("content") == keyword
            for message in request.get("messages") or []
        )
    ]
    assert len(parent_requests) == 3
    final_tool_results = [
        message["content"]
        for message in parent_requests[-1]["messages"]
        if message.get("role") == "tool"
    ]
    assert len(final_tool_results) == 2
    spawn_result = json.loads(final_tool_results[0])
    assert list(spawn_result) == ["run_id"]
    child_run_id = spawn_result["run_id"]
    assert final_tool_results[0] == json.dumps(
        {"run_id": child_run_id},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    assert json.loads(final_tool_results[1]) == {
        "runs": [{
            "run_id": child_run_id,
            "status": "completed",
            "content": "test_sleep 等待完成。",
        }],
    }

    parent_records = run_manager.read_records(started["run_id"])
    result_events = [
        event for event in parent_records
        if event.get("record_type") == "tool_result_committed"
    ]
    assert len(result_events) == 2
    assert [event["ref"] for event in result_events] == [0, 1]
    assert all(event["status"] == "completed" for event in result_events)
    assert all("data" not in event for event in result_events)
    assert "tool_progress" not in {
        event["record_type"] for event in parent_records
    }
    active_journal_names = {
        path.name for path in run_manager.journal.list_run_files()
    }
    assert not any(
        run_id in name
        for run_id in (started["run_id"], child_run_id)
        for name in active_journal_names
    )


def test_child_timeline_run_transcript_is_isolated_from_parent(tmp_path, mock_config):
    _base_url, state = mock_config
    manager = _make_chat_manager(tmp_path)
    conversation = _create_conversation(manager, tmp_path, "mock child timeline")
    conversation_id = conversation.metadata["id"]
    asyncio.run(_collect(stream_run(manager,
        conversation_id,
        "echo:parent transcript sentinel",
        model_id="mock-model",
        provider_id="mock",
        parent_node_id=conversation.current_node_id,
    )))
    anchor_node_id = manager.get_conversation(conversation_id).current_node_id
    assembler = TranscriptAssembler(manager.chat_repository.persistence)
    parent_before = assembler.snapshot(conversation_id, anchor_node_id)
    run_manager, executor, _workflow_manager = _register_agent_runtime(manager, [
        AgentDefinition(
            name="implementer",
            system_prompt="Execute the requested deterministic mock scenario.",
            tools=["read"],
            permission_mode="auto_approve",
        )
    ])

    async def run_child():
        request = Request({
            "type": "http",
            "method": "POST",
            "path": f"/api/v1/conversations/{conversation_id}/messages/runs",
            "headers": [],
            "query_string": b"",
            "server": ("test", 80),
            "client": ("test", 123),
            "scheme": "http",
            "root_path": "",
            "http_version": "1.1",
            "state": {"request_id": "mock-fork-route"},
        })
        response = await messages_route.start_message_run(
            conversation_id=conversation_id,
            body=SendMessageRequest(
                content="/fork test_child_timeline",
                parent_node_id=anchor_node_id,
                provider_id="mock",
                model_id="mock-model",
                tool_permission_mode="auto_approve",
            ),
            http_request=request,
            idempotency_key="mock-fork-route",
            chat_manager=manager,
            run_manager=run_manager,
            coordinator=executor.run_start_coordinator,
            subagent_executor=executor,
            workflow_manager=object(),
        )
        started = json.loads(response.body)
        producer = executor.producer_registry.task_for(started["run_id"])
        assert producer is not None
        await producer
        return started

    started = asyncio.run(run_child())
    child_run_id = started["run_id"]
    child_run = run_manager.get_run(child_run_id)
    assert child_run is not None
    assert started["kind"] == "subagent"
    assert started["anchor_node_id"] == child_run["anchor_node_id"]
    assert started["anchor_node_id"] != anchor_node_id
    assert child_run["status"] == "completed"
    child_requests = [
        request
        for request in state.requests
        if request.get("stream")
        and any(
            message.get("role") == "user"
            and message.get("content") == "test_child_timeline"
            for message in request.get("messages") or []
        )
    ]
    assert child_requests
    assert all(
        message.get("content") != "/fork test_child_timeline"
        for request in child_requests
        for message in request.get("messages") or []
        if message.get("role") == "user"
    )
    child_events = run_manager.read_records(child_run_id, 0)
    child_transcript = assembler.run_snapshot(child_run, child_events)
    event_types = [
        event["record_type"]
        for event in child_events
    ]
    assert event_types[-1] == "run_finished"
    assert "reasoning_delta" not in event_types
    assert event_types.index("tool_execution_started") < event_types.index("tool_result_committed")
    assert event_types.index("tool_result_committed") < event_types.index("run_finished")
    tool_events = [
        event
        for event in child_events
        if event["record_type"]
        in {
            "tool_execution_started",
            "tool_approval",
            "tool_result_committed",
        }
    ]
    tool_event_types = [event["record_type"] for event in tool_events]
    assert tool_event_types.count("tool_execution_started") == 1
    assert tool_event_types.count("tool_result_committed") == 1
    started_event = next(event for event in tool_events if event.get("record_type") == "tool_execution_started")
    result_event = next(event for event in tool_events if event.get("record_type") == "tool_result_committed")
    assert started_event["ref"] == 0
    assert result_event["ref"] == 0

    process = next(
        item for item in child_transcript["items"]
        if item["type"] == "assistant_process"
    )
    assert [block["type"] for block in process["blocks"]] == [
        "reasoning",
        "tool_call",
        "reasoning",
    ]
    assert "test_child_timeline 思考" in process["blocks"][0]["content"]
    tool_blocks = [block for block in process["blocks"] if block["type"] == "tool_call"]
    assert [block["tool_name"] for block in tool_blocks] == ["read"]
    assert [block["status"] for block in tool_blocks] == ["complete"]
    assert "MOCK_FILE_SENTINEL_HELLO" in tool_blocks[0]["result_preview"]
    answer = next(
        item for item in child_transcript["items"]
        if item["type"] == "assistant_answer"
    )
    assert answer["content"] == "test_child_timeline 已验证工具结果并完成。"
    assert child_transcript["scope"] == "run"
    assert child_transcript["node_id"] is None

    restarted_manager = RunManager(
        repository=SQLiteRunRepository(manager.chat_repository.persistence),
        journal=RunJournal(tmp_path / "restart-journal"),
    )
    restarted_run = restarted_manager.get_run(child_run_id)
    assert restarted_run is not None
    restarted_transcript = TranscriptAssembler(
        manager.chat_repository.persistence
    ).run_snapshot(restarted_run, restarted_manager.read_records(child_run_id))
    assert restarted_transcript["items"] == child_transcript["items"]
    assert [item["id"] for item in restarted_transcript["items"]] == [
        item["id"] for item in child_transcript["items"]
    ]

    with manager.chat_repository.persistence.connect() as conn:
        persisted_types = [
            row["record_type"]
            for row in conn.execute(
                "SELECT record_type FROM run_records WHERE run_id = ? ORDER BY record_index",
                (child_run_id,),
            )
        ]
        child_node_bindings = conn.execute(
            "SELECT COUNT(*) AS count FROM node_runs WHERE run_id = ?",
            (child_run_id,),
        ).fetchone()["count"]
    assert persisted_types == event_types
    assert child_node_bindings == 0
    assert any("MOCK_FILE_SENTINEL_HELLO" in result for result in _tool_results_in(state))

    parent_after = assembler.snapshot(conversation_id, anchor_node_id)
    assert [item["id"] for item in parent_after["items"]] == [
        item["id"] for item in parent_before["items"]
    ]
    assert [item["type"] for item in parent_after["items"]] == [
        item["type"] for item in parent_before["items"]
    ]
    assert "MOCK_FILE_SENTINEL_HELLO" not in json.dumps(
        parent_after["items"],
        ensure_ascii=False,
    )


def test_long_reasoning_deltas_do_not_expand_v3_run_journal(tmp_path, mock_config):
    _base_url, _state = mock_config
    manager = _make_chat_manager(tmp_path)
    conversation = _create_conversation(manager, tmp_path, "mock long reasoning")
    run_manager = RunManager(
        repository=SQLiteRunRepository(manager.chat_repository.persistence),
        journal=RunJournal(tmp_path / "journal"),
    )
    registry = CapabilityRegistry()
    registry.add_agents([AgentDefinition(
        name="reasoning-agent",
        system_prompt="Run the deterministic mock scenario.",
        tools=[],
        permission_mode="auto_approve",
    )])
    executor = SubagentExecutor(
        chat_manager=manager,
        run_manager=run_manager,
        capability_registry=registry,
    )

    async def scenario():
        run = await executor.start(
            conversation_id=conversation.metadata["id"],
            agent_name="reasoning-agent",
            input_data="test_long_reasoning pause=1",
            parent_node_id=conversation.current_node_id,
            provider_id="mock",
            model_id="mock-model",
            permission_mode="auto_approve",
            workspace=conversation.metadata["workspace"],
        )
        producer = executor.producer_registry.task_for(run["run_id"])
        assert producer is not None
        for _ in range(100):
            if any(
                event.get("event_type") == "reasoning_delta"
                for event in run_manager.read_events(run["run_id"], 0)
            ):
                break
            await asyncio.sleep(0.01)
        path = run_manager.journal.list_run_files()[0]
        raw = path.read_bytes()
        assert len(raw) < 8192
        rows = [
            json.loads(line)
            for line in raw.decode("utf-8").splitlines()
        ]
        run_id_bytes = run["run_id"].encode()
        assert run_id_bytes not in raw
        assert rows[0][0:2] == [0, "run_opened"]
        assert rows[0][2]["kind"] == "subagent"
        assert rows[1][1] == "message_committed"
        assert rows[1][2]["content"] == {"inline": "test_long_reasoning pause=1"}
        assert all(row[1] != "reasoning_delta" for row in rows)
        await producer

    asyncio.run(scenario())


def test_chat_manager_tool_verify_default_without_file(tmp_path, mock_config):
    """复现真实场景：workspace 无 hello.txt 时，test4 默认校验 read 结果结构（path 键）
    仍应通过，不返回 400。"""
    base_url, state = mock_config
    manager = _make_chat_manager(tmp_path, create_files=False)
    conversation = _create_conversation(manager, tmp_path, "mock e2e verify no file")

    chunks = asyncio.run(_collect(stream_run(manager,
        conversation.metadata["id"],
        "test4",
        model_id="mock-model",
        provider_id="mock",
        parent_node_id=conversation.current_node_id,
    )))

    content = _content_of(chunks)
    assert "test4 工具结果校验通过。" in content
    # read 对不存在的文件返回含 path 键的错误 JSON，结果仍回传
    assert any('"path"' in result for result in _tool_results_in(state))


# ── shell 工具：长时间运行的自动后台化默认值 + 模型参数不可修改 ─────────

class _FakeRunManager:
    async def update_cancellation_parent(self, run_id, parent):
        pass

    async def update_metadata(self, run_id, metadata):
        pass


class _FakeCommandExecutor:
    """模拟 managed shell：命令长时间运行，wait 必然超时。"""

    def __init__(self):
        self.wait_timeouts: list[float] = []

    async def start(self, **kwargs):
        return {"run_id": "run-1"}

    async def wait(self, run_id, timeout=None):
        self.wait_timeouts.append(timeout)
        raise asyncio.TimeoutError

    @property
    def run_manager(self):
        return _FakeRunManager()


def _run_shell_tool(tmp_path, config, **kwargs) -> tuple[str, _FakeCommandExecutor]:
    tool = RunCommandTool(config)
    executor = _FakeCommandExecutor()
    result = asyncio.run(tool.execute(
        command="python -c 'import time; time.sleep(5)'",
        _runtime_context={"command_executor": executor},
        **kwargs,
    ))
    return result, executor


def test_shell_tool_default_background_timeout(tmp_path):
    """shell 工具自动后台化默认阈值：命令在 shell_initial_wait_seconds 内未完成
    则自动后台化，不无限阻塞。"""
    assert CodeToolConfig.from_dict({}).shell_initial_wait_seconds == 900.0
    config = CodeToolConfig.from_dict({
        "workspace_roots": [str(tmp_path)],
        "shell_initial_wait_seconds": 1.0,
    })
    result, executor = _run_shell_tool(tmp_path, config)
    assert json.loads(result) == {"command_run_id": "run-1"}
    # wait 使用配置的默认阈值（非模型参数）
    assert executor.wait_timeouts == [1.0]


def test_shell_tool_model_timeout_ignored(tmp_path):
    """模型传入 timeout 参数不能修改 shell 工具的自动后台化阈值：
    schema 无 timeout 字段，参数被忽略，仍按配置阈值后台化。"""
    config = CodeToolConfig.from_dict({
        "workspace_roots": [str(tmp_path)],
        "shell_initial_wait_seconds": 1.0,
    })
    result, executor = _run_shell_tool(
        tmp_path,
        config,
        timeout_seconds=0.01,
        timeout=0.01,
    )
    assert json.loads(result) == {"command_run_id": "run-1"}
    # 模型传入的 timeout 被忽略：wait 仍收到配置阈值 1.0，而不是 0.01
    assert executor.wait_timeouts == [1.0]


def test_chat_manager_shell_long_running_background(tmp_path, mock_config):
    """全链路：mock 发 shell 长时间运行命令，ChatManager 经真实 CommandExecutor
    执行，超过默认后台化阈值后自动后台化，结果回传。"""
    base_url, state = mock_config
    manager = _make_chat_manager(tmp_path, shell_enabled=True)
    try:
        conversation = _create_conversation(manager, tmp_path, "mock e2e shell")
        chunks = asyncio.run(_collect(stream_run(manager,
            conversation.metadata["id"],
            "test_shell",
            model_id="mock-model",
            provider_id="mock",
            parent_node_id=conversation.current_node_id,
        )))

        content = _content_of(chunks)
        assert "test_shell 命令执行完成。" in content
        # 命令超过 1s 后台化阈值，结果回传唯一 command_run_id。
        background_results = [
            json.loads(result)
            for result in _tool_results_in(state)
            if "command_run_id" in result
        ]
        assert background_results
        assert all(list(result) == ["command_run_id"] for result in background_results)
    finally:
        asyncio.run(manager.tool_manager.command_executor.close(timeout=5))


def test_command_background_time_follows_config(tmp_path, mock_config):
    """command 推后台时间由 config 的 shell_initial_wait_seconds 决定：
    长命令（sleep 5s）在配置阈值（1s）后自动后台化，而非等满命令自身耗时。"""
    base_url, state = mock_config
    manager = _make_chat_manager(tmp_path, shell_enabled=True)  # shell_initial_wait_seconds=1.0
    try:
        conversation = _create_conversation(manager, tmp_path, "mock e2e shell time")
        started = time.perf_counter()
        chunks = asyncio.run(_collect(stream_run(manager,
            conversation.metadata["id"],
            "test_shell",
            model_id="mock-model",
            provider_id="mock",
            parent_node_id=conversation.current_node_id,
        )))
        elapsed = time.perf_counter() - started

        assert "test_shell 命令执行完成。" in _content_of(chunks)
        background_results = [
            json.loads(result)
            for result in _tool_results_in(state)
            if "command_run_id" in result
        ]
        assert background_results
        assert all(list(result) == ["command_run_id"] for result in background_results)
        # 后台化在配置阈值触发：耗时 >= 阈值（1s），且远小于命令自身耗时（5s）
        assert 1.0 <= elapsed < 5.0
    finally:
        asyncio.run(manager.tool_manager.command_executor.close(timeout=5))


def test_wait_agent_timeout_follows_config():
    """wait agent 等待时间由 config 的 wait_agent_timeout_seconds 决定：
    等待未完成的 subagent 时，在配置阈值后返回 timeout，而非退化为默认 30s/无限等待。"""
    async def run_case():
        run_manager = RunManager()
        runtime = AgentRuntime(
            run_manager=run_manager,
            mailbox=None,
            subagent_executor=None,
            capability_registry=None,
            default_wait_timeout_seconds=0.5,  # 模拟 config tools.wait_agent_timeout_seconds
        )
        run = await run_manager.create_run(
            conversation_id="conv-1",
            kind=RunKind.SUBAGENT,
            anchor_node_id="node-1",
            summary="long running subagent",
            metadata={
                "delegated_task": "long running subagent",
                "agent_name": "implementer",
                "provider_id": "provider",
                "model_id": "model",
                "context_mode": "fresh",
                "task_context_mode": "detached",
                "delivery_policy": "notify",
                "permission_mode": "default",
            },
        )
        started = time.perf_counter()
        result = await runtime.wait_agent(
            source=AgentSource(
                conversation_id="conv-1",
                run_id="parent-run",
                run_kind=RunKind.CHAT.value,
                anchor_node_id="node-1",
            ),
            run_ids=[run.run_id],
            timeout_seconds=0.5,  # WaitAgentTool 层由 default_wait_timeout_seconds 回退
        )
        return result, time.perf_counter() - started

    result, elapsed = asyncio.run(run_case())
    assert result["runs"][0]["timed_out"] is True
    assert elapsed >= 0.4  # 等待满配置阈值
    assert elapsed < 2.0   # 未退化为默认 30s 或无限等待
