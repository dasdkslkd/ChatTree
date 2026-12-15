from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.core.prompts import PromptBuilder, PromptBuildRequest
from backend.core.prompts import types as prompt_types


@pytest.mark.parametrize("custom_mode, offset_minutes, expected_zone", [
    ("override", 480, "UTC+8"),
    ("append", 0, "UTC+0"),
    ("override", -210, "UTC-3:30"),
    ("append", 345, "UTC+5:45"),
])
def test_request_time_formats_each_new_clock_reading(monkeypatch, custom_mode, offset_minutes, expected_zone):
    now = datetime(2026, 11, 13, 23, 59, 59, tzinfo=timezone(timedelta(minutes=offset_minutes)))
    monkeypatch.setattr(prompt_types, "datetime", SimpleNamespace(now=lambda: SimpleNamespace(astimezone=lambda: now)))
    context = prompt_types.RuntimePromptContext(name="main", content="运行时上下文")
    request = PromptBuildRequest(
        base_messages=[{"role": "user", "content": "现在几点？"}],
        runtime_context=context,
        custom_system_prompt="自定义提示词",
        custom_system_prompt_mode=custom_mode,
    )
    for expected in ("2026-11-13 23:59:59", "2026-11-14 00:00:00"):
        history = PromptBuilder().build(request)
        messages = [*history, prompt_types.request_time_message()]
        runtime_messages = [
            message for message in messages
            if (message.get("metadata") or {}).get("runtime_context") == "main"
        ]
        assert len(runtime_messages) == 1
        assert runtime_messages[0]["role"] == "system"
        assert runtime_messages[0]["content"] == "运行时上下文"
        assert messages[:-1] == history
        assert messages[-1]["content"] == f"本次请求发送时间：{expected} {expected_zone}"
        assert messages[-2] == {"role": "user", "content": "现在几点？"}
        now += timedelta(seconds=1)
    assert context.content == "运行时上下文"


@pytest.mark.parametrize("protocol", [
    "openai_chat_completions", "openai_responses", "anthropic_messages", "gemini_generate_content",
])
def test_request_time_stays_after_history_and_tool_results(protocol):
    from copy import deepcopy
    import json
    from backend.core.model.providers.openai_compatible import OpenAICompatibleProvider
    from backend.core.model.providers.anthropic_provider import AnthropicProvider
    from backend.core.model.providers.gemini_provider import GeminiProvider
    from model_route_support import fake_model_route

    route = fake_model_route()
    route["protocol"] = protocol
    route["reasoning_profile"]["history_policy"] = "all_assistant_messages"
    history = [
        {"role": "system", "content": "固定指令"},
        {"role": "user", "content": [{"type": "text", "text": "读取文件"}]},
        {"role": "assistant", "content": "", "reasoning": "先读取文件", "tool_calls": [
            {"id": "read-1", "type": "function", "function": {"name": "read", "arguments": "{}"}},
        ]},
        {"role": "tool", "name": "read", "tool_call_id": "read-1", "content": '{"text":"文件内容"}'},
    ]
    original = deepcopy(history)
    first = prompt_types.request_time_message()
    second = deepcopy(first)
    second["content"] = "本次请求发送时间：2026-11-15 00:00:00 UTC+8"
    if protocol.startswith("openai"):
        provider = OpenAICompatibleProvider({}, route)
        convert = (provider._convert_messages if protocol == "openai_chat_completions"
                   else lambda messages: provider._convert_messages_to_responses_input(messages)[1])
        old = convert([*history, first])
        new = convert([*history, second])
        assert old[:-1] == new[:-1] == convert(history)
        assert new[-1]["role"] in {"system", "developer"}
        assert sum(item.get("role") == "user" for item in new) == 1
    else:
        provider = (AnthropicProvider if protocol == "anthropic_messages" else GeminiProvider)({}, route)
        system, old = provider._convert_messages([*history, first])
        next_system, new = provider._convert_messages([*history, second])
        _, baseline = provider._convert_messages(history)
        assert system == next_system == "固定指令"
        blocks = "content" if protocol == "anthropic_messages" else "parts"
        assert old[:-1] == new[:-1] == baseline[:-1]
        assert old[-1][blocks][:-1] == new[-1][blocks][:-1] == baseline[-1][blocks]
    assert first["content"] in json.dumps(old, ensure_ascii=False)
    assert second["content"] in json.dumps(new, ensure_ascii=False)
    assert history == original
