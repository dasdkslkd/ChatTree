import asyncio
import io
import json
import sys
import urllib.request
from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, ".")

from backend.core.tools.agent_tools import (
    register_agent_management_tools,
)
from backend.core.chat.chat_manager import ChatManager
from backend.core.config.config import DEFAULT_MODEL_TRANSPORT
from backend.core.config.types import Message, ModelRoute, Role, StreamStatus
from backend.core.model.providers.openai_compatible import OpenAICompatibleProvider
from backend.core.model.providers.anthropic_provider import AnthropicProvider
from backend.core.model.providers.gemini_provider import GeminiProvider
from backend.core.tools import mcp_server as mcp_server_module
from backend.core.tools.exposure import ToolExposureContext
from backend.core.tools.mcp_server import McpServerManager
from backend.core.tools.tool_manager import ToolManager
from backend.core.tools.tool_filter import ToolFilter
from backend.core.tools.security.capabilities import capabilities_for_tool
from backend.core.tools.web_search import WebSearchTool
from backend.core.tools.web_search import FetchUrlTool


def _route(protocol: str) -> ModelRoute:
    endpoints = {
        "openai_chat_completions": "/chat/completions",
        "openai_responses": "/responses",
        "anthropic_messages": "/v1/messages",
        "gemini_generate_content": "/models/{model}:generateContent",
    }
    return ModelRoute(
        route_id=f"test:model:{protocol}",
        provider_id="test",
        model_id="model",
        protocol=protocol,
        endpoint=endpoints[protocol],
        reasoning_profile={
            "name": "test",
            "carrier": "responses_items" if protocol == "openai_responses" else "none",
            "history_policy": "provider_state" if protocol == "openai_responses" else "drop",
            "strict": protocol == "openai_responses",
            "controls": {"summary": "auto"} if protocol == "openai_responses" else {},
        },
    )


def _provider_config():
    return {"api_key": "test", "model_transport": DEFAULT_MODEL_TRANSPORT}


def test_tool_filter_allows_aliases_and_denies_disabled():
    tool_filter = ToolFilter(enabled=["server.tool"], disabled=["blocked_tool"])

    assert tool_filter.is_allowed("server__tool", aliases=["server.tool"])
    assert not tool_filter.is_allowed("other_tool")
    assert not tool_filter.is_allowed("blocked_tool")


def test_tool_manager_keeps_builtin_inventory_when_mcp_servers_configured():
    manager = ToolManager({
        "tools": {
            "enabled": True,
            "mcp": {
                "enabled": True,
                "servers": {
                    "demo": {
                        "enabled": True,
                        "transport": "stdio",
                        "command": "missing-mcp-server",
                    }
                },
            },
        }
    })

    names = [tool["function"]["name"] for tool in manager.get_openai_tools()]

    assert "web" in names
    assert "web_search" not in names
    assert "fetch_url" not in names
    assert "list_available_tools" not in names


def test_tool_manager_rejects_duplicate_tool_names():
    manager = ToolManager({"tools": {"builtin": {"enabled": False}}})
    tool = manager.get_tool("tools")

    with pytest.raises(ValueError, match="already registered"):
        manager.register(tool)


def test_tool_manager_does_not_auto_start_stdio_mcp_servers_by_default():
    class FakeConnectionManager:
        def __init__(self):
            self.added = []

        async def add_server(self, name, config):
            self.added.append((name, dict(config)))

        async def remove_server(self, name):
            self.removed = name

        def list_all_tools(self):
            return []

        def list_server_names(self):
            return []

    manager = ToolManager({
        "tools": {
            "enabled": True,
            "mcp": {
                "enabled": True,
                "servers": {
                    "searxng": {
                        "enabled": True,
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y mcp-searxng"],
                    },
                    "remote": {
                        "enabled": True,
                        "transport": "streamable_http",
                        "endpoint": "http://127.0.0.1:3001",
                    },
                    "explicit": {
                        "enabled": True,
                        "transport": "stdio",
                        "auto_start": True,
                        "command": "demo-mcp",
                    },
                },
            },
        }
    })
    fake = FakeConnectionManager()
    manager._connection_manager = fake

    asyncio.run(manager.init())
    inventory = manager.describe_inventory()

    assert [name for name, _config in fake.added] == ["remote", "explicit"]
    servers = {server["name"]: server for server in inventory["mcp_servers"]}
    assert servers["searxng"]["auto_start"] is False
    assert servers["remote"]["auto_start"] is True
    assert servers["explicit"]["auto_start"] is True


