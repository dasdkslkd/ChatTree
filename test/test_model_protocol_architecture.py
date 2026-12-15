import asyncio
import io
import json
import urllib.error
import urllib.request
from copy import deepcopy
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api.dependencies import get_model_manager
from backend.api.routes import openai_proxy
from backend.core.chat.canonical_reader import model_state_items_by_node
from backend.core.chat.chat_manager import ChatManager
from backend.core.persistence import SQLiteRunRepository
from backend.core.runs import RunManager
from backend.tests.run_journal_support import commit_records, message_record, stream_run
from backend.core.config.config import DEFAULT_MODEL_TRANSPORT, cfg
from backend.core.config.types import (
    ModelProtocol,
    ModelRoute,
    StreamChunk,
    StreamController,
    StreamStatus,
)
from backend.core.model.model_manager import ModelManager
from backend.core.model.providers import model_fetch
from backend.core.model.providers.anthropic_provider import AnthropicProvider
from backend.core.model.providers.gemini_provider import GeminiProvider
from backend.core.model.providers.openai_compatible import (
    OpenAICompatibleProvider,
    ProviderHTTPError,
)
from backend.core.persistence.database import SQLitePersistence
from backend.core.persistence.repository import ChatRepository
from backend.core.storage.chat_storage import ChatStorage
from backend.core.storage.prompt_storage import PromptStorage


def route(
    protocol: str,
    *,
    route_id: str = "gateway:model:route",
    profile: dict | None = None,
) -> ModelRoute:
    endpoints = {
        ModelProtocol.OPENAI_CHAT_COMPLETIONS.value: "/chat/completions",
        ModelProtocol.OPENAI_RESPONSES.value: "/responses",
        ModelProtocol.ANTHROPIC_MESSAGES.value: "/v1/messages",
        ModelProtocol.GEMINI_GENERATE_CONTENT.value: "/models/{model}:generateContent",
    }
    return ModelRoute(
        route_id=route_id,
        provider_id="gateway",
        model_id="model",
        protocol=protocol,
        endpoint=endpoints[protocol],
        capabilities={},
        reasoning_profile=profile or {
            "name": "test",
            "carrier": "none",
            "history_policy": "drop",
            "strict": False,
            "controls": {},
        },
    )


def test_one_connection_routes_each_model_from_builtin_metadata(monkeypatch):
    monkeypatch.setattr(cfg, "data", {
        "model_transport": DEFAULT_MODEL_TRANSPORT,
        "provider": {
            "gateway": {
                "name": "Gateway",
                "base_url": "http://127.0.0.1:9000/v1",
                "api_key": "test",
                "enabled": True,
                "models": [
                    "gpt-5.6",
                    "kimi-k3",
                    "claude-sonnet-4-6",
                    "unknown-model",
                ],
            },
        },
    })
    manager = ModelManager()

    responses = manager.get_model("gateway", "gpt-5.6", True)
    kimi = manager.get_model("gateway", "kimi-k3", True)
    claude = manager.get_model("gateway", "claude-sonnet-4-6", True)
    other_chat = manager.get_model("gateway", "unknown-model", True)

    assert isinstance(responses, OpenAICompatibleProvider)
    assert responses.route["protocol"] == "openai_responses"
    assert isinstance(kimi, OpenAICompatibleProvider)
    assert kimi.route["protocol"] == "openai_chat_completions"
    assert isinstance(claude, AnthropicProvider)
    assert claude.route["protocol"] == "anthropic_messages"
    assert kimi is not other_chat
    assert kimi.route["route_id"] != other_chat.route["route_id"]


def test_get_model_uses_metadata_default_without_probe(monkeypatch):
    monkeypatch.setattr(cfg, "data", {
        "model_transport": DEFAULT_MODEL_TRANSPORT,
        "provider": {
            "gateway": {
                "base_url": "https://www.packyapi.ai",
                "api_key": "test",
                "enabled": True,
                "models": ["kimi-k3"],
            },
        },
    })

    def fail_urlopen(request, timeout):
        raise AssertionError(request.full_url)

    monkeypatch.setattr(urllib.request, "urlopen", fail_urlopen)
    manager = ModelManager()

    model = manager.get_model("gateway", "kimi-k3")

    assert isinstance(model, OpenAICompatibleProvider)
    assert model.route["protocol"] == ModelProtocol.OPENAI_CHAT_COMPLETIONS.value
    assert model.route["endpoint"] == "/chat/completions"
    assert model.config["base_url"] == "https://www.packyapi.ai"


def test_get_model_prefers_provider_api_format(monkeypatch):
    monkeypatch.setattr(cfg, "data", {
        "model_transport": DEFAULT_MODEL_TRANSPORT,
        "provider": {
            "gateway": {
                "base_url": "https://www.packyapi.ai",
                "api_key": "test",
                "enabled": True,
                "models": ["kimi-k3"],
                "api_format": "anthropic_messages",
            },
        },
    })

    def fail_urlopen(request, timeout):
        raise AssertionError(request.full_url)

    monkeypatch.setattr(urllib.request, "urlopen", fail_urlopen)
    manager = ModelManager()

    model = manager.get_model("gateway", "kimi-k3")

    assert isinstance(model, AnthropicProvider)
    assert model.route["protocol"] == ModelProtocol.ANTHROPIC_MESSAGES.value
    assert model.route["endpoint"] == "/v1/messages"


@pytest.mark.parametrize("model_name, channel_limit, explicit_limit, expected", [
    ("claude-opus-5-5", None, None, 128_000),
    ("claude-opus-5-5", 32_000, None, 32_000),
    ("claude-opus-5-5", 32_000, 3072, 3072),
    ("claude-opus-5-5", None, 0, 0),
    ("unlisted-model", None, None, 4096),
    ("unlisted-model", 16_000, None, 16_000),
])
def test_anthropic_output_budget_is_shared_by_sync_and_stream(
    monkeypatch, model_name, channel_limit, explicit_limit, expected,
):
    from backend.core.model.model_metadata import resolve_route

    connection = {"enabled": True, "models": [model_name], "api_format": "anthropic_messages"}
    if channel_limit is not None:
        connection["model_routes"] = {model_name: {"max_output_tokens": channel_limit}}
    monkeypatch.setattr(cfg, "data", {
        "model_transport": DEFAULT_MODEL_TRANSPORT,
        "provider": {"gateway": connection},
    })
    manager = ModelManager()
    provider = manager.get_model("gateway", model_name)
    if model_name.startswith("claude-"):
        assert provider.route["route_id"] == resolve_route("gateway", model_name)["route_id"]
    if channel_limit is not None:
        assert manager.get_model_metadata("gateway", model_name)["max_output_tokens"] == channel_limit
    requests = []

    def post(_path, body):
        requests.append(body)
        return {"content": [{"type": "text", "text": "完成"}], "usage": {}}

    async def events(body, **_kwargs):
        requests.append(body)
        yield {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}

    monkeypatch.setattr(provider, "_http_post", post)
    monkeypatch.setattr(provider, "_iter_sse_events", events)
    assert provider.generate_response(model_name, [], max_tokens=explicit_limit)[0] == "完成"

    async def stream():
        return [chunk async for chunk in provider.generate_response_stream(
            model_name, [], max_tokens=explicit_limit,
        )]

    assert asyncio.run(stream())[-1]["status"] == StreamStatus.COMPLETE
    assert [request["max_tokens"] for request in requests] == [expected, expected]
    assert [request["stream"] for request in requests] == [False, True]


