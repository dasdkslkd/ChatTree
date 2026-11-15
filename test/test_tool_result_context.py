import asyncio
import base64
import json
import re
import time

import pytest

from backend.core.chat.chat_manager import ChatManager
from backend.core.chat.tool_result_format import apply_round_tool_result_budget, format_persisted_tool_result
from backend.core.config.config import cfg
from backend.core.config.types import Message, Role
from backend.core.tools.code import ripgrep as code_ripgrep
from backend.core.tools.code import CodeToolConfig, ListFilesTool, ReadFileTool
from backend.core.tools.security.capabilities import ToolCapability


class FakeChatRepository:
    persistence = None


class FakeToolManager:
    def __init__(self, result="tool output"):
        self.result = result
        self.calls = []
        self.runtime_contexts = []

    async def execute_tool(self, name, arguments, workspace=None, runtime_context=None):
        self.calls.append((name, arguments))
        self.runtime_contexts.append(dict(runtime_context or {}))
        sink = runtime_context.get("tool_event_sink") if isinstance(runtime_context, dict) else None
        if callable(sink):
            sink({
                "event_type": "tool_progress",
                "status": "running",
                "progress": {"phase": "fake-tool-manager"},
            })
        return self.result

    def capabilities_for(self, name, workspace=None):
        return {ToolCapability.READ_ONLY, ToolCapability.PARALLEL_SAFE}


class DelayedToolManager:
    def __init__(self, delay=0.12, result=None):
        self.delay = delay
        self.result = result
        self.calls = []
        self.started = {}
        self.finished = {}

    async def execute_tool(self, name, arguments, workspace=None, runtime_context=None):
        self.calls.append((name, arguments))
        self.started[name] = time.perf_counter()
        await asyncio.sleep(self.delay)
        self.finished[name] = time.perf_counter()
        if self.result is not None:
            return self.result
        return json.dumps({"name": name, "arguments": arguments}, ensure_ascii=False)

    def capabilities_for(self, name, workspace=None):
        if name in {"write", "edit", "patch", "shell"}:
            return {ToolCapability.MUTATES_WORKSPACE}
        return {ToolCapability.READ_ONLY, ToolCapability.PARALLEL_SAFE}


def make_manager(tool_manager):
    manager = ChatManager.__new__(ChatManager)
    manager.tool_manager = tool_manager
    manager.tool_orchestrator = None
    manager.chat_repository = FakeChatRepository()
    return manager


def test_execute_tool_calls_preserves_raw_and_model_visible_content(monkeypatch):
    monkeypatch.setitem(cfg.data, "tools", {"max_result_length": 5})
    manager = make_manager(FakeToolManager(result="abcdefghi"))
    tool_calls = [
        {
            "id": "call-1",
            "type": "function",
            "function": {"name": "grep", "arguments": "{\"pattern\":\"ChatTree\"}"},
        }
    ]

    results = asyncio.run(
        manager._execute_tool_calls(tool_calls, node_id="node-1", conversation_id="conv-1")
    )

    assert len(results) == 1
    tool_msg = results[0]
    assert tool_msg["role"] == Role.TOOL
    assert tool_msg["tool_call_id"] == "call-1"
    assert tool_msg["raw_content"] == "abcdefghi"
    assert tool_msg["content"] == tool_msg["model_visible_content"]
    assert tool_msg["tool_result_id"]
    assert json.loads(tool_msg["model_visible_content"])["preview"] == "abcde"