def test_tool_manager_disconnects_mcp_server_runtime_without_disabling_config():
    class FakeConnectionManager:
        def __init__(self):
            self.removed = []

        async def remove_server(self, name):
            self.removed.append(name)

        def list_all_tools(self):
            return []

        def list_server_names(self):
            return [] if self.removed else ["searxng"]

        async def list_server_statuses(self):
            return {}

    manager = ToolManager({
        "tools": {
            "enabled": True,
            "mcp": {
                "enabled": True,
                "servers": {
                    "searxng": {
                        "enabled": True,
                        "transport": "stdio",
                        "command": "npx",
                    },
                },
            },
        }
    })
    fake = FakeConnectionManager()
    manager._connection_manager = fake

    inventory = asyncio.run(manager.disconnect_mcp_server("searxng"))

    assert fake.removed == ["searxng"]
    assert inventory["mcp_servers"][0]["enabled"] is True
    assert inventory["mcp_servers"][0]["auto_start"] is False
    assert inventory["mcp_servers"][0]["connected"] is False


def test_tool_manager_registers_builtin_code_tools():
    manager = ToolManager({
        "tools": {
            "enabled": True,
            "builtin": {
                "code": {
                    "enabled": True,
                    "workspace_roots": ["D:\\Workspace\\ChatTree\\tmp"],
                }
            },
        }
    })

    names = [tool["function"]["name"] for tool in manager.get_openai_tools()]

    assert "glob" in names
    assert "read" in names
    assert "grep" in names
    assert "edit" in names
    assert "shell" in names
    assert "write" not in names
    assert "patch" not in names


def test_tool_manager_full_exposure_has_no_raw_write_tool():
    manager = ToolManager({
        "tools": {
            "enabled": True,
            "builtin": {
                "exposure": "full",
                "code": {
                    "enabled": True,
                    "workspace_roots": ["D:\\Workspace\\ChatTree\\tmp"],
                }
            },
        }
    })

    names = [tool["function"]["name"] for tool in manager.get_openai_tools()]

    assert "edit" in names
    assert "write" not in names
    assert manager.get_tool("write") is None


def test_tool_manager_coding_exposure_includes_plan_control_candidates(tmp_path):
    manager = ToolManager({
        "tools": {
            "enabled": True,
            "builtin": {
                "exposure": "coding",
                "web_search": {"enabled": False},
                "code": {"enabled": True},
            },
        }
    })
    from backend.core.plans import PlanLedger
    from backend.core.persistence import SQLitePersistence, SQLitePlanRepository
    from backend.core.tools.plan_tools import register_plan_tools

    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    register_plan_tools(manager, PlanLedger(repository=SQLitePlanRepository(persistence)))
    names = {tool["function"]["name"] for tool in manager.get_openai_tools()}

    assert {"enter_plan_mode", "ask_user_question", "exit_plan_mode"} <= names
    assert "plan" not in names


def test_tool_manager_exposure_context_supports_explicit_allow_and_deny():
    manager = ToolManager({
        "tools": {
            "enabled": True,
            "builtin": {
                "web_search": {"enabled": False},
                "code": {"enabled": True},
            },
        }
    })

    assert manager.get_openai_tools(exposure_context=ToolExposureContext(allowed_tools=())) == []
    tools_names = {
        tool["function"]["name"]
        for tool in manager.get_openai_tools(
            exposure_context=ToolExposureContext(allowed_tools=("tools",))
        )
    }
    assert tools_names == {"tools"}
    denied_names = {
        tool["function"]["name"]
        for tool in manager.get_openai_tools(
            exposure_context=ToolExposureContext(disallowed_tools=("shell",))
        )
    }
    assert "shell" not in denied_names
    assert {"glob", "grep", "read", "edit"} <= denied_names


def test_tool_manager_explicit_context_uses_configured_default_profile():
    manager = ToolManager({
        "tools": {
            "enabled": True,
            "builtin": {
                "exposure": "minimal",
                "web_search": {"enabled": False},
                "code": {"enabled": True},
            },
        }
    })

    names = {
        tool["function"]["name"]
        for tool in manager.get_openai_tools(exposure_context=ToolExposureContext())
    }

    assert names == {"glob", "grep", "read"}


