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
def test_runtime_time_is_generated_for_each_request(monkeypatch, custom_mode, offset_minutes, expected_zone):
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
        messages = PromptBuilder().build(request)
        runtime_messages = [
            message for message in messages
            if (message.get("metadata") or {}).get("runtime_context") == "main"
        ]
        assert len(runtime_messages) == 1
        assert runtime_messages[0]["role"] == "system"
        assert runtime_messages[0]["content"] == f"运行时上下文\n本次请求发送时间：{expected} {expected_zone}"
        assert messages[-1] == {"role": "user", "content": "现在几点？"}
        now += timedelta(seconds=1)
    assert context.content == "运行时上下文"