@pytest.mark.parametrize("output_format,batch", [(kind, batch) for kind in ("raw", "numbered", "json") for batch in (False, True)])
def test_file_reads_reference_embedded_binary_and_keep_surrounding_source(tmp_path, monkeypatch, output_format, batch):
    monkeypatch.setitem(cfg.data, "tools", {"max_result_length": 100, "max_round_result_length": 120})
    encoded = base64.b64encode(bytes(range(256)) * 32).decode("ascii")
    resources = [f"data:{mime};base64,{encoded}" for mime in ("image/png", "font/woff2", "application/octet-stream")]
    source = "标题😀\n" + "\n".join(f'<item src="{uri}">保留代码</item>' for uri in resources) + "\n末行\n"
    path = tmp_path / "resources.html"
    original = source.replace("\n", "\r\n").encode("utf-8")
    path.write_bytes(original)
    arguments = {"targets": [{"path": path.name, "line_count": 5}]} if batch else {"path": path.name, "line_count": 5}
    arguments["format"] = output_format
    tool = ReadFileTool(CodeToolConfig.from_dict({"workspace_roots": [str(tmp_path)], "max_read_chars": 20}))
    raw = asyncio.run(tool.execute(**arguments))
    visible = make_manager(FakeToolManager())._model_visible_tool_message(
        Message({"content": raw}), name="read", conversation_id=None, node_id="node",
        tool_call_id="read-call", arguments=arguments,
    )
    assert visible["raw_content"] == raw
    assert path.read_bytes() == original
    refs = list(re.finditer(r"\[内嵌二进制引用 mime_type=\S+ tool_result_id=(\S+) offset=(\d+) length=(\d+)\]", visible["content"]))
    assert len(refs) == len(resources)
    restored = visible["content"]
    for ref, resource in reversed(list(zip(refs, resources))):
        assert ref[1] == visible["tool_result_id"]
        offset, length = int(ref[2]), int(ref[3])
        assert raw[offset:offset + length] == resource
        restored = restored[:ref.start()] + raw[offset:offset + length] + restored[ref.end():]
    assert restored == raw
    assert encoded not in visible["content"]
    assert len(visible["content"]) < len(raw) // 10
    json.loads(visible["content"])
    call = {"id": "read-call", "function": {"name": "read", "arguments": json.dumps(arguments)}}
    assert apply_round_tool_result_budget([visible], [call])[0]["content"] == visible["content"]


def test_binary_reference_preview_keeps_original_continuation_offset(monkeypatch):
    monkeypatch.setitem(cfg.data, "tools", {"max_result_length": 500})
    uri = "data:application/octet-stream;base64," + base64.b64encode(b"binary" * 1000).decode("ascii")
    raw = "前文😀 " + uri + " 后文" * 1000
    result = json.loads(format_persisted_tool_result(raw_result=raw, tool_result_id="original"))
    expected_offset = len("前文😀 " + uri)
    assert result["read_more"] == f'read({{"tool_result_id":"original","offset":{expected_offset}}})'
    assert result["total_chars"] == len(raw)
    assert "内嵌二进制引用" in result["preview"] and uri not in result["preview"]
    assert raw[expected_offset:].startswith(" 后文")
    # 明确回读原文时不再引用化，字符切片仍可精确恢复。
    read_output = json.dumps({"source": "tool_result", "content": uri}, ensure_ascii=False)
    restored = make_manager(FakeToolManager())._model_visible_tool_message(
        Message({"content": read_output}), name="read", conversation_id=None, node_id="node",
        tool_call_id="restore", arguments={"tool_result_id": "original", "offset": 4, "limit": len(uri)},
    )
    assert restored["content"] == read_output


def test_execute_tool_calls_runs_read_only_tools_concurrently(monkeypatch):
    monkeypatch.setitem(cfg.data, "tools", {"max_result_length": 2000})
    tool_manager = DelayedToolManager(delay=0.15)
    manager = make_manager(tool_manager)
    tool_calls = [
        {
            "id": "call-read",
            "type": "function",
            "function": {"name": "read", "arguments": "{\"path\":\"a.txt\"}"},
        },
        {
            "id": "call-search",
            "type": "function",
            "function": {"name": "grep", "arguments": "{\"query\":\"needle\"}"},
        },
    ]

    started = time.perf_counter()
    results = asyncio.run(
        manager._execute_tool_calls(tool_calls, node_id="node-1", conversation_id="conv-1")
    )
    elapsed = time.perf_counter() - started

    assert elapsed < 0.28
    assert [message["tool_call_id"] for message in results] == ["call-read", "call-search"]
    assert set(tool_manager.started) == {"read", "grep"}
    assert abs(tool_manager.started["read"] - tool_manager.started["grep"]) < 0.08


