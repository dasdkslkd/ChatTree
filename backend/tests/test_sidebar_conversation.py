"""通过真实请求验证侧边分叉、结构化实时历史、转达来源与临时生命周期。"""
import asyncio
import json
import threading
from types import SimpleNamespace

import httpx
import pytest

from backend.core.tools.code import ReadFileTool
from backend.core.tools.exposure import ToolExposureContext
from backend.core.tools.web_search import FetchUrlTool, WebSearchTool, WebTool
from backend.core.tools.sidebar_tools import ReadMainConversationTool, serialize_history
from backend.core.persistence.repository import ChatRepository
from backend.core.persistence.run_repository import SQLiteRunRepository
from backend.core.runs import RunStatus
from backend.tests.test_storage_performance import _message
from backend.tests.test_transcript_routes import _runtime, CHAT_METADATA
from backend.tests.test_mock_provider_http_v3 import (
    http_v3_runtime, _create_conversation, _start_run, _wait_finished, _wait_value, _records,
)
from mock_provider.scripts import Content, Delay, Finish, SCENARIOS, ToolCall, VerifyContext, VerifyToolResult


def test_sidebar_forks_reference_context_and_discards_explicitly_or_on_restart(http_v3_runtime):
    runtime = http_v3_runtime
    parent = _create_conversation(runtime)
    main = _start_run(runtime, parent, "echo:主分支已有的任务", "parent-reference")
    assert _wait_finished(runtime, main["run_id"])["status"] == "completed"
    path = f"/api/v1/conversations/{parent['id']}/sidebar"
    sidebar = runtime.client.post(path).json()
    assert sidebar["sidebar_parent_id"] == parent["id"]
    assert runtime.client.post(path).json()["id"] == sidebar["id"]
    assert [item["id"] for item in runtime.client.get("/api/v1/conversations").json()] == [parent["id"]]
    restored = runtime.chat_manager.get_conversation(sidebar["id"])
    context = runtime.chat_manager._prepare_messages_for_api_with_conversation(restored)
    assert any(message["role"] == "system" and "主分支已有的任务" in message["content"] and "侧边对话边界" in message["content"] for message in context)
    transcript = runtime.client.get(f"/api/v1/conversations/{sidebar['id']}/transcript").json()
    assert transcript["items"] == []
    assert runtime.client.post(f"/api/v1/conversations/{sidebar['id']}/sidebar").status_code == 400
    assert runtime.client.delete(f"/api/v1/conversations/{sidebar['id']}").status_code == 200
    assert runtime.chat_manager.get_conversation(sidebar["id"]) is None
    reopened = runtime.client.post(path).json()
    assert reopened["id"] != sidebar["id"]
    assert runtime.chat_manager.chat_repository.discard_sidebar_conversations() == 1
    assert runtime.chat_manager.get_conversation(reopened["id"]) is None
    assert runtime.chat_manager.get_conversation(parent["id"]) is not None
    recreated = runtime.client.post(path).json()
    assert runtime.client.delete(f"/api/v1/conversations/{parent['id']}").status_code == 200
    assert runtime.chat_manager.get_conversation(recreated["id"]) is None