def test_full_builtin_exposure_does_not_make_mcp_visible_by_default():
    manager = ToolManager({
        "tools": {
            "enabled": True,
            "builtin": {"exposure": "full", "enabled": False},
            "mcp": {"enabled": True, "servers": {}},
        }
    })
    manager._connection_manager = SimpleNamespace(
        list_all_tools=lambda: [
            {
                "server": "demo",
                "tool": {"name": "lookup"},
                "callable_name": "demo__lookup",
                "openai_schema": {"type": "function", "function": {"name": "demo__lookup", "parameters": {}}},
            }
        ]
    )

    assert "demo__lookup" not in manager.list_tools()
    assert "demo__lookup" not in [
        tool["function"]["name"] for tool in manager.get_openai_tools()
    ]
    assert "demo__lookup" in manager.list_tools(exposure_context=ToolExposureContext(include_mcp=True))


def test_agent_runtime_tools_expose_single_canonical_agent_tool():
    class FakeAgentRuntime:
        default_wait_timeout_seconds = 900.0

    manager = ToolManager({
        "tools": {
            "enabled": True,
            "builtin": {"enabled": False},
        }
    })
    register_agent_management_tools(manager, agent_runtime=FakeAgentRuntime())

    tools = manager.get_openai_tools()
    names = {tool["function"]["name"] for tool in tools}

    assert names == {"agent"}
    schema = tools[0]["function"]
    properties = schema["parameters"]["properties"]
    assert "instead of simulating delegation" in schema["description"]
    assert "workflow" in properties["action"]["enum"]
    assert properties["context_mode"]["enum"] == ["fresh", "fork"]
    assert properties["delivery"]["enum"] == ["auto", "notify", "silent"]
    assert all(parameter["description"] for parameter in properties.values())
    assert "requires agent_name and task" in properties["action"]["description"]
    assert "an array even for one run" in properties["action"]["description"]
    assert "Available Capabilities" in properties["agent_name"]["description"]
    assert "900" in properties["timeout_seconds"]["description"]


def test_tool_manager_builtin_enabled_false_hides_builtin_runtime_tools():
    manager = ToolManager({
        "tools": {
            "enabled": True,
            "builtin": {
                "enabled": False,
            },
        }
    })

    names = [tool["function"]["name"] for tool in manager.get_openai_tools()]

    assert "web_search" not in names
    assert "read" not in names
    assert "list_available_tools" not in names


def test_stdio_command_splits_line_arguments():
    server = McpServerManager("demo", {
        "transport": "stdio",
        "command": "npx",
        "args": ["-y mcp-searxng"],
    })

    command = server._build_stdio_command()

    assert command[-2:] == ["-y", "mcp-searxng"]


def test_stdio_process_prefers_popen_on_windows(monkeypatch):
    class DummyProcess:
        stdin = None
        stdout = None
        stderr = None

        def poll(self):
            return None

        def terminate(self):
            return None

        def kill(self):
            return None

        def wait(self):
            return 0

    async def fail_if_asyncio_subprocess_is_used(*args, **kwargs):
        raise AssertionError("asyncio subprocess should not be used")

    popen_calls = []

    def fake_popen(command, **kwargs):
        popen_calls.append((command, kwargs))
        return DummyProcess()

    monkeypatch.setattr(mcp_server_module.os, "name", "nt")
    monkeypatch.setattr(
        mcp_server_module.asyncio,
        "create_subprocess_exec",
        fail_if_asyncio_subprocess_is_used,
    )
    monkeypatch.setattr(mcp_server_module.subprocess, "Popen", fake_popen)

    server = McpServerManager("demo", {
        "transport": "stdio",
        "command": "demo-mcp",
    })
    process = asyncio.run(server._start_stdio_process(["demo-mcp"], None, {"A": "B"}))

    assert isinstance(process, mcp_server_module._PopenProcess)
    assert len(popen_calls) == 1
    assert popen_calls[0][0] == ["demo-mcp"]
    assert {
        "stdin": mcp_server_module.subprocess.PIPE,
        "stdout": mcp_server_module.subprocess.PIPE,
        "stderr": mcp_server_module.subprocess.PIPE,
        "cwd": None,
        "env": {"A": "B"},
        "creationflags": 0x08000000,
    }.items() <= popen_calls[0][1].items()
    if hasattr(mcp_server_module.subprocess, "STARTUPINFO"):
        assert "startupinfo" in popen_calls[0][1]