def test_execute_tool_calls_streams_lifecycle_without_heartbeat_before_batch_finishes(monkeypatch):
    monkeypatch.setitem(cfg.data, "tools", {"max_result_length": 2000})
    tool_manager = DelayedToolManager(delay=0.15)
    manager = make_manager(tool_manager)
    events = []
    tool_calls = [
        {
            "id": "call-read",
            "type": "function",
            "function": {"name": "read", "arguments": "{\"path\":\"a.txt\"}"},
        },
        {
            "id": "call-search",
            "type": "function",
            "function": {"name": "grep", "arguments": "{\"pattern\":\"needle\"}"},
        },
    ]

    async def emit_event(event):
        events.append((time.perf_counter(), event))

    async def run_case():
        task = asyncio.create_task(
            manager._execute_tool_calls(
                tool_calls,
                node_id="node-1",
                conversation_id="conv-1",
                emit_event=emit_event,
                tool_refs={"call-read": 0, "call-search": 1},
            )
        )
        await asyncio.sleep(0.04)
        event_types = [event["event_type"] for _, event in events]
        assert event_types == ["tool_execution_started", "tool_execution_started"]
        assert "tool_result_committed" not in event_types
        results = await task
        return results

    results = asyncio.run(run_case())

    assert [message["tool_call_id"] for message in results] == ["call-read", "call-search"]
    final_events = [
        event
        for _, event in events
        if event["event_type"] == "tool_result_committed"
    ]
    assert not any(event["event_type"] == "tool_progress" for _, event in events)
    assert {event["ref"] for event in final_events} == {0, 1}


def test_wait_agent_emits_one_semantic_wait_progress_without_elapsed_heartbeat(monkeypatch):
    monkeypatch.setitem(cfg.data, "tools", {"max_result_length": 2000})
    manager = make_manager(DelayedToolManager(
        delay=0.01,
        result=json.dumps({
            "runs": [{"run_id": "run-child", "status": "completed"}],
        }, separators=(",", ":")),
    ))
    events = []
    tool_call = {
        "id": "call-wait",
        "type": "function",
        "function": {
            "name": "wait_agent",
            "arguments": '{"run_ids":["run-child"],"timeout_seconds":60}',
        },
    }

    asyncio.run(manager._execute_tool_calls(
        [tool_call],
        node_id="node-1",
        conversation_id="conv-1",
        emit_event=events.append,
        tool_refs={"call-wait": 0},
    ))

    progress_events = [event for event in events if event["event_type"] == "tool_progress"]
    assert progress_events == [{
        "event_type": "tool_progress",
        "ref": 0,
        "phase": "waiting_child",
        "message": "Waiting for child run completion.",
        "data": {"child_run_ids": ["run-child"]},
    }]
    assert [event["event_type"] for event in events] == [
        "tool_progress",
        "tool_execution_started",
        "tool_result_committed",
    ]
    assert "data" not in events[-1]


def test_command_tool_result_event_keeps_one_canonical_output(monkeypatch):
    monkeypatch.setitem(cfg.data, "tools", {"max_result_length": 2000})
    command_result = json.dumps({
        "status": "completed",
        "exit_code": 0,
        "stdout": "ready\n",
        "duration_seconds": 0.1,
    }, separators=(",", ":"))
    manager = make_manager(DelayedToolManager(delay=0, result=command_result))
    events = []

    asyncio.run(manager._execute_tool_calls(
        [{
            "id": "call-shell",
            "type": "function",
            "function": {
                "name": "shell",
                "arguments": '{"command":"Write-Output ready"}',
            },
        }],
        node_id="node-1",
        conversation_id="conv-1",
        emit_event=events.append,
        tool_refs={"call-shell": 0},
    ))

    result_event = events[-1]
    assert result_event["event_type"] == "tool_result_committed"
    assert result_event["ref"] == 0
    assert result_event["status"] == "completed"
    assert result_event["output"] == command_result
    assert result_event["result_id"]