@pytest.mark.parametrize("during_tool", [False, True])
@pytest.mark.parametrize("focus_main", [False, True])
def test_sidebar_reads_structured_live_history_and_delivers_tool_context(http_v3_runtime, monkeypatch, during_tool, focus_main):
    runtime = http_v3_runtime
    parent = _create_conversation(runtime)
    earlier = _start_run(runtime, parent, "echo:较早的对话", "earlier-main")
    assert _wait_finished(runtime, earlier["run_id"])["status"] == "completed"
    (runtime.home / "main.txt").write_text("原始记录核对完成", encoding="utf-8")
    original_read = ReadFileTool.execute

    async def delayed_read(self, **kwargs):
        if kwargs.get("path") == "main.txt":
            await asyncio.sleep(3)
        return await original_read(self, **kwargs)

    monkeypatch.setattr(ReadFileTool, "execute", delayed_read)
    initial = [Content("主对话正在核对原始记录。")]
    if during_tool:
        initial.extend([ToolCall("read", '{"path":"main.txt"}'), Finish("tool_calls")])
    else:
        initial.extend([Delay(3), Finish("stop")])
    monkeypatch.setitem(SCENARIOS, "test_sidebar_main", {0: initial})
    continued = [VerifyContext("assistant", "<codex_delegation>"),
                 VerifyContext("user", "只核对原始记录，先不要修改。", present=False),
                 *([VerifyContext("tool", "原始记录核对完成")] if during_tool else []),
                 Content("已按新的方向继续核对，未修改文件。"), Finish("stop")]
    monkeypatch.setitem(SCENARIOS, "test_sidebar_query", {
        0: [VerifyContext("user", "test_sidebar_main", present=False),
            VerifyContext("system", "主对话正在核对原始记录。"),
            VerifyContext("system", "独立侧边助手"),
            ToolCall("read_main_conversation"), Finish("tool_calls")],
        1: [VerifyToolResult('"schemaVersion":1'), Content("已读取实时进展。"), Finish("stop")],
    })
    main = _start_run(runtime, parent, "test_sidebar_main", "main", parent_node_id=earlier["target_node_id"], focus_new_node=focus_main)
    if during_tool:
        _wait_value(lambda: any(record["record_type"] == "tool_execution_started" for record in _records(runtime, main["run_id"])))
    else:
        _wait_value(lambda: "主对话正在核对原始记录。" in "".join(event.get("text", "") for event in runtime.run_manager.read_events(main["run_id"])))
    sidebar = runtime.client.post(f"/api/v1/conversations/{parent['id']}/sidebar").json()
    reference = next(record for run in runtime.run_manager.list_runs(sidebar["id"])
                     for record in _records(runtime, run["run_id"]) if record.get("subtype") == "sidebar_context")
    assert reference["data"]["source_node_id"] == main["target_node_id"]
    query = _start_run(runtime, sidebar, "test_sidebar_query", "query")
    assert _wait_finished(runtime, query["run_id"])["status"] == "completed"
    query_records = _records(runtime, query["run_id"])
    read_result = json.loads(next(record["output"] for record in query_records if record["record_type"] == "tool_result_committed"))
    assert read_result["thread"]["nodeId"] == main["target_node_id"]
    assert "主对话正在核对原始记录。" in json.dumps(read_result, ensure_ascii=False)
    assert runtime.chat_manager.chat_repository.get_conversation(parent["id"])["current_node_id"] == (main["target_node_id"] if focus_main else earlier["target_node_id"])
    assert read_result["thread"]["activeRuns"][0]["id"] == main["run_id"]
    assert read_result["turns"][0]["status"] == "inProgress"
    assert "history" not in read_result
    assert read_result["page"]["hasMore"]
    tool = ReadMainConversationTool()
    runtime_context = {"chat_manager": runtime.chat_manager, "conversation_id": sidebar["id"]}
    older = json.loads(asyncio.run(tool.execute(cursor=read_result["page"]["nextCursor"], _runtime_context=runtime_context)))
    assert older["turns"][0]["id"] == earlier["target_node_id"]
    assert "较早的对话" in json.dumps(older, ensure_ascii=False)
    with pytest.raises(ValueError, match="活动运行已变化"):
        asyncio.run(runtime.chat_manager.conversation_execution.notify_main_conversation(
            sidebar["id"], query["run_id"], "不能投递到其他轮次", earlier["run_id"],
        ))
    monkeypatch.setitem(SCENARIOS, "test_sidebar_guide", {
        0: [VerifyContext("assistant", "已读取实时进展。"),
            ToolCall("notify_main_conversation", json.dumps({"message": "只核对原始记录，先不要修改。", "expectedRunId": main["run_id"]}, ensure_ascii=False)), Finish("tool_calls")],
        1: [VerifyToolResult('"status": "accepted"'), Content("已转达新的方向。"), Finish("stop")],
    })
    monkeypatch.setitem(SCENARIOS, "test_sidebar_main", {0: continued, 1: continued})
    guide = _start_run(runtime, sidebar, "test_sidebar_guide", "guide", parent_node_id=query["target_node_id"])
    assert _wait_finished(runtime, guide["run_id"])["status"] == "completed"
    assert _wait_finished(runtime, main["run_id"])["status"] == "completed"
    requests = runtime.mock_state.snapshot()["requests"]
    sidebar_requests = [request for request in requests if any("独立侧边助手" in str(message.get("content")) for message in request["messages"])]
    assert sidebar_requests
    assert all({tool["function"]["name"] for tool in request["tools"]} == {"read_main_conversation", "notify_main_conversation", "read"} for request in sidebar_requests)
    assert not {"read_main_conversation", "notify_main_conversation"} & set(runtime.tool_manager.list_tools(exposure_context=ToolExposureContext(profile="full")))
    main_records = _records(runtime, main["run_id"])
    delegation = [record for record in main_records if record.get("subtype") == "delegation"]
    assert len(delegation) == 1
    assert delegation[0]["role"] == "tool"
    assert delegation[0]["data"] == {"source_conversation_id": sidebar["id"], "source_run_id": guide["run_id"]}
    restored = runtime.chat_manager.get_conversation(parent["id"])
    restored.switch_to_node(main["target_node_id"])
    rebuilt = runtime.chat_manager._prepare_messages_for_api_with_conversation(restored)
    assert any(message["role"] == "tool" and message.get("source_run_id") == guide["run_id"] for message in rebuilt)
    assert "test_sidebar_query" not in json.dumps(main_records, ensure_ascii=False)
    transcript = runtime.client.get(f"/api/v1/conversations/{parent['id']}/transcript", params={"node_id": main["target_node_id"]}).json()
    assert not any(item["type"] == "user_message" and "只核对原始记录" in item["content"] for item in transcript["items"])
    assert [item["content"] for item in transcript["items"] if item["type"] == "sidebar_notification"] == ["只核对原始记录，先不要修改。"]
    assert any(item["type"] == "assistant_answer" and "已按新的方向" in item["content"] for item in transcript["items"])
    if during_tool and focus_main:
        included = json.loads(asyncio.run(tool.execute(includeOutputs=True, _runtime_context=runtime_context)))
        assert any(item["type"] == "toolCall" and "原始记录核对完成" in item["output"]["text"] for item in included["turns"][0]["items"])
    assert runtime.mock_state.errors == 0


