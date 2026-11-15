"""条目视图的分页、原文、精简及运行中更新契约。"""
import copy
import json
import os
import sys
from contextlib import nullcontext
from functools import partial
from types import SimpleNamespace

import pytest

from backend.core.tools.item_history import ItemHistory
from backend.core.tools.sidebar_tools import ReadMainConversationTool
from backend.tests.test_mock_provider_http_v3 import http_v3_runtime, _create_conversation, _start_run, _wait_finished
from mock_provider.scripts import SCENARIOS, Content, Finish, Reasoning, ToolCall, VerifyToolResult


@pytest.fixture
def history(monkeypatch):
    import backend.core.tools.item_history as module

    source, outputs, commands = {"node": []}, {}, {}
    persistence = SimpleNamespace(connect=lambda: nullcontext(None))
    def command_state(key):
        snapshot = commands[key][1]
        return {"revision": snapshot.get("revision", 0),
                "state": {"run_result": {"data": {k: snapshot[k] for k in ("exit_code", "duration_seconds") if k in snapshot}},
                          "command_output": {k: snapshot[k] for k in ("stdout", "stderr") if k in snapshot}}}

    manager = SimpleNamespace(
        chat_repository=SimpleNamespace(persistence=persistence),
        run_manager=SimpleNamespace(repository=SimpleNamespace(get_tool_result_slice=lambda _, key, **kwargs: {"content": outputs[key]}),
                                    get_run=lambda key: {**commands[key][0], "status": commands[key][1]["status"]},
                                    timeline_snapshot=command_state),
    )

    class Assembler:
        def __init__(self, _):
            self.persistence = persistence

        def _load_branch(self, *_):
            return [{"id": node} for node in source]

        def read_turns(self, _, node, streams):
            return {"data": [{"id": node, "items": copy.deepcopy(source[node])}]}

    def messages(_, __, nodes):
        return {node: [{"tool_calls": [{"id": block["tool_call_id"], "function": {"arguments": block["args_preview"]}}]}
                       for item in source[node] if item["type"] == "assistant_process"
                       for block in item["blocks"] if block["type"] == "tool_call"] for node in nodes}

    monkeypatch.setattr(module, "TranscriptAssembler", Assembler)
    monkeypatch.setattr(module, "messages_by_node", messages)

    def read(**options):
        context = {"chat_manager": manager}
        encoded = ItemHistory(context, {"id": "main", "current_node_id": next(reversed(source))}, [], []).read(options)
        assert len(encoded.encode("utf-8")) <= 8000
        return json.loads(encoded)

    return SimpleNamespace(source=source, outputs=outputs, commands=commands, read=read)


def tool(name, arguments, result=None, *, status="complete", call="call"):
    return {"type": "tool_call", "tool_name": name, "tool_call_id": call, "args_preview": json.dumps(arguments),
            "status": status, **({"tool_result_id": result} if result else {})}


def test_item_pages_preserve_long_user_messages_and_all_tool_entries_without_identifiers(history):
    user = "必须保留原文。" * 1800
    history.source["node"] = [{"type": "user_message", "content": user}, {"type": "assistant_process", "run_id": "run", "blocks": [
        {"type": "reasoning", "content": "不应出现在历史中"},
        *[tool("read", {"path": f"file-{i}.py"}, call=f"call-{i}") for i in range(37)],
    ]}]
    all_rows, options = [], {"limit": 7}
    for _ in range(30):
        page = history.read(**options)
        assert all(not any("id" in key for key in row) for row in page["items"])
        all_rows.extend(page["items"])
        if not page["page"]["more"]:
            break
        options["cursor"] = page["page"]["cursor"]
    else:
        pytest.fail("条目分页没有推进")
    assert "".join(row["user"] for row in all_rows if "user" in row) == user
    assert [row["read"] for row in all_rows if "read" in row] == [f"file-{i}.py" for i in range(37)]
    assert "不应出现在历史中" not in json.dumps(all_rows, ensure_ascii=False)