def test_execute_tool_calls_returns_tool_messages():
    class FakeToolManager:
        def __init__(self):
            self.calls = []

        def capabilities_for(self, name, workspace=None):
            return capabilities_for_tool(name)

        async def execute_tool(self, name, arguments, workspace=None, runtime_context=None):
            self.calls.append((name, arguments))
            return json.dumps({"name": name, "arguments": arguments}, ensure_ascii=False)

    manager = ChatManager.__new__(ChatManager)
    tool_manager = FakeToolManager()
    manager.tool_manager = tool_manager

    tool_calls = [{
        "id": "call-1",
        "type": "function",
        "function": {"name": "web", "arguments": "{\"action\":\"search\",\"query\":\"ChatTree\"}"},
    }]
    results = asyncio.run(manager._execute_tool_calls(tool_calls, "node-1"))

    assert len(results) == 1
    assert results[0]["role"] == Role.TOOL
    assert results[0]["name"] == "web"
    assert results[0]["tool_call_id"] == "call-1"
    assert tool_manager.calls == [("web", {"action": "search", "query": "ChatTree"})]
    assert json.loads(results[0]["content"])["arguments"] == {
        "action": "search",
        "query": "ChatTree",
    }


def test_openai_tool_call_delta_aggregation():
    provider = OpenAICompatibleProvider(_provider_config(), _route("openai_chat_completions"))
    accumulator = {}

    provider._merge_openai_tool_call_delta(
        accumulator,
        {"index": 0, "id": "call-1", "type": "function", "function": {"name": "web_search"}},
    )
    provider._merge_openai_tool_call_delta(
        accumulator,
        {"index": 0, "function": {"arguments": "{\"query\""}},
    )
    provider._merge_openai_tool_call_delta(
        accumulator,
        {"index": 0, "function": {"arguments": ":\"ChatTree\"}"}},
    )

    calls = provider._finalize_openai_tool_calls(accumulator)
    assert calls == [{
        "id": "call-1",
        "type": "function",
        "function": {"name": "web_search", "arguments": "{\"query\":\"ChatTree\"}"},
    }]