@pytest.mark.parametrize("model_name", ["gemini-3.8-flash", "gpt-5.6"])
@pytest.mark.parametrize("setting", ["api_format", "model_routes"])
def test_chat_protocol_override_uses_chat_continuation_contract(monkeypatch, model_name, setting):
    from backend.core.model.model_metadata import resolve_route

    connection = {"enabled": True, "models": [model_name]}
    connection[setting] = (
        "openai_chat_completions" if setting == "api_format" else {
            model_name: {"protocol": "openai_chat_completions"},
        }
    )
    monkeypatch.setattr(cfg, "data", {
        "model_transport": DEFAULT_MODEL_TRANSPORT,
        "provider": {"gateway": connection},
    })
    native = resolve_route("gateway", model_name)
    manager = ModelManager()
    provider = manager.get_model("gateway", model_name)
    assert provider.route["capabilities"] == native["capabilities"]
    assert provider.route["reasoning_profile"]["carrier"] == "none"
    assert provider.route["reasoning_profile"]["strict"] is False
    assert provider.route["reasoning_profile"]["controls"]["effort_field"] == "reasoning_effort"
    assert provider.route["route_id"] != native["route_id"]
    assert native["reasoning_profile"]["strict"] is True


@pytest.mark.parametrize("channel_limit", [None, 16_000])
def test_model_manager_probes_default_then_alternate_api_formats(monkeypatch, channel_limit):
    monkeypatch.setattr(cfg, "data", {
        "model_transport": DEFAULT_MODEL_TRANSPORT,
        "provider": {
            "gateway": {
                "base_url": "https://www.packyapi.ai",
                "api_key": "test",
                "enabled": True,
                "models": ["kimi-k3"],
            },
        },
    })
    if channel_limit is not None:
        cfg.data["provider"]["gateway"]["model_routes"] = {
            "kimi-k3": {"max_output_tokens": channel_limit},
        }
    calls = []

    def fake_urlopen(request, timeout):
        calls.append(request.full_url)
        if request.full_url.endswith("/v1/messages"):
            response = MagicMock()
            response.__enter__.return_value = response
            response.headers = {"Content-Type": "application/json"}
            response.read.return_value = b'{"content": [{"type": "text", "text": "ok"}]}'
            return response
        if request.full_url.endswith("/chat/completions"):
            if not request.full_url.endswith("/v1/chat/completions"):
                response = MagicMock()
                response.__enter__.return_value = response
                response.headers = {"Content-Type": "text/html"}
                response.read.return_value = b"<!doctype html>"
                return response
            raise urllib.error.HTTPError(
                request.full_url,
                400,
                "unsupported",
                {"Content-Type": "application/json"},
                io.BytesIO(b'{"error":{"code":"protocol_not_supported"}}'),
            )
        if request.full_url.endswith("/responses"):
            if not request.full_url.endswith("/v1/responses"):
                response = MagicMock()
                response.__enter__.return_value = response
                response.headers = {"Content-Type": "text/html"}
                response.read.return_value = b"<!doctype html>"
                return response
            raise urllib.error.HTTPError(
                request.full_url,
                400,
                "unsupported",
                {"Content-Type": "application/json"},
                io.BytesIO(b'{"error":{"code":"protocol_not_supported"}}'),
            )
        raise AssertionError(request.full_url)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    manager = ModelManager()

    # 未指定协议时不立即探测，先使用元数据默认协议。
    model = manager.get_model("gateway", "kimi-k3")
    assert isinstance(model, OpenAICompatibleProvider)
    assert model.route["protocol"] == ModelProtocol.OPENAI_CHAT_COMPLETIONS.value
    assert calls == []
    original_limit = model.route["capabilities"]["max_output_tokens"]
    if channel_limit is not None:
        assert original_limit == channel_limit

    # 真实请求协议失败后才探测，并把结果持久化到供应商配置。
    model.generate_response("kimi-k3", [{"role": "user", "content": "hi"}])
    assert model.route["protocol"] == ModelProtocol.ANTHROPIC_MESSAGES.value
    assert model.route["endpoint"] == "/v1/messages"
    assert model.route["capabilities"]["max_output_tokens"] == original_limit
    assert cfg.data["provider"]["gateway"]["model_routes"] == {
        "kimi-k3": {
            **({"max_output_tokens": channel_limit} if channel_limit is not None else {}),
            "protocol": "anthropic_messages",
            "endpoint": "/v1/messages",
            "base_url": "https://www.packyapi.ai",
        },
    }
    assert calls == [
        "https://www.packyapi.ai/chat/completions",
        "https://www.packyapi.ai/v1/chat/completions",
        "https://www.packyapi.ai/v1/chat/completions",
        "https://www.packyapi.ai/chat/completions",
        "https://www.packyapi.ai/v1/chat/completions",
        "https://www.packyapi.ai/responses",
        "https://www.packyapi.ai/v1/responses",
        "https://www.packyapi.ai/v1/messages",
        "https://www.packyapi.ai/v1/messages",
    ]