def test_commentary_is_folded_but_originals_and_tool_details_remain_readable(history):
    text = "正在核对原始证据。"
    history.source["node"] = [{"type": "assistant_process", "run_id": "run", "blocks": [
        {"type": "content", "content": "先查调用链"},
        {"type": "content", "content": text}, {"type": "content", "content": text},
        tool("edit", {"path": "logic.py", "operation": "replace", "old_text": "旧值", "new_text": "完整新值"}, "result"),
    ]}]
    history.outputs["result"] = '{"status":"success","path":"logic.py"}'
    compact = history.read()
    assert compact["items"] == [{"note": text, "repeated": 2, "folded": 1}, {"edit": "logic.py", "action": "replace"}]
    expanded = history.read(cursor=compact["page"]["cursor"], direction="current", view="detail", tool="edit", match="logic.py")
    assert expanded["items"][0]["edit"]["new_text"] == "完整新值"
    assert expanded["items"][0]["output"] == history.outputs["result"]
    notes = history.read(view="detail", kind="note")
    assert [row["note"] for row in notes["items"]] == ["先查调用链", text, text]
    history.source["node"].append({"type": "tool_approval", "id": "internal-item", "run_id": "internal-run",
                                   "tool_name": "shell", "status": "awaiting_approval", "args_preview": "run-tests"})
    event = history.read(view="detail", kind="event")["items"][0]["tool_approval"]
    assert event == {"tool_name": "shell", "status": "awaiting_approval", "args_preview": "run-tests"}


def test_incremental_reads_return_only_new_entries_and_changed_pending_work(history):
    pending = tool("read", {"path": "pending.py"}, status="running", call="pending")
    history.source["node"] = [{"type": "assistant_process", "run_id": "run", "blocks": [tool("read", {"path": "done.py"}), pending]}]
    initial = history.read()
    assert initial["items"][-1] == {"read": "pending.py", "state": "running"}
    pending["status"] = "complete"
    history.source["node"].append({"type": "assistant_answer", "content": "已完成核对"})
    changed = history.read(cursor=initial["page"]["cursor"], direction="newer", limit=1)
    assert changed["items"] == [{"read": "pending.py", "updated": True}]
    answer = history.read(cursor=changed["page"]["cursor"], direction="newer", limit=1)
    assert answer["items"] == [{"answer": "已完成核对"}]
    assert history.read(cursor=answer["page"]["cursor"], direction="newer")["items"] == []
    history.source["next"] = [{"type": "user_message", "content": "追加要求"}]
    assert history.read(cursor=answer["page"]["cursor"], direction="newer")["items"] == [{"user": "追加要求"}]


def test_command_waits_are_coalesced_and_actual_exit_and_error_are_not_duplicated(history):
    history.commands["command"] = ({"kind": "command", "conversation_id": "main", "metadata": {"command": "run-tests"}},
                                    {"status": "running"})
    history.outputs["started"] = '{"command_run_id":"command"}'
    history.outputs["waiting"] = '{"status":"running"}'
    history.source["node"] = [{"type": "assistant_process", "run_id": "run", "blocks": [
        tool("shell", {"command": "run-tests", "background": True}, "started"),
        tool("wait_command", {"command_run_id": "command"}, "waiting", call="wait1"),
        tool("wait_command", {"command_run_id": "command"}, "waiting", call="wait2"),
    ]}]
    initial = history.read()
    assert initial["items"] == [{"shell": "run-tests", "state": "running", "waits": 2}]
    history.commands["command"][1].update(status="failed", exit_code=7, duration_seconds=8.25, stderr="校验失败", error="校验失败")
    updated = history.read(cursor=initial["page"]["cursor"], direction="newer")
    assert updated["items"] == [{"shell": "run-tests", "exit": 7, "seconds": 8.2, "out": "校验失败", "waits": 2, "updated": True}]


def test_turn_selection_and_older_cursor_reuse_the_existing_branch(history):
    history.source["previous"] = history.source.pop("node")
    history.source["previous"] = [{"type": "user_message", "content": "先前要求"}]
    history.source["latest"] = [{"type": "user_message", "content": "最新要求"}]
    latest = history.read()
    older = history.read(cursor=latest["page"]["cursor"], direction="older", limit=1)
    assert older["items"] == [{"user": "先前要求"}]
    assert older["page"]["more"] is False
    with pytest.raises(ValueError, match="游标"):
        history.read(cursor="not-a-cursor")