def test_sidebar_reads_workspace_and_web_through_existing_tools(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    parent = _create_conversation(runtime)
    sidebar = runtime.client.post(f"/api/v1/conversations/{parent['id']}/sidebar").json()
    (runtime.home / "reference.txt").write_text("本地核对依据", encoding="utf-8")
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/search":
            assert request.url.params["q"] == "核对资料"
            return httpx.Response(200, json={"results": [{
                "title": "网页核对依据", "url": "https://example.test/reference", "content": "资料摘要",
            }]})
        assert str(request.url) == "https://example.test/reference"
        return httpx.Response(200, text="<html><body>网页原文核对完成</body></html>", headers={"content-type": "text/html"})

    search, fetch = WebSearchTool({}), FetchUrlTool({})
    search._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    fetch._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    runtime.tool_manager.register(WebTool(search, fetch))
    scenario = "test_sidebar_read_web"
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [ToolCall("read", '{"path":"reference.txt"}'), Finish("tool_calls")],
        1: [VerifyToolResult("本地核对依据"),
            ToolCall("web", '{"action":"search","query":"核对资料"}'), Finish("tool_calls")],
        2: [VerifyToolResult("网页核对依据"),
            ToolCall("web", '{"action":"fetch","url":"https://example.test/reference"}'), Finish("tool_calls")],
        3: [VerifyToolResult("网页原文核对完成"), Content("文件和网页核对完成。"), Finish("stop")],
    })
    try:
        run = _start_run(runtime, sidebar, scenario, scenario)
        assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
        model_requests = runtime.mock_state.snapshot()["requests"]
        assert len(model_requests) == 4
        assert all({tool["function"]["name"] for tool in request["tools"]} == {
            "read_main_conversation", "notify_main_conversation", "read", "web",
        } for request in model_requests)
        results = [record for record in _records(runtime, run["run_id"]) if record["record_type"] == "tool_result_committed"]
        assert len(results) == 3
        assert all(record["status"] == "completed" for record in results)
        assert len(requests) == 2
        assert {"read", "web"} <= set(runtime.tool_manager.list_tools())
        assert runtime.chat_manager.chat_repository.get_conversation(parent["id"])["current_node_id"] == parent["current_node_id"]
        assert runtime.mock_state.errors == 0
    finally:
        runtime.client.portal.call(search.close)
        runtime.client.portal.call(fetch.close)