def test_probe_persists_detected_format_to_provider_config(monkeypatch):
    monkeypatch.setattr(cfg, "data", {
        "model_transport": DEFAULT_MODEL_TRANSPORT,
        "provider": {
            "gateway": {
                "base_url": "https://www.packyapi.ai",
                "api_key": "test",
                "enabled": True,
                "models": ["gpt-5.6"],
            },
        },
    })
    saves = []
    monkeypatch.setattr(cfg, "save", lambda: saves.append(1))
    calls = []

    def fake_urlopen(request, timeout):
        calls.append(request.full_url)
        if request.full_url.endswith("/v1/responses"):
            response = MagicMock()
            response.__enter__.return_value = response
            response.headers = {"Content-Type": "application/json"}
            response.read.return_value = (
                b'{"output": [{"type": "message", "content": '
                b'[{"type": "output_text", "text": "ok"}]}], "status": "completed"}'
            )
            return response
        if request.full_url.endswith("/responses"):
            raise urllib.error.HTTPError(
                request.full_url,
                404,
                "not found",
                {"Content-Type": "application/json"},
                io.BytesIO(b"not found"),
            )
        raise AssertionError(request.full_url)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    manager = ModelManager()

    model = manager.get_model("gateway", "gpt-5.6")
    assert model.route["protocol"] == ModelProtocol.OPENAI_RESPONSES.value
    assert calls == []

    content, _ = model.generate_response("gpt-5.6", [{"role": "user", "content": "hi"}])
    assert content == "ok"
    # 探测确认默认协议可用时同样无条件持久化；base 变化覆盖到供应商配置。
    assert cfg.data["provider"]["gateway"]["model_routes"] == {
        "gpt-5.6": {
            "protocol": "openai_responses",
            "endpoint": "/responses",
            "base_url": "https://www.packyapi.ai/v1",
        },
    }
    assert cfg.data["provider"]["gateway"]["base_url"] == "https://www.packyapi.ai/v1"
    assert saves == [1]
    assert calls == [
        "https://www.packyapi.ai/responses",
        "https://www.packyapi.ai/responses",
        "https://www.packyapi.ai/v1/responses",
        "https://www.packyapi.ai/v1/responses",
    ]


def test_persisted_route_skips_network_probe(monkeypatch):
    monkeypatch.setattr(cfg, "data", {
        "model_transport": DEFAULT_MODEL_TRANSPORT,
        "provider": {
            "gateway": {
                "base_url": "https://user.example.com",
                "api_key": "test",
                "enabled": True,
                "models": ["kimi-k3"],
                "model_routes": {
                    "kimi-k3": {
                        "protocol": "anthropic_messages",
                        "endpoint": "/v1/messages",
                        "base_url": "https://probed.example.com",
                    },
                },
            },
        },
    })

    def fail_urlopen(request, timeout):
        raise AssertionError(request.full_url)

    monkeypatch.setattr(urllib.request, "urlopen", fail_urlopen)
    manager = ModelManager()

    model = manager.get_model("gateway", "kimi-k3")

    assert isinstance(model, AnthropicProvider)
    assert model.route["protocol"] == ModelProtocol.ANTHROPIC_MESSAGES.value
    assert model.route["endpoint"] == "/v1/messages"
    assert model.config["base_url"] == "https://probed.example.com"


def test_chat_base_probe_uses_v1_without_protocol_persist(monkeypatch):
    monkeypatch.setattr(cfg, "data", {
        "model_transport": DEFAULT_MODEL_TRANSPORT,
        "provider": {
            "gateway": {
                "base_url": "https://www.packyapi.ai",
                "api_key": "test",
                "enabled": True,
                "models": ["gpt-4o"],
            },
        },
    })
    saves = []
    monkeypatch.setattr(cfg, "save", lambda: saves.append(1))
    calls = []

    def fake_urlopen(request, timeout):
        calls.append(request.full_url)
        if request.full_url.endswith("/v1/chat/completions"):
            response = MagicMock()
            response.__enter__.return_value = response
            response.headers = {"Content-Type": "application/json"}
            response.read.return_value = (
                b'{"choices": [{"message": {"role": "assistant", "content": "ok"}}]}'
            )
            return response
        if request.full_url.endswith("/chat/completions"):
            response = MagicMock()
            response.__enter__.return_value = response
            response.headers = {"Content-Type": "text/html"}
            response.read.return_value = b"<!doctype html>"
            return response
        raise AssertionError(request.full_url)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    manager = ModelManager()

    model = manager.get_model("gateway", "gpt-4o")
    assert model.route["protocol"] == ModelProtocol.OPENAI_CHAT_COMPLETIONS.value
    assert calls == []

    content, _ = model.generate_response("gpt-4o", [{"role": "user", "content": "hi"}])
    assert content == "ok"
    # base 探测找到 /v1 地址并直接使用；协议未失败时不触发协议探测，不持久化。
    assert model.config["base_url"] == "https://www.packyapi.ai"
    assert saves == []
    assert "model_routes" not in cfg.data["provider"]["gateway"]
    assert calls == [
        "https://www.packyapi.ai/chat/completions",
        "https://www.packyapi.ai/v1/chat/completions",
        "https://www.packyapi.ai/v1/chat/completions",
    ]


def test_recover_protocol_skips_retry_when_probe_unchanged(monkeypatch):
    monkeypatch.setattr(cfg, "data", {
        "model_transport": DEFAULT_MODEL_TRANSPORT,
        "provider": {
            "gateway": {
                "base_url": "https://www.packyapi.ai/v1",
                "api_key": "test",
                "enabled": True,
                "models": ["gpt-4o"],
            },
        },
    })
    manager = ModelManager()
    model = manager.get_model("gateway", "gpt-4o")
    original_route = dict(model.route)
    model._route_probe = lambda route, name: (route, model._api_base())

    assert not model._recover_protocol(
        "gpt-4o",
        ProviderHTTPError(404, "not found", {}),
    )
    assert model.route == original_route


def test_stream_failure_triggers_protocol_recovery(monkeypatch):
    monkeypatch.setattr(cfg, "data", {
        "model_transport": DEFAULT_MODEL_TRANSPORT,
        "provider": {
            "gateway": {
                "base_url": "https://www.packyapi.ai/v1",
                "api_key": "test",
                "enabled": True,
                "models": ["kimi-k3"],
            },
        },
    })
    manager = ModelManager()
    model = manager.get_model("gateway", "kimi-k3")
    probed = []

    def fake_probe(route, name):
        probed.append(name)
        detected = dict(route)
        detected["protocol"] = ModelProtocol.OPENAI_RESPONSES.value
        detected["endpoint"] = "/responses"
        detected["route_id"] = f"{route['route_id']}:detected:openai_responses:/responses"
        return detected, "https://www.packyapi.ai/v1"

    model._route_probe = fake_probe
    urls = []

    async def fake_iter_sse_lines(
        url, body, headers, config, error_cls, stream_controller,
    ):
        assert "session-id" not in headers
        urls.append(url)
        if len(urls) == 1:
            raise error_cls(404, "not found", {})
        yield 'data: {"choices": [{"delta": {"content": "ok"}}]}'
        yield "data: [DONE]"

    monkeypatch.setattr(
        "backend.core.model.providers.openai_compatible.iter_sse_lines",
        fake_iter_sse_lines,
    )

    async def collect():
        events = []
        async for event in model._iter_sse_events(
            model.route["endpoint"],
            {"model": "kimi-k3", "messages": []},
            stream_controller=StreamController("node", "conversation"),
        ):
            events.append(event)
        return events

    events = asyncio.run(collect())

    assert probed == ["kimi-k3"]
    assert model.route["protocol"] == ModelProtocol.OPENAI_RESPONSES.value
    assert len(urls) == 2
    assert events == [{"choices": [{"delta": {"content": "ok"}}]}]