def test_openai_stream_emits_one_complete_tool_call_batch():
    async def run_case():
        provider = OpenAICompatibleProvider(_provider_config(), _route("openai_chat_completions"))

        async def fake_iter_sse_events(_path, _body, **_kwargs):
            yield {
                "choices": [{
                    "delta": {"content": "准备调用工具。"},
                    "finish_reason": None,
                }],
            }
            yield {
                "choices": [{
                    "delta": {
                        "tool_calls": [{
                            "index": 0,
                            "id": "call-1",
                            "type": "function",
                            "function": {"name": "web_search"},
                        }],
                    },
                    "finish_reason": None,
                }],
            }
            yield {
                "choices": [{
                    "delta": {
                        "tool_calls": [{
                            "index": 0,
                            "function": {"arguments": "{\"query\":\"ChatTree\"}"},
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
            }
            yield {
                "choices": [{
                    "delta": {},
                    "finish_reason": "tool_calls",
                }],
            }

        provider._iter_sse_events = fake_iter_sse_events
        chunks = []
        async for chunk in provider.generate_response_stream(
            model="gpt-test",
            messages=[],
            tools=[{"type": "function", "function": {"name": "web_search", "parameters": {}}}],
            tool_choice="auto",
        ):
            chunks.append(dict(chunk))

        event_types = [chunk.get("event_type") for chunk in chunks if chunk.get("event_type")]
        assert event_types == [
            "content_delta",
            "tool_calls_committed",
        ]
        tool_call_chunks = [chunk for chunk in chunks if chunk.get("event_type") == "tool_calls_committed"]
        assert len(tool_call_chunks) == 1
        assert tool_call_chunks[0]["tool_calls"][0]["function"]["name"] == "web_search"
        assert tool_call_chunks[-1]["tool_calls"][0]["function"]["arguments"] == "{\"query\":\"ChatTree\"}"
        assert chunks[-1]["metadata"]["finish_reason"] == "tool_calls"

    asyncio.run(run_case())


def test_openai_stream_preserves_provider_reasoning_without_user_control():
    async def run_case():
        provider = OpenAICompatibleProvider(_provider_config(), _route("openai_chat_completions"))

        async def fake_iter_sse_events(_path, _body, **_kwargs):
            yield {
                "choices": [{
                    "delta": {"reasoning_content": "plain answer"},
                    "finish_reason": "stop",
                }],
            }

        provider._iter_sse_events = fake_iter_sse_events
        chunks = [
            dict(chunk)
            async for chunk in provider.generate_response_stream(
                model="compatible-test",
                messages=[],
            )
        ]

        assert [
            chunk.get("text")
            for chunk in chunks
            if chunk.get("event_type") == "reasoning_delta"
        ] == ["plain answer"]
        assert not [chunk for chunk in chunks if chunk.get("event_type") == "content_delta"]
        assert chunks[-1]["metadata"]["finish_reason"] == "stop"

    asyncio.run(run_case())


def test_openai_stream_preserves_incomplete_finish_reason():
    async def run_case():
        provider = OpenAICompatibleProvider(_provider_config(), _route("openai_chat_completions"))

        async def fake_iter_sse_events(_path, _body, **_kwargs):
            yield {
                "choices": [{
                    "delta": {
                        "content": "partial",
                        "tool_calls": [{
                            "index": 0,
                            "id": "call-partial",
                            "type": "function",
                            "function": {"name": "edit", "arguments": "{"},
                        }],
                    },
                    "finish_reason": "length",
                }],
            }

        provider._iter_sse_events = fake_iter_sse_events
        chunks = [
            dict(chunk)
            async for chunk in provider.generate_response_stream(
                model="compatible-test",
                messages=[],
            )
        ]

        assert chunks[-1]["status"] == StreamStatus.COMPLETE
        assert chunks[-1]["metadata"]["finish_reason"] == "length"

    asyncio.run(run_case())


def test_openai_stream_preserves_requested_reasoning_field_as_reasoning():
    async def run_case():
        provider = OpenAICompatibleProvider(_provider_config(), _route("openai_chat_completions"))

        async def fake_iter_sse_events(_path, _body, **_kwargs):
            yield {
                "choices": [{
                    "delta": {"reasoning_content": "actual reasoning"},
                    "finish_reason": "stop",
                }],
            }

        provider._iter_sse_events = fake_iter_sse_events
        chunks = [
            dict(chunk)
            async for chunk in provider.generate_response_stream(
                model="reasoning-test",
                messages=[],
                reasoning_effort="high",
            )
        ]

        assert [
            chunk.get("text")
            for chunk in chunks
            if chunk.get("event_type") == "reasoning_delta"
        ] == ["actual reasoning"]
        assert not [chunk for chunk in chunks if chunk.get("event_type") == "content_delta"]

    asyncio.run(run_case())


def test_openai_responses_stream_emits_one_complete_tool_call_batch():
    async def run_case():
        provider = OpenAICompatibleProvider(_provider_config(), _route("openai_responses"))

        async def fake_iter_sse_events(_path, _body, **_kwargs):
            yield {
                "type": "response.output_text.delta",
                "delta": "准备调用工具。",
            }
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "call_id": "call-1",
                    "name": "web_search",
                },
            }
            yield {
                "type": "response.function_call_arguments.delta",
                "output_index": 0,
                "delta": "{\"query\":\"ChatTree\"}",
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "fc-1",
                    "type": "function_call",
                    "call_id": "call-1",
                    "name": "web_search",
                    "arguments": "{\"query\":\"ChatTree\"}",
                },
            }

        provider._iter_sse_events = fake_iter_sse_events
        chunks = []
        async for chunk in provider._stream_responses_api(
            model="gpt-test",
            messages=[],
            stream_controller=None,
            max_tokens=None,
            temperature=0.7,
            tools=[{"type": "function", "name": "web_search", "parameters": {}}],
            tool_choice="auto",
            reasoning_effort=None,
            extra_kwargs={},
        ):
            chunks.append(dict(chunk))

        event_types = [chunk.get("event_type") for chunk in chunks if chunk.get("event_type")]
        assert event_types == [
            "content_delta",
            "tool_calls_committed",
            "model_output_item",
        ]
        tool_call_chunks = [chunk for chunk in chunks if chunk.get("event_type") == "tool_calls_committed"]
        assert tool_call_chunks[0]["tool_calls"][0]["function"]["name"] == "web_search"
        assert tool_call_chunks[-1]["tool_calls"][0]["function"]["arguments"] == "{\"query\":\"ChatTree\"}"

    asyncio.run(run_case())


def test_openai_responses_completed_payload_supplies_missing_summary_and_final_text():
    async def run_case():
        provider = OpenAICompatibleProvider(_provider_config(), _route("openai_responses"))

        async def fake_iter_sse_events(_path, body, **_kwargs):
            assert body["reasoning"]["summary"] == "auto"
            yield {
                "type": "response.completed",
                "response": {
                    "output_text": "completed only answer",
                    "output": [{
                        "id": "rs-1",
                        "type": "reasoning",
                        "summary": [{
                            "type": "summary_text",
                            "text": "completed only summary",
                        }],
                    }],
                    "usage": {"input_tokens": 1, "output_tokens": 3, "total_tokens": 4},
                },
            }

        provider._iter_sse_events = fake_iter_sse_events
        chunks = [
            dict(chunk)
            async for chunk in provider.generate_response_stream(
                model="responses-test",
                messages=[],
            )
        ]

        assert [
            chunk.get("text")
            for chunk in chunks
            if chunk.get("event_type") == "reasoning_delta"
        ] == [
            "completed only summary"
        ]
        assert [
            chunk.get("text")
            for chunk in chunks
            if chunk.get("event_type") == "content_delta"
        ] == ["completed only answer"]
        output_item = next(
            chunk["output_item"]
            for chunk in chunks
            if chunk.get("event_type") == "model_output_item"
        )
        assert output_item["state_payload"] == {
            "id": "rs-1",
            "type": "reasoning",
            "summary": [{
                "type": "summary_text",
                "text": "completed only summary",
            }],
        }
        assert chunks[-1]["status"] == StreamStatus.COMPLETE
        assert chunks[-1]["metadata"]["finish_reason"] == "stop"

    asyncio.run(run_case())


def test_openai_responses_preserves_incomplete_reason():
    async def run_case():
        provider = OpenAICompatibleProvider(_provider_config(), _route("openai_responses"))

        async def fake_iter_sse_events(_path, _body, **_kwargs):
            yield {"type": "response.output_text.delta", "delta": "partial"}
            yield {
                "type": "response.incomplete",
                "response": {
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
                },
            }

        provider._iter_sse_events = fake_iter_sse_events
        chunks = [
            dict(chunk)
            async for chunk in provider.generate_response_stream(
                model="responses-test",
                messages=[],
            )
        ]

        assert chunks[-1]["status"] == StreamStatus.COMPLETE
        assert chunks[-1]["metadata"]["finish_reason"] == "max_output_tokens"

    asyncio.run(run_case())


def test_gemini_build_body_includes_tools_and_normalizes_role_enum():
    provider = GeminiProvider(_provider_config(), _route("gemini_generate_content"))
    headers = provider._headers()
    assert headers["x-goog-api-key"] == "test"
    assert "Authorization" not in headers

    body = provider._build_body(
        messages=[
            Message({"role": Role.ASSISTANT, "content": "", "tool_calls": [{
                "id": "call-1",
                "type": "function",
                "function": {"name": "web_search", "arguments": "{\"query\":\"ChatTree\"}"},
            }]}),
            Message({"role": Role.TOOL, "name": "web_search", "tool_call_id": "call-1", "content": "{\"ok\":true}"}),
        ],
        max_tokens=None,
        temperature=None,
        top_p=None,
        reasoning_effort=None,
        thinking_enabled=None,
        extra_kwargs={},
        tools=[{"type": "function", "function": {"name": "web_search", "description": "search", "parameters": {"type": "object"}}}],
        tool_choice="auto",
    )

    assert body["contents"][0]["role"] == "model"
    assert body["contents"][0]["parts"][0]["functionCall"]["name"] == "web_search"
    assert body["contents"][1]["parts"][0]["functionResponse"]["name"] == "web_search"
    assert body["tools"][0]["functionDeclarations"][0]["name"] == "web_search"
    assert body["tools"][0]["functionDeclarations"][0]["parametersJsonSchema"] == {"type": "object"}
    assert body["toolConfig"]["functionCallingConfig"]["mode"] == "AUTO"


@pytest.mark.parametrize("stream", [False, True])
def test_gemini_requests_preserve_tool_json_schemas(monkeypatch, tmp_path, stream):
    manager = ToolManager({"tools": {"code": {"workspace_roots": [str(tmp_path)]}}})
    tools = manager.get_openai_tools()
    tools.append({"type": "function", "function": {
        "name": "nullable_value",
        "description": "可空参数",
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"value": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "default": None,
            }},
            "required": ["value"],
        },
    }})
    original_tools = deepcopy(tools)
    provider = GeminiProvider(_provider_config(), _route("gemini_generate_content"))
    requests = []
    response = {"candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]}

    if stream:
        def respond(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, text="data: " + json.dumps(response) + "\n\n")

        client = httpx.AsyncClient
        monkeypatch.setattr(
            "backend.core.model.providers.sse.httpx.AsyncClient",
            lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
        )

        async def generate():
            return [chunk async for chunk in provider.generate_response_stream(
                "gemini-test", [{"role": "user", "content": "检查工具参数"}], tools=tools,
            )]

        chunks = asyncio.run(generate())
        assert chunks[-1]["status"] == StreamStatus.COMPLETE
    else:
        def respond(request, **kwargs):
            requests.append(json.loads(request.data))
            return io.BytesIO(json.dumps(response).encode("utf-8"))

        monkeypatch.setattr(urllib.request, "urlopen", respond)
        content, _ = provider.generate_response(
            "gemini-test", [{"role": "user", "content": "检查工具参数"}], tools=tools,
        )
        assert content == "ok"

    assert len(requests) == 1
    declarations = requests[0]["tools"][0]["functionDeclarations"]
    assert declarations == [{
        "name": tool["function"]["name"],
        "description": tool["function"]["description"],
        "parametersJsonSchema": tool["function"]["parameters"],
    } for tool in original_tools]
    assert tools == original_tools


def test_anthropic_stream_emits_one_complete_tool_call_batch():
    async def run_case():
        class SnapshotProvider(AnthropicProvider):
            async def _iter_sse_events(self, *_args, **_kwargs):
                for event in [
                    {
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {"type": "tool_use", "id": "toolu_1", "name": "first", "input": {"a": 1}},
                    },
                    {"type": "content_block_stop", "index": 0},
                    {
                        "type": "content_block_start",
                        "index": 1,
                        "content_block": {"type": "tool_use", "id": "toolu_2", "name": "second", "input": {"b": 2}},
                    },
                    {"type": "content_block_stop", "index": 1},
                ]:
                    yield event

        provider = SnapshotProvider(_provider_config(), _route("anthropic_messages"))
        chunks = [
            dict(chunk)
            async for chunk in provider.generate_response_stream(
                model="claude-test",
                messages=[],
                tools=[{"type": "function", "function": {"name": "first", "parameters": {}}}],
            )
        ]

        tool_chunks = [chunk for chunk in chunks if chunk.get("event_type") == "tool_calls_committed"]
        assert len(tool_chunks) == 1
        assert [call["function"]["name"] for call in tool_chunks[-1]["tool_calls"]] == ["first", "second"]
        assert chunks[-1]["metadata"]["finish_reason"] == "tool_calls"

    asyncio.run(run_case())


def test_anthropic_stream_normalizes_max_tokens_finish_reason():
    async def run_case():
        class IncompleteProvider(AnthropicProvider):
            async def _iter_sse_events(self, *_args, **_kwargs):
                yield {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "partial"},
                }
                yield {
                    "type": "message_delta",
                    "delta": {"stop_reason": "max_tokens"},
                    "usage": {"output_tokens": 1},
                }

        provider = IncompleteProvider(_provider_config(), _route("anthropic_messages"))
        chunks = [
            dict(chunk)
            async for chunk in provider.generate_response_stream(
                model="claude-test",
                messages=[],
            )
        ]

        assert chunks[-1]["metadata"]["finish_reason"] == "length"

    asyncio.run(run_case())