@pytest.mark.parametrize("main_state", ["empty", "completed", "stopping"])
def test_main_starts_reply_when_previous_turn_cannot_receive(http_v3_runtime, monkeypatch, main_state):
    runtime = http_v3_runtime
    parent = _create_conversation(runtime)
    anchor = parent["current_node_id"]
    scenario = "test_sidebar_awakened"
    if main_state == "completed":
        monkeypatch.setitem(SCENARIOS, scenario, {0: [Content("此前的回答"), Finish()]})
        previous = _start_run(runtime, parent, scenario, "finished-main")
        assert _wait_finished(runtime, previous["run_id"])["status"] == "completed"
        anchor = previous["target_node_id"]
    if main_state == "stopping":
        # 在停止流程的两个正式步骤之间发送通知，旧轮结束后才允许新轮回答。
        async def stopping_turn():
            node = runtime.chat_manager.chat_repository.create_node(parent["id"], parent_id=anchor)
            run = await runtime.run_manager.create_run(
                conversation_id=parent["id"], kind="chat", anchor_node_id=anchor, target_node_id=node,
                metadata={**CHAT_METADATA, "provider_id": "mock", "model_id": "mock-model"},
                initial_records=[_message(runtime.run_manager, "old", "user", scenario)],
            )
            await runtime.run_manager.request_stop(run.run_id)
            return run
        stopping = runtime.client.portal.call(stopping_turn)
        anchor = stopping.target_node_id
    sidebar = runtime.client.post(f"/api/v1/conversations/{parent['id']}/sidebar").json()
    message = "/help 请核对记录，不修改文件"
    runtime.mock_state.config["script"] = scenario
    monkeypatch.setitem(SCENARIOS, scenario, {0: [
        VerifyContext("assistant", "<codex_delegation>"), VerifyContext("assistant", message),
        VerifyContext("user", message, present=False), Content("收到，先核对记录。"), Finish(),
    ]})
    monkeypatch.setitem(SCENARIOS, "test_sidebar_notify", {
        0: [ToolCall("notify_main_conversation", json.dumps({"message": message})), Finish("tool_calls")],
        1: [VerifyToolResult('"status": "started"'), Content("已转达。"), Finish()],
    })
    side = _start_run(runtime, sidebar, "test_sidebar_notify", "notify-side")
    if main_state == "stopping":
        _wait_value(lambda: any(r["record_type"] == "tool_execution_started" for r in _records(runtime, side["run_id"])))
        assert len(runtime.run_manager.list_runs(parent["id"])) == 1
        runtime.client.portal.call(runtime.run_manager.finish_run, stopping.run_id, RunStatus.CANCELLED)
    assert _wait_finished(runtime, side["run_id"])["status"] == "completed"
    receipt = json.loads(next(r["output"] for r in _records(runtime, side["run_id"]) if r["record_type"] == "tool_result_committed"))
    reply = _wait_finished(runtime, receipt["run_id"])
    assert reply["status"] == "completed" and reply["anchor_node_id"] == anchor
    messages = [r for r in _records(runtime, receipt["run_id"]) if r["record_type"] == "message_committed"]
    assert [r["role"] for r in messages] == ["tool", "assistant"]
    assert messages[0]["data"] == {"source_conversation_id": sidebar["id"], "source_run_id": side["run_id"]}
    assert messages[0]["content"]["inline"] == message
    assert messages[1]["content"]["inline"] == "收到，先核对记录。"
    transcript = runtime.client.get(f"/api/v1/conversations/{parent['id']}/transcript").json()
    assert transcript["node_id"] == reply["target_node_id"]
    assert [item["content"] for item in transcript["items"] if item["type"] == "sidebar_notification"] == [message]
    assert runtime.mock_state.errors == 0