def test_streaming_detail_changes_do_not_mix_versions_across_text_parts(history):
    history.commands["command"] = ({"kind": "command", "conversation_id": "main", "metadata": {"command": "long-work"}},
                                    {"status": "running", "stdout": "原始输出" * 4000})
    history.outputs["started"] = '{"command_run_id":"command"}'
    history.source["node"] = [{"type": "assistant_process", "run_id": "run", "blocks": [
        tool("shell", {"command": "long-work"}, "started"),
    ]}]
    first = history.read(view="detail")
    assert first["page"]["more"] and "detail" in first["items"][0]
    history.commands["command"][1]["stdout"] += "新增内容"
    with pytest.raises(ValueError, match="分段原文已更新"):
        history.read(view="detail", cursor=first["page"]["cursor"])
    reopened = history.read(view="detail", cursor=first["page"]["cursor"], direction="current")
    assert reopened["items"][0]["detail"].startswith('{"shell":"long-work"')


def test_many_live_commands_page_updates_without_copying_output_into_the_cursor(history):
    blocks = []
    for i in range(12):
        key = f"command-{i}"
        history.commands[key] = ({"kind": "command", "conversation_id": "main", "metadata": {"command": f"work-{i}"}},
                                 {"status": "running", "revision": 0})
        history.outputs[key] = json.dumps({"command_run_id": key})
        blocks.append(tool("shell", {"command": f"work-{i}"}, key, call=key))
    history.source["node"] = [{"type": "assistant_process", "run_id": "run", "blocks": blocks}]
    initial = history.read()
    for _, command in history.commands.values():
        command.update(stdout="实时输出。" * 300, revision=1)
    rows, cursor = [], initial["page"]["cursor"]
    for _ in range(6):
        page = history.read(cursor=cursor, direction="newer")
        rows.extend(page["items"])
        cursor = page["page"]["cursor"]
        if not page["page"]["more"]:
            break
    else:
        pytest.fail("运行状态更新没有推进")
    assert [row["shell"] for row in rows] == [f"work-{i}" for i in range(12)]
    assert all(row["updated"] and "实时输出" in row["out"] for row in rows)
    assert history.read(cursor=cursor, direction="newer")["items"] == []


def test_mock_history_typical_response_carries_real_execution_facts(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    parent = _create_conversation(runtime)
    (runtime.home / "normalize_labels.py").write_text("def normalize_labels(values):\n    return values\n", encoding="utf-8")
    implementation = "def normalize_labels(values):\n    return sorted({value.strip().lower() for value in values if value.strip()})\n"
    tests = "import unittest\nfrom normalize_labels import normalize_labels\nclass LabelsTest(unittest.TestCase):\n    def test_normalize(self):\n        self.assertEqual(normalize_labels([' A ', 'a', '', ' B']), ['a', 'b'])\n    def test_empty(self):\n        self.assertEqual(normalize_labels([]), [])\n"
    command = f'{"& " if os.name == "nt" else ""}"{sys.executable}" -m unittest test_labels.py -q'
    monkeypatch.setitem(SCENARIOS, "test_item_history_sample", {
        0: [Reasoning("私有思考不进入监督历史"), Content("先核对实现。"), ToolCall("read", '{"path":"normalize_labels.py"}'), Finish("tool_calls")],
        1: [Content("正在完善实现和测试。"), ToolCall("edit", json.dumps({"operation": "overwrite", "path": "normalize_labels.py", "content": implementation})), Finish("tool_calls")],
        2: [Content("正在完善实现和测试。"), ToolCall("edit", json.dumps({"operation": "create", "path": "test_labels.py", "content": tests})), Finish("tool_calls")],
        3: [ToolCall("shell", json.dumps({"command": command})), Finish("tool_calls")],
        4: [VerifyToolResult('"exit_code":0'), Content("已修复标签规范化并补充测试，2 项测试通过；等待监督者验收。"), Finish()],
    })
    runtime.mock_state.config["script"] = "test_item_history_sample"
    run = _start_run(runtime, parent, "修复标签规范化：去空白、统一小写、去重，补充测试。", "history-sample", permission_mode="full_allow")
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    sidebar = runtime.client.post(f"/api/v1/conversations/{parent['id']}/sidebar").json()
    response = runtime.client.portal.call(partial(ReadMainConversationTool().execute, view="compact", _runtime_context={
        "chat_manager": runtime.chat_manager, "conversation_id": sidebar["id"],
    }))
    result = json.loads(response)
    assert result["items"][0]["user"] == "修复标签规范化：去空白、统一小写、去重，补充测试。"
    assert next(row for row in result["items"] if "shell" in row)["exit"] == 0
    assert "私有思考" not in response
    assert runtime.mock_state.errors == 0
    print("TYPICAL_HISTORY_RESPONSE=" + response)