def test_get_route_prefers_persisted_protocol(monkeypatch):
    monkeypatch.setattr(cfg, "data", {
        "model_transport": DEFAULT_MODEL_TRANSPORT,
        "provider": {
            "gateway": {
                "base_url": "https://user.example.com",
                "enabled": True,
                "models": ["kimi-k3"],
                "model_routes": {
                    "kimi-k3": {
                        "protocol": "anthropic_messages",
                        "endpoint": "/v1/messages",
                        "base_url": "https://probed.example.com",
                    },
                },
            },
        },
    })
    manager = ModelManager()

    route = manager.get_route("gateway", "kimi-k3")

    assert route["protocol"] == ModelProtocol.ANTHROPIC_MESSAGES.value
    assert route["endpoint"] == "/v1/messages"




def test_unknown_model_uses_plain_chat_fallback(monkeypatch):
    monkeypatch.setattr(cfg, "data", {
        "model_transport": DEFAULT_MODEL_TRANSPORT,
        "provider": {
            "gateway": {
                "enabled": True,
                "models": ["gpt-5.6", "unknown-model"],
            },
        },
    })
    manager = ModelManager()
    metadata = manager.get_provider_metadata("gateway")
    model = manager.get_model("gateway", "unknown-model")

    assert set(metadata) == {"gpt-5.6", "unknown-model"}
    assert isinstance(model, OpenAICompatibleProvider)
    assert model.route["protocol"] == "openai_chat_completions"
    assert model.route["reasoning_profile"]["carrier"] == "none"


def test_provider_requests_send_default_or_configured_user_agent():
    providers = [
        OpenAICompatibleProvider(
            {"api_key": "test"},
            route(ModelProtocol.OPENAI_CHAT_COMPLETIONS.value),
        ),
        AnthropicProvider(
            {"api_key": "test"},
            route(ModelProtocol.ANTHROPIC_MESSAGES.value),
        ),
        GeminiProvider(
            {"api_key": "test"},
            route(ModelProtocol.GEMINI_GENERATE_CONTENT.value),
        ),
    ]

    for provider in providers:
        assert provider._headers()["User-Agent"] == "ChatTree"
        provider.config["custom_user_agent"] = "custom-client/1.0"
        assert provider._headers()["User-Agent"] == "custom-client/1.0"


def test_model_discovery_sends_default_or_configured_user_agent(monkeypatch):
    response = MagicMock()
    response.__enter__.return_value.read.return_value = b'{"data":[{"id":"model"}]}'
    urlopen = MagicMock(return_value=response)
    monkeypatch.setattr(model_fetch.urllib.request, "urlopen", urlopen)

    assert model_fetch.fetch_models("https://example.test/v1", "test") == [
        {"id": "model", "owned_by": None},
    ]
    assert urlopen.call_args.args[0].get_header("User-agent") == "ChatTree"

    assert model_fetch.fetch_models(
        "https://example.test/v1",
        "test",
        custom_user_agent="custom-client/1.0",
    )
    assert urlopen.call_args.args[0].get_header("User-agent") == "custom-client/1.0"


def test_native_continuation_payloads_keep_private_state_and_order():
    responses_route = route(
        "openai_responses",
        route_id="gateway:gpt:responses",
        profile={
            "name": "openai_responses_native",
            "carrier": "responses_items",
            "history_policy": "provider_state",
            "strict": True,
            "controls": {},
        },
    )
    responses = OpenAICompatibleProvider({"api_key": "test"}, responses_route)
    reasoning_item = {
        "type": "reasoning",
        "id": "rs_1",
        "encrypted_content": "ciphertext",
        "summary": [],
    }
    function_item = {
        "type": "function_call",
        "call_id": "call_1",
        "name": "lookup",
        "arguments": "{\"q\":\"x\"}",
    }
    _, responses_input = responses._convert_messages_to_responses_input([
        {
            "role": "assistant",
            "content": "",
            "model_state_items": [
                {
                    "route_id": responses_route["route_id"],
                    "index": 0,
                    "native_payload": reasoning_item,
                },
            ],
            "tool_calls": [{
                "id": "call_1",
                "type": "function",
                "function": {"name": "lookup", "arguments": "{\"q\":\"x\"}"},
            }],
        },
        {
            "role": "tool",
            "content": "result",
            "tool_call_id": "call_1",
        },
    ])
    assert responses_input == [
        reasoning_item,
        function_item,
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": "result",
        },
    ]

    anthropic_route = route(
        "anthropic_messages",
        route_id="gateway:claude:messages",
    )
    anthropic = AnthropicProvider({"api_key": "test"}, anthropic_route)
    blocks = [
        {"type": "thinking", "thinking": "private", "signature": "signed"},
        {
            "type": "tool_use",
            "id": "toolu_1",
            "name": "lookup",
            "input": {"q": "x"},
        },
    ]
    _, anthropic_messages = anthropic._convert_messages([
        {
            "role": "assistant",
            "content": "",
            "model_state_items": [{
                "route_id": anthropic_route["route_id"],
                "index": 0,
                "kind": "assistant_message",
                "native_payload": {
                    "role": "assistant",
                    "content": blocks,
                },
                "state_payload": {
                    "role": "assistant",
                    "layout": [
                        {"state": blocks[0]},
                        {"tool_call_id": "toolu_1"},
                    ],
                },
            }],
            "tool_calls": [{
                "id": "toolu_1",
                "type": "function",
                "function": {"name": "lookup", "arguments": "{\"q\":\"x\"}"},
            }],
        },
        {
            "role": "tool",
            "content": "result",
            "tool_call_id": "toolu_1",
        },
    ])
    assert anthropic_messages[0]["content"] == blocks
    assert anthropic_messages[1]["content"][0]["tool_use_id"] == "toolu_1"

    _, semantic_tool_messages = anthropic._convert_messages([
        {
            "role": "assistant",
            "content": "",
            "model_state_items": [{
                "route_id": anthropic_route["route_id"],
                "index": 0,
                "kind": "assistant_message",
                "native_payload": {
                    "role": "assistant",
                    "content": [{
                        "type": "tool_use",
                        "id": "call-live",
                        "name": "lookup",
                        "input": {},
                    }],
                },
            }],
            "tool_calls": [{
                "id": "call-live",
                "type": "function",
                "function": {"name": "lookup", "arguments": "{}"},
            }],
        },
        {"role": "tool", "content": "result", "tool_call_id": "call-live"},
    ])
    assert semantic_tool_messages[0]["content"][0]["type"] == "tool_use"
    assert semantic_tool_messages[0]["content"][0]["name"] == "lookup"
    assert semantic_tool_messages[1]["content"][0]["tool_use_id"] == "call-live"

    gemini_route = route(
        "gemini_generate_content",
        route_id="gateway:gemini:generate",
    )
    gemini = GeminiProvider({"api_key": "test"}, gemini_route)
    signed_part = {
        "functionCall": {"id": "call_1", "name": "lookup", "args": {"q": "x"}},
        "thoughtSignature": "signed-thought",
    }
    _, gemini_messages = gemini._convert_messages([
        {
            "role": "assistant",
            "content": "",
            "model_state_items": [{
                "route_id": gemini_route["route_id"],
                "index": 0,
                "kind": "assistant_message",
                "native_payload": {
                    "role": "model",
                    "parts": [signed_part],
                },
            }],
            "tool_calls": [{
                "id": "call_1",
                "type": "function",
                "function": {"name": "lookup", "arguments": "{\"q\":\"x\"}"},
            }],
        },
        {
            "role": "tool",
            "name": "lookup",
            "tool_call_id": "call_1",
            "content": "{\"value\":1}",
        },
    ])
    assert gemini_messages[0]["parts"][0] == signed_part
    assert gemini_messages[1]["parts"][0]["functionResponse"]["name"] == "lookup"
    assert gemini_messages[1]["parts"][0]["functionResponse"]["id"] == "call_1"