def test_structured_history_budget_preserves_answers_and_pagination():
    payload = {
        "schemaVersion": 1, "thread": {"id": "parent", "status": "active"},
        "page": {"nextCursor": "cursor-must-not-change", "hasMore": True},
        "turns": [{"id": "turn-id", "status": "inProgress", "items": [
            {"type": "toolCall", "id": "tool-id", "tool_result_id": "persisted-result", "arguments": "参数" * 10000,
             "output": {"text": "工具输出" * 10000, "truncated": False}},
            {"type": "agentMessage", "id": "answer-id", "text": "回答" * 10000, "phase": "final"},
        ]}],
    }
    result = serialize_history(payload)
    assert len(result.encode("utf-8")) <= 8000
    parsed = json.loads(result)
    assert parsed["page"]["nextCursor"] == "cursor-must-not-change"
    assert parsed["turns"][0]["id"] == "turn-id"
    tool, answer = parsed["turns"][0]["items"]
    assert tool["id"] == "tool-id" and tool["tool_result_id"] == "persisted-result"
    assert tool["output"]["truncated"] and tool["output"]["text"].startswith("工具输出")
    assert answer["id"] == "answer-id" and answer["text"].startswith("回答")
    assert parsed["truncated"]


def test_history_projects_requested_turns_off_loop_and_bounds_initial_reference(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    parent = _create_conversation(runtime)

    async def seed():
        tip = parent["current_node_id"]
        ids = []
        for index in range(12):
            tip = runtime.chat_manager.chat_repository.create_node(parent["id"], parent_id=tip)
            ids.append(tip)
            run = await runtime.run_manager.create_run(
                conversation_id=parent["id"], kind="chat", target_node_id=tip,
                metadata={"provider_id": "mock", "model_id": "mock-model",
                          "permission_mode": "auto_approve", "task_context_mode": "detached"},
                initial_records=[
                    _message(runtime.run_manager, f"u-{index}", "user", f"问题 {index}"),
                    _message(runtime.run_manager, f"a-{index}", "assistant", "参考内容🙂" * 3000, round_index=0),
                ],
            )
            await runtime.run_manager.finish_run(run.run_id, RunStatus.COMPLETED)
        runtime.chat_manager.chat_repository.update_conversation(parent["id"], current_node_id=tip)
        return ids, threading.get_ident()

    node_ids, loop_thread = runtime.client.portal.call(seed)
    projected = []
    original_list_runs = SQLiteRunRepository.list_runs
    original_execute = ReadMainConversationTool._execute_sync

    def scoped_runs(self, conversation_id=None, *, node_ids=None):
        if conversation_id == parent["id"]:
            assert node_ids is not None and len(node_ids) == 1
            projected.extend(node_ids)
        return original_list_runs(self, conversation_id, node_ids=node_ids)

    def execute_in_worker(self, *args):
        assert threading.get_ident() != loop_thread
        return original_execute(self, *args)

    monkeypatch.setattr(SQLiteRunRepository, "list_runs", scoped_runs)
    monkeypatch.setattr(ReadMainConversationTool, "_execute_sync", execute_in_worker)
    # 创建空侧边对话仍走现有建树路径；历史读取本身不得投影主对话的整棵树。
    original_list_nodes = ChatRepository.list_nodes

    def scoped_nodes(self, conversation_id, **kwargs):
        if conversation_id == parent["id"]:
            raise AssertionError("结构化历史读取不应加载完整节点树")
        return original_list_nodes(self, conversation_id, **kwargs)

    monkeypatch.setattr(ChatRepository, "list_nodes", scoped_nodes)
    response = runtime.client.post(f"/api/v1/conversations/{parent['id']}/sidebar")
    assert response.status_code == 200, response.text
    sidebar = response.json()
    context = runtime.chat_manager._prepare_messages_for_api_with_conversation(
        runtime.chat_manager.get_conversation(sidebar["id"]),
    )
    reference = next(message["content"] for message in context if "侧边对话边界" in message["content"])
    history = reference.split("\n", 1)[1].rsplit("\n", 1)[0]
    assert len(history.encode("utf-8")) <= 8000
    payload = json.loads(history)
    assert payload["turns"][0]["id"] == node_ids[-1]
    assert payload["page"]["nextCursor"] == node_ids[-1]
    assert payload["truncated"]
    assert set(projected) == {node_ids[-1]}

    async def read_older():
        return await ReadMainConversationTool().execute(
            cursor=payload["page"]["nextCursor"], turnLimit=3,
            _runtime_context={"chat_manager": runtime.chat_manager, "conversation_id": sidebar["id"]},
        )

    older = json.loads(runtime.client.portal.call(read_older))
    assert [turn["id"] for turn in older["turns"]] == node_ids[-2:-5:-1]
    assert set(projected) == set(node_ids[-4:])


@pytest.mark.parametrize("view", [None, "compact", "detail"])
def test_sidebar_follows_live_node_without_moving_focus_and_keeps_parallel_branches_separate(tmp_path, view):
    _, repository, parent, root, manager = _runtime(tmp_path)
    sidebar = repository.create_conversation(sidebar_parent_id=parent)
    context = {"chat_manager": SimpleNamespace(chat_repository=repository, run_manager=manager),
               "conversation_id": sidebar}
    options = {"view": view} if view else {}

    async def check():
        nodes, runs = [], []
        for index in range(2):
            node = repository.create_node(parent, parent_id=root)
            nodes.append(node)
            run = await manager.create_run(
                conversation_id=parent, kind="chat", target_node_id=node,
                metadata=CHAT_METADATA,
                initial_records=[_message(manager, f"user-{index}", "user", f"分支问题 {index}")],
            )
            runs.append(run)
            await manager.append_event(run.run_id, {"event_type": "process_content_delta", "text": f"实时内容 {index}"})

        tool = ReadMainConversationTool()
        # 多个分支同时生成时读取当前选择，不混入另一个分支。
        selected = await tool.execute(_runtime_context=context, **options)
        assert "实时内容 1" in selected and "实时内容 0" not in selected
        await manager.finish_run(runs[1].run_id, RunStatus.CANCELLED)
        # 只剩一个生成任务时跟随真实目标节点，不修改界面选择。
        live = await tool.execute(_runtime_context=context, **options)
        assert "实时内容 0" in live and "实时内容 1" not in live
        assert repository.get_conversation(parent)["current_node_id"] == nodes[1]
        if view is None:
            assert json.loads(live)["thread"]["nodeId"] == nodes[0]
            assert json.loads(live)["thread"]["activeRuns"] == [{"id": runs[0].run_id, "status": "running"}]
        await manager.finish_run(runs[0].run_id, RunStatus.CANCELLED)
        idle = await tool.execute(_runtime_context=context, **options)
        assert "分支问题 1" in idle and "分支问题 0" not in idle

    asyncio.run(check())
