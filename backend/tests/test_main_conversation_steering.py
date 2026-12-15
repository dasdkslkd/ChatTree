"""真实请求验证主对话引导、工具闭合和持久化时间线。"""
import asyncio
import json
import os
import sys
import threading
from time import monotonic

import pytest

from backend.core.config.types import StreamController
from backend.core.tools.code import ReadFileTool
from backend.tests.test_mock_provider_http_v3 import (
    http_v3_runtime, _create_conversation, _start_run, _wait_finished, _wait_value, _records, _stream_events,
)
from mock_provider.scripts import Content, Delay, Finish, SCENARIOS, ToolCall


def _steer(runtime, conversation_id, run_id, message_id, content):
    return runtime.client.post(f"/api/v1/conversations/{conversation_id}/messages/steer", json={
        "expected_run_id": run_id, "message_id": message_id, "content": content,
    })


def test_steering_preempts_response_and_preserves_live_and_saved_order(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    monkeypatch.setitem(SCENARIOS, "test_steer_long", {
        0: [Content("原方向的输出"), Delay(30), Finish("stop")],
    })
    run = _start_run(runtime, conversation, "test_steer_long", "main-steer")
    _wait_value(lambda: any(event.get("text") == "原方向的输出" for event in runtime.run_manager.read_events(run["run_id"])))
    patches = []
    reader = threading.Thread(target=lambda: patches.extend(_stream_events(runtime, run["run_id"])))
    reader.start()
    started = monotonic()
    response = _steer(runtime, conversation["id"], run["run_id"], "guide-1", "echo:改为核对最新数据")
    assert response.status_code == 200, response.text
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    assert monotonic() - started < 8
    assert _steer(runtime, conversation["id"], run["run_id"], "guide-1", "echo:改为核对最新数据").json() == response.json()
    assert _steer(runtime, conversation["id"], run["run_id"], "guide-1", "不同内容").status_code == 409
    assert _steer(runtime, conversation["id"], run["run_id"], "guide-ended", "结束后不能引导").status_code == 409
    records = _records(runtime, run["run_id"])
    receipt = next(record for record in records if record["record_type"] == "run_input_received")
    partial = next(record for record in records if record.get("interrupted"))
    applied = next(record for record in records if record["record_type"] == "message_committed" and record["message_id"] == "guide-1")
    assert receipt["record_index"] < partial["record_index"] < applied["record_index"]
    assert applied["role"] == "user"
    assert not any(record["record_type"] == "run_stop_requested" for record in records)
    requests = runtime.mock_state.snapshot()["requests"]
    assert [message["content"] for message in requests[-1]["messages"] if message["role"] == "user"] == ["test_steer_long", "echo:改为核对最新数据"]
    saved = runtime.client.get(f"/api/v1/conversations/{conversation['id']}/transcript").json()["items"]
    assert [item["type"] for item in saved] == ["user_message", "assistant_process", "user_message", "assistant_answer"]
    assert saved[2]["input_status"] == "applied"
    assert "原方向的输出" in json.dumps(saved[1], ensure_ascii=False)
    # 真实事件订阅得到的增量终态必须与重新读取持久化历史一致。
    reader.join(5)
    assert not reader.is_alive() and patches
    emitted = {}
    order = []
    for patch in patches:
        for operation in (patch or {}).get("operations", []):
            if operation["op"] == "upsert":
                item = operation["item"]
                if item["id"] in order:
                    order.remove(item["id"])
                order.insert(operation["index"], item["id"])
                emitted[item["id"]] = item
            elif operation["op"] == "remove":
                emitted.pop(operation["id"], None)
                if operation["id"] in order:
                    order.remove(operation["id"])
    assert [emitted[key] for key in order] == saved
    assert runtime.mock_state.errors == 0


@pytest.mark.parametrize("stop_before_apply", [False, True])
def test_consecutive_steers_preserve_tool_result_order_and_target_isolation(http_v3_runtime, monkeypatch, stop_before_apply):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    other = _create_conversation(runtime)
    release = threading.Event()
    entered = threading.Event()
    original = ReadFileTool.execute
    (runtime.home / "steer.txt").write_text("工具真实结果", encoding="utf-8")

    async def held_read(self, **kwargs):
        if kwargs.get("path") == "steer.txt":
            entered.set()
            await asyncio.to_thread(release.wait, 8)
        return await original(self, **kwargs)

    monkeypatch.setattr(ReadFileTool, "execute", held_read)
    monkeypatch.setitem(SCENARIOS, "test_steer_tools", {
        0: [Content("读取中"), ToolCall("read", '{"path":"steer.txt"}'), Finish("tool_calls")],
    })
    run = _start_run(runtime, conversation, "test_steer_tools", "steer-tools")
    try:
        assert entered.wait(5)
        assert _steer(runtime, other["id"], run["run_id"], "wrong-target", "不能串对话").status_code == 409
        for index in range(8):
            response = _steer(runtime, conversation["id"], run["run_id"], f"guide-{index}", f"echo:引导 {index}")
            assert response.status_code == 200, response.text
        live = runtime.client.get(f"/api/v1/conversations/{conversation['id']}/transcript").json()["items"]
        assert len([item for item in live if item.get("input_status") == "accepted"]) == 8
        if stop_before_apply:
            response = runtime.client.post(f"/api/v1/runs/{run['run_id']}/stop")
            assert response.status_code == 200
    finally:
        release.set()
    terminal = _wait_finished(runtime, run["run_id"])
    records = _records(runtime, run["run_id"])
    applied = [record for record in records if record["record_type"] == "message_committed" and record["role"] == "user"]
    if stop_before_apply:
        assert terminal["status"] in {"stopped", "cancelled", "interrupted"}
        assert len(applied) == 1
        saved = runtime.client.get(f"/api/v1/conversations/{conversation['id']}/transcript").json()["items"]
        assert len([item for item in saved if item.get("input_status") == "unapplied"]) == 8
        return
    assert terminal["status"] == "completed"
    assert [runtime.run_manager.resolved_text(record["content"]) for record in applied[1:]] == [f"echo:引导 {index}" for index in range(8)]
    assert len([record for record in records if record["record_type"] == "tool_result_committed"]) == 1
    first, second = runtime.mock_state.snapshot()["requests"]
    for request, expected_count in ((first, 1), (second, len(applied) - 1)):
        assert sum("本次请求发送时间：" in message["content"] for message in request["messages"]) == expected_count
    assert any("工具真实结果" in str(message["content"]) for message in second["messages"] if message["role"] == "tool")
    assert runtime.mock_state.errors == 0


def test_input_interrupts_wait_without_cancelling_underlying_work():
    async def scenario():
        controller = StreamController("node", "conversation", "run")
        work_done = asyncio.Event()
        task = asyncio.create_task(work_done.wait())
        waiter = asyncio.create_task(controller.wait_with_input(asyncio.shield(task)))
        controller.input_received.set()
        assert await waiter == (True, None)
        assert not task.done()
        controller.input_received.clear()
        work_done.set()
        assert await controller.wait_with_input(asyncio.shield(task)) == (False, True)
    asyncio.run(scenario())


@pytest.mark.parametrize("background", [False, True])
def test_steering_yields_command_wait_and_keeps_command_running(http_v3_runtime, monkeypatch, background):
    runtime = http_v3_runtime
    runtime.tool_manager._command_tools_config["shell_initial_wait_seconds"] = 900
    conversation = _create_conversation(runtime)
    command = (
        f'{"& " if os.name == "nt" else ""}"{sys.executable}" -c '
        '"from pathlib import Path; import time; p=Path(\'release-steer\'); '
        'exec(\'while not p.exists(): time.sleep(0.01)\'); print(\'command-finished\')"'
    )
    monkeypatch.setitem(SCENARIOS, "test_steer_command", {
        0: [ToolCall("shell", json.dumps({"command": command, "background": background})), Finish("tool_calls")],
        1: [ToolCall("wait_command", '{"command_run_id":"{command_run_id}","timeout_seconds":900}'), Finish("tool_calls")],
    })
    run = _start_run(runtime, conversation, "test_steer_command", "steer-command", permission_mode="full_allow")
    try:
        _wait_value(lambda: any(record["record_type"] == "tool_execution_started" and record["ref"] == int(background)
                               for record in _records(runtime, run["run_id"])))
        command_run = _wait_value(lambda: next((child for child in runtime.run_manager.list_runs(conversation["id"])
                                                if child["kind"] == "command"), None))
        assert _steer(runtime, conversation["id"], run["run_id"], "guide-command", "echo:先回答新的要求").status_code == 200
        assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
        assert runtime.run_manager.get_run(command_run["run_id"])["status"] == "running"
        results = [record["output"] for record in _records(runtime, run["run_id"])
                   if record["record_type"] == "tool_result_committed"]
        assert json.loads(results[-1])["wait_interrupted"] is True
    finally:
        (runtime.home / "release-steer").write_text("继续", encoding="utf-8")
    assert _wait_finished(runtime, command_run["run_id"])["status"] == "completed"