def test_chat_reasoning_profiles_control_history_and_native_fields():
    assistant = {
        "role": "assistant",
        "content": "answer",
        "reasoning_content": "private",
        "tool_calls": [{
            "id": "call_1",
            "type": "function",
            "function": {"name": "lookup", "arguments": "{}"},
        }],
    }

    kimi_route = route(
        "openai_chat_completions",
        route_id="gateway:kimi:chat",
        profile={
            "name": "kimi_preserved_all",
            "carrier": "chat_reasoning_content",
            "history_policy": "all_assistant_messages",
            "strict": True,
            "controls": {"effort_field": "reasoning_effort"},
        },
    )
    kimi = OpenAICompatibleProvider({"api_key": "test"}, kimi_route)
    messages = [
        {
            "role": "assistant",
            "content": "earlier",
            "reasoning": "earlier-private",
            "model_route_id": kimi_route["route_id"],
        },
        {
            "role": "assistant",
            "content": "answer",
            "reasoning": "private",
            "tool_calls": assistant["tool_calls"],
            "model_route_id": kimi_route["route_id"],
        },
    ]
    assert kimi._convert_messages(messages)[0]["reasoning_content"] == "earlier-private"
    assert kimi._convert_messages(messages)[1] == assistant

    tool_reasoning_route = route(
        "openai_chat_completions",
        route_id="gateway:deepseek:chat",
        profile={
            "name": "deepseek_tool_reasoning",
            "carrier": "chat_reasoning_content",
            "history_policy": "tool_assistant_messages",
            "strict": True,
            "controls": {},
        },
    )
    tool_reasoning = OpenAICompatibleProvider(
        {"api_key": "test"},
        tool_reasoning_route,
    )
    tool_reasoning_messages = deepcopy(messages)
    for message in tool_reasoning_messages:
        message["model_route_id"] = tool_reasoning_route["route_id"]
    converted_tool_reasoning = tool_reasoning._convert_messages(
        tool_reasoning_messages
    )
    assert "reasoning_content" not in converted_tool_reasoning[0]
    assert converted_tool_reasoning[1]["reasoning_content"] == "private"

    # 带 tool_calls 但 reasoning 缺失/路由不一致时，必须回传空 reasoning_content，
    # 否则 DeepSeek 思考模式上游返回 400。
    degraded_messages = deepcopy(messages[1:])
    degraded_messages[0]["model_route_id"] = tool_reasoning_route["route_id"]
    degraded_messages[0]["reasoning"] = None
    converted_degraded = tool_reasoning._convert_messages(degraded_messages)
    assert converted_degraded[0]["reasoning_content"] == ""
    degraded_messages[0]["model_route_id"] = "gateway:other:chat"
    degraded_messages[0]["reasoning"] = "private"
    converted_degraded = tool_reasoning._convert_messages(degraded_messages)
    assert converted_degraded[0]["reasoning_content"] == ""

    qwen_route = route(
        "openai_chat_completions",
        route_id="gateway:qwen:chat",
        profile={
            "name": "qwen_chat_display_only",
            "carrier": "chat_reasoning_content",
            "history_policy": "drop",
            "strict": False,
            "controls": {"thinking_style": "qwen"},
        },
    )
    qwen = OpenAICompatibleProvider({"api_key": "test"}, qwen_route)
    qwen_messages = deepcopy(messages[1:])
    qwen_messages[0]["model_route_id"] = qwen_route["route_id"]
    assert "reasoning_content" not in qwen._convert_messages(qwen_messages)[0]

    zai_route = route(
        "openai_chat_completions",
        route_id="gateway:glm:chat",
        profile={
            "name": "zai_preserved",
            "carrier": "chat_reasoning_content",
            "history_policy": "all_assistant_messages",
            "strict": True,
            "controls": {"thinking_style": "zai"},
        },
    )
    zai = OpenAICompatibleProvider({"api_key": "test"}, zai_route)
    enabled = zai._build_chat_request_kwargs(
        model="glm",
        messages=[],
        stream=True,
        max_tokens=None,
        temperature=None,
        top_p=None,
        extra_kwargs={},
        thinking_enabled=True,
    )
    disabled = zai._build_chat_request_kwargs(
        model="glm",
        messages=[],
        stream=True,
        max_tokens=None,
        temperature=None,
        top_p=None,
        extra_kwargs={},
        thinking_enabled=False,
    )
    assert enabled["thinking"] == {
        "type": "enabled",
        "clear_thinking": False,
    }
    assert disabled["thinking"] == {
        "type": "disabled",
        "clear_thinking": True,
    }


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("thinking_enabled", [False, True])
@pytest.mark.parametrize("model", ["deepseek-flash", "deepseek-v4-pro", "mimo-v2.6-pro", "qwen4-max"])
def test_chat_models_send_controls_and_preserve_all_reasoning(streaming, thinking_enabled, model):
    from backend.core.model.model_metadata import resolve_route

    class Provider(OpenAICompatibleProvider):
        def _request_json(self, path, body):
            self.body = body
            return {"choices": [{"message": {"content": "完成"}}]}

        async def _iter_sse_events(self, path, body, *, stream_controller=None):
            self.body = body
            yield {"choices": [{"delta": {"content": "完成"}, "finish_reason": "stop"}]}

    model_route = resolve_route("gateway", model)
    provider = Provider({"api_key": "test", "model_transport": DEFAULT_MODEL_TRANSPORT}, model_route)
    messages = [
        {"role": "assistant", "content": "第一轮回答", "reasoning": "第一轮推理",
         "model_route_id": model_route["route_id"]},
        {"role": "user", "content": "查阅文件后继续"},
        {"role": "assistant", "content": "", "reasoning": "第二轮推理",
         "model_route_id": model_route["route_id"], "tool_calls": [{
             "id": "call_read", "type": "function",
             "function": {"name": "read", "arguments": '{"path":"value.txt"}'},
         }]},
        {"role": "tool", "tool_call_id": "call_read", "content": "81"},
    ]
    kwargs = {"model": model, "messages": messages,
              "thinking_enabled": thinking_enabled, "tools": [{"type": "function", "function": {
                  "name": "read", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
              }}]}
    if model_route["capabilities"]["reasoning_effort"]:
        kwargs["reasoning_effort"] = "low"
    if streaming:
        async def collect():
            return [chunk async for chunk in provider.generate_response_stream(**kwargs)]
        chunks = asyncio.run(collect())
        assert chunks[-1]["status"] == StreamStatus.COMPLETE
    else:
        assert provider.generate_response(**kwargs)[0] == "完成"
    if model == "qwen4-max":
        assert provider._clean_payload(provider.body)["enable_thinking"] is thinking_enabled
    else:
        assert provider.body["thinking"] == {"type": "enabled" if thinking_enabled else "disabled"}
    if model.startswith("deepseek") or (model == "qwen4-max" and thinking_enabled):
        assert provider.body["reasoning_effort"] == "low"
    else:
        assert "reasoning_effort" not in provider.body
    assistants = [message for message in provider.body["messages"] if message["role"] == "assistant"]
    if thinking_enabled:
        assert [message["reasoning_content"] for message in assistants] == ["第一轮推理", "第二轮推理"]
    else:
        assert all("reasoning_content" not in message for message in assistants)