def test_execute_tool_calls_flushes_tool_sink_events_before_final_result(monkeypatch):
    monkeypatch.setitem(cfg.data, "tools", {"max_result_length": 2000})
    manager = make_manager(FakeToolManager())
    events = []
    tool_calls = [
        {
            "id": "call-read",
            "type": "function",
            "function": {"name": "read", "arguments": "{\"path\":\"a.txt\"}"},
        },
    ]

    async def emit_event(event):
        events.append(event)

    asyncio.run(
        manager._execute_tool_calls(
            tool_calls,
            node_id="node-1",
            conversation_id="conv-1",
            emit_event=emit_event,
            tool_refs={"call-read": 0},
        )
    )

    event_types = [event["event_type"] for event in events]
    sink_progress_index = next(
        index
        for index, event in enumerate(events)
        if event["event_type"] == "tool_progress"
        and event.get("phase") == "fake-tool-manager"
    )
    final_index = event_types.index("tool_result_committed")
    assert sink_progress_index < final_index


def test_execute_tool_calls_keeps_mutating_tools_as_order_barriers(monkeypatch):
    monkeypatch.setitem(cfg.data, "tools", {"max_result_length": 2000})
    tool_manager = DelayedToolManager(delay=0.08)
    manager = make_manager(tool_manager)
    tool_calls = [
        {
            "id": "call-read-before",
            "type": "function",
            "function": {"name": "read", "arguments": "{\"path\":\"before.txt\"}"},
        },
        {
            "id": "call-write",
            "type": "function",
            "function": {"name": "edit", "arguments": "{\"path\":\"out.txt\",\"content\":\"x\"}"},
        },
        {
            "id": "call-read-after",
            "type": "function",
            "function": {"name": "grep", "arguments": "{\"query\":\"after\"}"},
        },
    ]

    results = asyncio.run(
        manager._execute_tool_calls(tool_calls, node_id="node-1", conversation_id="conv-1")
    )

    assert [message["tool_call_id"] for message in results] == [
        "call-read-before",
        "call-write",
        "call-read-after",
    ]
    assert tool_manager.finished["read"] <= tool_manager.started["edit"]
    assert tool_manager.finished["edit"] <= tool_manager.started["grep"]


def test_glob_tool_sync_work_runs_off_event_loop(monkeypatch, tmp_path):
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")

    def slow_glob_rg(**kwargs):
        time.sleep(0.2)
        return ({
            "root": ".",
            "files": ["a.txt"],
            "count": 1,
            "total": 1,
            "total_known": True,
            "observed_count": 1,
            "truncated": False,
            "next_offset": None,
            "engine": "rg",
            "sort": kwargs["sort"],
            "scanned_entries": 1,
        }, None)

    monkeypatch.setattr(code_ripgrep, "_resolve_ripgrep_executable", lambda: tmp_path / "rg.exe")
    monkeypatch.setattr(code_ripgrep, "_glob_files_with_rg", slow_glob_rg)
    tool = ListFilesTool(CodeToolConfig.from_dict({
        "workspace_roots": [str(tmp_path)],
        "command_timeout_seconds": 1,
    }))

    async def run_case():
        task = asyncio.create_task(tool.execute(path="."))
        await asyncio.sleep(0.03)
        assert not task.done()
        return await task

    payload = json.loads(asyncio.run(run_case()))

    assert payload["files"][0] == "a.txt"


def test_round_result_budget_shortens_longest_model_visible_result(monkeypatch):
    monkeypatch.setitem(cfg.data, "tools", {"max_result_length": 20, "max_round_result_length": 100})
    manager = make_manager(FakeToolManager())
    messages = [
        Message(
            {
                "id": "tool-1",
                "role": Role.TOOL,
                "content": "short result",
                "model_visible_content": "short result",
                "tool_result_id": "result-short",
                "name": "tool_a",
                "tool_call_id": "call-short",
                "timestamp": 1,
            }
        ),
        Message(
            {
                "id": "tool-2",
                "role": Role.TOOL,
                "content": "L" * 120,
                "model_visible_content": "L" * 120,
                "tool_result_id": "result-long",
                "name": "tool_b",
                "tool_call_id": "call-long",
                "timestamp": 1,
            }
        ),
    ]

    budgeted = apply_round_tool_result_budget(messages, [])

    assert budgeted[0]["content"] == "short result"
    assert len(budgeted[1]["content"]) < 120
    assert "result-long" in budgeted[1]["content"]
    assert 'read({"tool_result_id":"result-long","offset":0})' in budgeted[1]["content"]
    assert budgeted[1]["raw_content"] == "L" * 120