def test_gemini_stream_normalizes_max_tokens_finish_reason():
    async def run_case():
        class IncompleteProvider(GeminiProvider):
            async def _iter_sse_events(self, *_args, **_kwargs):
                yield {
                    "candidates": [{
                        "finishReason": "MAX_TOKENS",
                        "content": {"parts": [{"text": "partial"}]},
                    }],
                    "usageMetadata": {
                        "promptTokenCount": 1,
                        "candidatesTokenCount": 1,
                        "totalTokenCount": 2,
                    },
                }

        provider = IncompleteProvider(_provider_config(), _route("gemini_generate_content"))
        chunks = [
            dict(chunk)
            async for chunk in provider.generate_response_stream(
                model="gemini-test",
                messages=[],
            )
        ]

        assert chunks[-1]["metadata"]["finish_reason"] == "length"

    asyncio.run(run_case())


def test_searxng_html_result_parser():
    tool = WebSearchTool({"searxng_url": "http://localhost:8888"})
    html = """
    <article class="result result-default category-general">
      <a href="https://example.com/page" class="url_header" rel="noreferrer"></a>
      <h3><a href="https://example.com/page">Example <span class="highlight">Title</span></a></h3>
      <p class="content">A <span>short</span> snippet.</p>
      <div class="engines"><span>duckduckgo</span><span>google</span></div>
    </article>
    """

    results = tool._parse_searxng_html(html, 5)

    assert results == [{
        "title": "Example Title",
        "url": "https://example.com/page",
        "snippet": "A short snippet.",
        "engine": "duckduckgo,google",
    }]