@pytest.mark.parametrize(("model", "effort", "thinking_enabled", "expected"), [
    ("gemini-4-argon", "high", None, {"thinkingLevel": "high"}),
    ("gemini-4-carbon", "medium", None, {"thinkingLevel": "medium"}),
    ("gemini-4-neon", "xhigh", None, {"thinkingLevel": "xhigh"}),
    ("gemini-4-hydrogen", "xhigh", None, {"thinkingLevel": "xhigh"}),
    ("gemini-3.8-flash", "medium", None, {"thinkingLevel": "medium"}),
    ("gemini-3.5-flash-lite", "minimal", None, {"thinkingLevel": "minimal"}),
    ("gemini-4-argon", None, None, None),
    ("gemini-2.5-flash", "high", True, {"thinkingBudget": 24576}),
    ("gemini-2.5-flash", None, True, {"thinkingBudget": -1}),
    ("gemini-2.5-flash", None, False, {"thinkingBudget": 0}),
])
def test_gemini_request_uses_metadata_thinking_controls(model, effort, thinking_enabled, expected):
    from backend.core.model.model_metadata import resolve_route

    provider = GeminiProvider({"api_key": "test"}, resolve_route("gateway", model))
    body = provider._build_body(
        messages=[{"role": "user", "content": "你好"}],
        max_tokens=4096,
        temperature=None,
        top_p=None,
        reasoning_effort=effort,
        thinking_enabled=thinking_enabled,
        extra_kwargs={},
    )

    assert body["generationConfig"].get("thinkingConfig") == expected
    assert body["generationConfig"]["maxOutputTokens"] == 4096


def test_responses_replay_native_items_once_after_sqlite_restart(tmp_path):
    persistence = SQLitePersistence(tmp_path / "sqlite")
    persistence.initialize()
    repository = ChatRepository(persistence)
    conversation_id = repository.create_conversation("native state")
    node_id = repository.create_node(conversation_id, parent_id=None)
    payload = {
        "type": "reasoning",
        "encrypted_content": "opaque" * 5_000,
        "unknown_provider_field": {"nested": True},
    }
    native = [
        payload,
        {"type": "message", "role": "assistant", "phase": "commentary",
         "content": [{"type": "output_text", "text": "checking"}]},
        {"type": "function_call", "id": "fc_1", "call_id": "call_1",
         "name": "lookup", "arguments": "{}", "namespace": "chattree"},
    ]
    asyncio.run(commit_records(repository, conversation_id, node_id, [
        message_record("assistant", "checking", model_route_id="gateway:gpt:responses", round_index=0,
                       model_state_items=[{"kind": item["type"], "payload": item} for item in native]),
    ]))

    reopened = ChatRepository(SQLitePersistence(tmp_path / "sqlite"))
    reopened.persistence.initialize()
    items = model_state_items_by_node(
        reopened,
        conversation_id,
        [node_id],
    )[node_id]
    adapter = OpenAICompatibleProvider({}, route("openai_responses", route_id="gateway:gpt:responses"))
    calls = [{"id": call_id, "function": {"name": "lookup", "arguments": "{}"}} for call_id in ("call_1", "call_2")]
    _, replay = adapter._convert_messages_to_responses_input([
        {"role": "assistant", "content": "checking", "model_state_items": items, "tool_calls": calls},
        {"role": "tool", "tool_call_id": "call_1", "content": "one"},
        {"role": "tool", "tool_call_id": "call_2", "content": "two"},
    ])
    assert replay == [
        *native,
        {"type": "function_call", "call_id": "call_2", "name": "lookup", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call_1", "output": "one"},
        {"type": "function_call_output", "call_id": "call_2", "output": "two"},
    ]


def test_gemini_native_tool_state_survives_sqlite_restart(tmp_path):
    gemini_route = route("gemini_generate_content")
    signed_part = {
        "functionCall": {"id": "call_1", "name": "lookup", "args": {"q": "original"}},
        "thoughtSignature": "signed-thought",
    }
    thought_part = {"text": "private", "thought": True}
    native = {"role": "model", "parts": [
        thought_part, {"text": "original answer"}, signed_part,
    ]}
    persistence = SQLitePersistence(tmp_path / "sqlite")
    persistence.initialize()
    repository = ChatRepository(persistence)
    conversation_id = repository.create_conversation("Gemini restart")
    node_id = repository.create_node(conversation_id, parent_id=None)
    asyncio.run(commit_records(repository, conversation_id, node_id, [
        message_record("assistant", "current answer", model_route_id=gemini_route["route_id"],
                       round_index=0, model_state_items=[{"kind": "assistant_message", "payload": native}]),
    ]))

    reopened = ChatRepository(SQLitePersistence(tmp_path / "sqlite"))
    reopened.persistence.initialize()
    states = model_state_items_by_node(reopened, conversation_id, [node_id])[node_id]
    provider = GeminiProvider({"api_key": "test"}, gemini_route)
    _, converted = provider._convert_messages([
        {"role": "assistant", "content": "current answer", "model_state_items": states, "tool_calls": [{
            "id": "call_1", "function": {"name": "lookup", "arguments": '{"q":"current"}'},
        }]},
        {"role": "tool", "tool_call_id": "call_1", "name": "lookup", "content": "result"},
    ])

    assert converted == [
        {"role": "model", "parts": [thought_part, {"text": "current answer"}, {
            "functionCall": {"id": "call_1", "name": "lookup", "args": {"q": "current"}},
            "thoughtSignature": "signed-thought",
        }]},
        {"role": "user", "parts": [{"functionResponse": {
            "id": "call_1", "name": "lookup", "response": {"result": "result"},
        }}]},
    ]
    assert states[0]["native_payload"] == native


@pytest.mark.parametrize("extension", [None, {"google": {"thought_signature": "opaque-signature"}}])
def test_chat_tool_extensions_survive_stream_and_sqlite_restart(tmp_path, extension):
    chat_route = route("openai_chat_completions")
    chat_route["reasoning_profile"]["controls"] = {"effort_field": "reasoning_effort"}
    provider = OpenAICompatibleProvider({"model_transport": DEFAULT_MODEL_TRANSPORT}, chat_route)
    calls = [
        {
            "id": f"call_{i}", "type": "function",
            "function": {"name": "lookup", "arguments": json.dumps({"q": value}, ensure_ascii=False, separators=(",", ":"))},
        }
        for i, value in enumerate(["甲", "乙"])
    ]

    async def responses(_path, body, **_kwargs):
        assert body["reasoning_effort"] == "high"
        yield {"choices": [{"delta": {"tool_calls": [
            {**deepcopy(call), "index": i, "function": {"name": "lookup", "arguments": '{"q":'}}
            for i, call in enumerate(calls)
        ]}}]}
        yield {"choices": [{"delta": {"tool_calls": [
            {"index": i, "function": {"arguments": call["function"]["arguments"][5:]}}
            for i, call in enumerate(calls)
        ]}}]}
        # 扩展可以在参数完整之后才到达；并行调用只有第 1 个带签名。
        if extension is not None:
            yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "extra_content": deepcopy(extension)}]}}]}
        yield {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}

    provider._iter_sse_events = responses

    async def collect():
        return [chunk async for chunk in provider.generate_response_stream("model", [], reasoning_effort="high")]

    chunks = asyncio.run(collect())
    public = next(chunk["tool_calls"] for chunk in chunks if chunk.get("event_type") == "tool_calls_committed")
    assert public == calls
    outputs = [chunk["output_item"] for chunk in chunks if chunk.get("event_type") == "model_output_item"]
    assert bool(outputs) == (extension is not None)
    assert chunks[-1]["metadata"]["finish_reason"] == "tool_calls"

    persistence = SQLitePersistence(tmp_path / "sqlite")
    persistence.initialize()
    repository = ChatRepository(persistence)
    conversation_id = repository.create_conversation("兼容接口续接")
    node_id = repository.create_node(conversation_id, parent_id=None)
    asyncio.run(commit_records(repository, conversation_id, node_id, [
        message_record("assistant", "正在查询。", model_route_id=chat_route["route_id"], round_index=0,
                       model_state_items=[{"kind": item["kind"], "payload": item["native_payload"]} for item in outputs]),
    ]))
    reopened = ChatRepository(SQLitePersistence(tmp_path / "sqlite"))
    reopened.persistence.initialize()
    states = model_state_items_by_node(reopened, conversation_id, [node_id]).get(node_id, [])
    expected = deepcopy(calls)
    if extension is not None:
        expected[0]["extra_content"] = extension
        assert states[0]["native_payload"] == {"tool_calls": [{"id": "call_0", "extra_content": extension}]}
    message = {"role": "assistant", "content": "", "tool_calls": public, "model_state_items": states}
    original = deepcopy(message)
    assert provider._convert_messages([{**message, "model_state_items": outputs}])[0]["tool_calls"] == expected
    assert provider._convert_messages([message])[0]["tool_calls"] == expected
    assert message == original
    other = OpenAICompatibleProvider({}, route("openai_chat_completions", route_id="other-route"))
    assert other._convert_messages([message])[0]["tool_calls"] == calls