def test_enable_thinking_is_driven_by_route_profile():
    provider = OpenAICompatibleProvider(_provider_config(), _route("openai_chat_completions"))

    deepseek_body = provider._build_chat_request_kwargs(
        model="deepseek-v4-flash-ascend",
        messages=[],
        stream=True,
        max_tokens=None,
        temperature=None,
        top_p=None,
        extra_kwargs={},
    )
    assert "extra_body" not in deepseek_body

    qwen_route = _route("openai_chat_completions")
    qwen_route["reasoning_profile"]["controls"] = {"thinking_style": "qwen"}
    qwen = OpenAICompatibleProvider(_provider_config(), qwen_route)
    qwen_body = qwen._build_chat_request_kwargs(
        model="directory-declared-model",
        messages=[],
        stream=True,
        max_tokens=None,
        temperature=None,
        top_p=None,
        extra_kwargs={},
        thinking_enabled=True,
    )
    assert qwen_body["extra_body"]["enable_thinking"] is True


def test_responses_input_places_function_output_immediately_after_call():
    provider = OpenAICompatibleProvider(_provider_config(), _route("openai_responses"))

    _, response_input = provider._convert_messages_to_responses_input([
        Message({"role": "user", "content": "use tool"}),
        Message({
            "role": "assistant",
            "content": "I will call a tool.",
            "tool_calls": [{
                "id": "call-1",
                "type": "function",
                "function": {"name": "spawn_agent", "arguments": "{}"},
            }],
        }),
        Message({
            "role": Role.TOOL,
            "tool_call_id": "call-1",
            "name": "spawn_agent",
            "content": "{\"ok\": true}",
        }),
    ])

    types = [item["type"] for item in response_input]
    assert types == ["message", "message", "function_call", "function_call_output"]
    assert response_input[2]["call_id"] == "call-1"
    assert response_input[3]["call_id"] == "call-1"


def test_fetch_url_extracts_html_without_crawl4ai():
    tool = FetchUrlTool({"max_content_length": 80})
    content = """
    <html>
      <head><title>Demo Page</title><style>.hidden{}</style></head>
      <body><script>bad()</script><article><h1>Hello</h1><p>Useful text.</p></article></body>
    </html>
    """

    assert tool._extract_title(content) == "Demo Page"
    assert tool._html_to_text(content) == "Hello Useful text."
    assert tool._truncate("x" * 100).startswith("x" * 80)

    class FakeResponse:
        text = "<html><body>" + ("x" * 100) + "</body></html>"
        headers = {"content-type": "text/html"}
        status_code = 200
        url = "https://example.test/page"

        def raise_for_status(self):
            return None

    class FakeClient:
        async def get(self, url):
            return FakeResponse()

    tool._http_client = FakeClient()
    result = asyncio.run(tool._fetch_with_http("https://example.test/page"))
    assert result["content"].startswith("x" * 80)
    assert "[Content truncated" in result["content"]