def test_restarted_chat_rebuilds_protocol_view_from_native_items(tmp_path):
    chat_route = route(
        "openai_chat_completions",
        route_id="gateway:kimi:fixed-route",
        profile={
            "name": "kimi_preserved_all",
            "carrier": "chat_reasoning_content",
            "history_policy": "all_assistant_messages",
            "strict": True,
            "controls": {},
        },
    )

    class Provider:
        def __init__(self):
            self.route = chat_route
            self.calls = []

        async def generate_response_stream(
            self,
            model,
            messages,
            stream_controller=None,
            **_kwargs,
        ):
            self.calls.append(deepcopy(messages))
            call_index = len(self.calls)
            yield StreamChunk(
                status=StreamStatus.CONTENT,
                event_type="reasoning_delta",
                text=f"private-{call_index}",
            )
            yield StreamChunk(
                status=StreamStatus.CONTENT,
                content=None,
                event_type="content_delta",
                text=f"answer-{call_index}",
                tokens_used=1,
            )
            yield StreamChunk(
                status=StreamStatus.COMPLETE,
                metadata={"finish_reason": "stop"},
                content=None,
                tokens_used=1,
                usage_info={
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "total_tokens": 2,
                    "source": "test",
                    "raw": {},
                },
            )

    class Manager:
        model_list = {"gateway": ["kimi"]}

        def __init__(self, provider):
            self.provider = provider

        def get_route(self, provider_id, model_id):
            return chat_route

        def get_model(self, provider_id, model_id, is_async=False):
            return self.provider

        def get_model_metadata(self, provider_id, model_id):
            return {
                **chat_route["capabilities"],
                "reasoning_profile": chat_route["reasoning_profile"],
            }

    async def drain(stream):
        async for _ in stream:
            pass

    persistence = SQLitePersistence(tmp_path / "sqlite")
    persistence.initialize()
    provider = Provider()
    storage = ChatStorage(str(tmp_path / "conversations"))
    prompts = PromptStorage(str(tmp_path / "prompts"))
    first_manager = ChatManager(
        Manager(provider),
        storage,
        prompts,
        chat_repository=ChatRepository(persistence),
        run_manager=RunManager(repository=SQLiteRunRepository(persistence)),
    )
    conversation = first_manager.create_conversation("restart")
    asyncio.run(drain(stream_run(first_manager,
        conversation.metadata["id"],
        "first",
        model_id="kimi",
        provider_id="gateway",
        parent_node_id=conversation.current_node_id,
    )))

    reopened = SQLitePersistence(tmp_path / "sqlite")
    reopened.initialize()
    second_manager = ChatManager(
        Manager(provider),
        storage,
        prompts,
        chat_repository=ChatRepository(reopened),
        run_manager=RunManager(repository=SQLiteRunRepository(reopened)),
    )
    restored = second_manager.get_conversation(conversation.metadata["id"])
    asyncio.run(drain(stream_run(second_manager,
        conversation.metadata["id"],
        "second",
        model_id="kimi",
        provider_id="gateway",
        parent_node_id=restored.current_node_id,
    )))

    records = [
        record
        for run in SQLiteRunRepository(reopened).list_runs(conversation.metadata["id"])
        for record in SQLiteRunRepository(reopened).read_records(run["run_id"])
        if record["record_type"] == "message_committed" and record["role"] == "assistant"
    ]
    assert any(
        record["content"]["inline"] == "answer-1"
        and record["reasoning"]["inline"] == "private-1"
        for record in records
    )
    assert all(record.get("model_state_items", []) == [] for record in records)

    prior_assistant = next(
        message
        for message in provider.calls[1]
        if message.get("role") == "assistant"
        and message.get("model_route_id")
    )
    adapter = OpenAICompatibleProvider({"api_key": "test"}, chat_route)
    replayed = adapter._convert_messages([prior_assistant])
    assert replayed == [{
        "role": "assistant",
        "content": "answer-1",
        "reasoning_content": "private-1",
    }]


def test_proxy_forwards_native_protocol_without_semantic_conversion(monkeypatch):
    monkeypatch.setenv("CHATTREE_PROXY_TOKEN", "native-forwarding-test")
    sent = {}

    class Adapter:
        route = {"endpoint": "/responses"}

        def _url(self, path):
            return f"https://upstream.example{path}"

        def _headers(self, stream=False):
            return {
                "authorization": "Bearer upstream",
                "content-type": "application/json",
                "accept": "text/event-stream" if stream else "application/json",
            }

    class Manager:
        model_list = {"gateway": ["gpt-edge"]}

        def get_route(self, provider_id, model_id):
            return {
                "route_id": "gateway:gpt:responses",
                "provider_id": provider_id,
                "model_id": model_id,
                "protocol": "openai_responses",
                "endpoint": "/responses",
            }

        def get_model(self, provider_id, model_id, is_async=False):
            return Adapter()

    class Response:
        status_code = 207
        headers = {
            "content-type": "text/event-stream",
            "x-request-id": "req_upstream",
        }

        async def aiter_raw(self):
            yield b"data: first\n\n"
            yield b"data: second\n\n"

        async def aclose(self):
            sent["response_closed"] = True

    class Client:
        def __init__(self, *args, **kwargs):
            sent["client_kwargs"] = kwargs

        def build_request(self, method, url, headers, content):
            sent.update({
                "method": method,
                "url": url,
                "headers": headers,
                "content": content,
            })
            return object()

        async def send(self, request, stream=False):
            sent["stream"] = stream
            return Response()

        async def aclose(self):
            sent["client_closed"] = True

    monkeypatch.setattr(openai_proxy.httpx, "AsyncClient", Client)
    app = FastAPI()
    app.include_router(openai_proxy.router)
    app.dependency_overrides[get_model_manager] = lambda: Manager()
    body = {
        "model": "gateway/gpt-edge",
        "input": [{"role": "user", "content": "hello"}],
        "include": ["reasoning.encrypted_content"],
        "store": False,
        "stream": True,
        "unknown": {"keep": True},
    }

    response = TestClient(app).post(
        "/proxy/v1/responses?compat=exact",
        json=body,
        headers={"OpenAI-Beta": "responses=v1", "Authorization": "Bearer native-forwarding-test"},
    )

    assert response.status_code == 207
    assert response.content == b"data: first\n\ndata: second\n\n"
    assert response.headers["x-request-id"] == "req_upstream"
    assert sent["url"] == "https://upstream.example/responses?compat=exact"
    assert sent["headers"]["openai-beta"] == "responses=v1"
    assert sent["headers"]["authorization"] == "Bearer upstream"
    forwarded = json.loads(sent["content"])
    assert forwarded == {**body, "model": "gpt-edge"}
    assert sent["stream"] is True
    assert sent["response_closed"] is True
    assert sent["client_closed"] is True


@pytest.mark.parametrize("protocol", [item.value for item in ModelProtocol])
def test_standalone_tool_context_preserves_source_in_native_protocols(protocol):
    message = {
        "role": "tool", "name": "notify_main_conversation", "subtype": "delegation", "content": "保留 <约束> & 原文",
        "source_conversation_id": "side-thread", "source_run_id": "side-run",
    }
    if protocol in {ModelProtocol.OPENAI_CHAT_COMPLETIONS.value, ModelProtocol.OPENAI_RESPONSES.value}:
        provider = OpenAICompatibleProvider({}, route(protocol))
        if protocol == ModelProtocol.OPENAI_RESPONSES.value:
            _, items = provider._convert_messages_to_responses_input([message])
            assert items[0]["type"] == "function_call_output"
            assert items[0]["name"] == message["name"]
            assert "call_id" not in items[0]
            content = items[0]["output"]
        else:
            items = provider._convert_messages([message])
            assert items[0]["role"] == "assistant"
            assert "tool_call_id" not in items[0]
            content = items[0]["content"]
    elif protocol == ModelProtocol.ANTHROPIC_MESSAGES.value:
        _, items = AnthropicProvider({}, route(protocol))._convert_messages([message])
        assert items[-1]["role"] == "user"
        content = items[0]["content"]
    else:
        _, items = GeminiProvider({}, route(protocol))._convert_messages([message])
        assert items[0]["role"] == "model"
        content = items[0]["parts"][0]["text"]
    from xml.etree.ElementTree import fromstring
    context = fromstring(content)
    assert context.tag == "codex_delegation"
    assert context.findtext("source_thread_id") == "side-thread"
    assert context.findtext("source_run_id") == "side-run"
    assert context.findtext("input") == message["content"]
