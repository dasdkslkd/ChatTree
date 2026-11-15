"""真实消息、工具、目标与命令入口覆盖固定监督执行模式。"""
import asyncio
import json
import sys
import threading
from functools import partial
from time import sleep

import pytest

from backend.api.conversation_execution import execution_for_app
from backend.core.prompts.catalog import load_prompt_template
from backend.core.config.config import Config, cfg
from backend.core.chat.supervision import Supervision
from backend.core.tools.code import ReadFileTool
from backend.core.tools.sidebar_tools import ReadMainConversationTool
from backend.tests.test_mock_provider_http_v3 import (
    http_v3_runtime, _open_http_v3_runtime, _start_run, _wait_finished, _wait_value, _records,
)
from mock_provider.scripts import Content, Delay, Finish, SCENARIOS, ToolCall, VerifyContext, VerifyToolResult


def _pair(runtime):
    response = runtime.client.post("/api/v1/conversations", json={
        "title": "监督执行测试", "supervised": True, "multi_agent_mode": "none",
        "workspace": {"cwd": str(runtime.home), "workspace_roots": [str(runtime.home)]},
    })
    assert response.status_code == 200, response.text
    parent = response.json()
    runtime.client.patch(f"/api/v1/conversations/{parent['id']}/model", json={"provider_id": "mock", "model_id": "mock-model"})
    sidebar = runtime.client.post(f"/api/v1/conversations/{parent['id']}/sidebar").json()
    runtime.client.patch(f"/api/v1/conversations/{sidebar['id']}/model", json={"provider_id": "mock", "model_id": "kimi-k2.6"})
    return parent, sidebar


def _state(runtime, parent):
    return runtime.client.get(f"/api/v1/conversations/{parent['id']}/execution").json()


def _runs(runtime, conversation):
    return runtime.run_manager.list_runs(conversation["id"])


def _control(runtime, sidebar, action, **arguments):
    service = execution_for_app(runtime.app)
    return runtime.client.portal.call(partial(service.supervision.control, sidebar["id"], {"action": action, **arguments}))


def test_supervision_uses_independent_models_and_automatically_accepts_executor_completion(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    runtime.app.state.config_manager.data["tools"].update(max_result_length=8000, max_round_result_length=16000)
    parent, sidebar = _pair(runtime)
    runtime.mock_state.config["script"] = "test_supervision_review"
    question = "需要运行哪套验收场景？请确认场景名后再开始执行。"
    monkeypatch.setitem(SCENARIOS, "test_supervision_clarify", {
        0: [VerifyContext("system", "通过侧栏正文向用户提问"),
            Content(question), Finish()],
    })
    clarification = _start_run(runtime, sidebar, "test_supervision_clarify", "supervision-clarify", permission_mode=None, model_id="kimi-k2.6")
    assert _wait_finished(runtime, clarification["run_id"])["status"] == "completed"
    assert _state(runtime, parent)["goal"] is None
    assert _runs(runtime, parent) == []
    transcript = runtime.client.get(f"/api/v1/conversations/{sidebar['id']}/transcript",
                                    params={"node_id": clarification["target_node_id"]}).json()
    assert any(item["type"] == "assistant_answer" and item["content"] == question for item in transcript["items"])
    scenario = SCENARIOS["test_supervision"]
    monkeypatch.setitem(SCENARIOS, "test_supervision", {
        **scenario, 0: [VerifyContext("assistant", question), *scenario[0]],
    })
    sidebar = runtime.client.get(f"/api/v1/conversations/{sidebar['id']}").json()
    run = _start_run(runtime, sidebar, "test_supervision", "supervision-start", permission_mode=None, model_id="kimi-k2.6")
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    _wait_value(lambda: _state(runtime, parent)["goal"]["status"] == "complete")
    reviews = _wait_value(lambda: runs if len(runs := _runs(runtime, sidebar)) == 3 else None)
    assert _wait_finished(runtime, reviews[-1]["run_id"])["status"] == "completed"
    assert (runtime.home / "supervision-result.txt").read_text(encoding="utf-8") == "监督执行验收产物\n"
    assert len(_runs(runtime, parent)) == 1
    assert [run["metadata"]["permission_mode"] for run in _runs(runtime, parent)] == ["auto_approve"]
    assert all(run["metadata"]["permission_mode"] == "full_allow" for run in reviews)
    requests = runtime.mock_state.snapshot()["requests"]
    supervisor_requests = [request for request in requests if request["model"] == "kimi-k2.6"]
    executor_requests = [request for request in requests if request["model"] == "mock-model"]
    assert supervisor_requests and executor_requests
    for request in supervisor_requests:
        names = {tool["function"]["name"] for tool in request["tools"]}
        assert {"glob", "grep", "read", "read_main_conversation", "notify_main_conversation", "supervise", "create_task"} <= names
        assert names <= {"glob", "grep", "read", "read_main_conversation", "notify_main_conversation", "supervise", "create_task", "set_task_step", "cancel_task"}
        control = next(tool["function"]["parameters"]["properties"] for tool in request["tools"] if tool["function"]["name"] == "supervise")
        assert "watch" not in control["action"]["enum"] and "review_after_seconds" not in control
        assert any(message.get("content") == load_prompt_template("supervisor") for message in request["messages"])
    assert all(not {"agent", "create_goal", "supervise", "enter_plan_mode", "create_task", "set_task_step", "cancel_task"}
               & {tool["function"]["name"] for tool in request["tools"]} for request in executor_requests)
    assert runtime.chat_manager.task_service.get_active_task_snapshot(parent["id"]) is None
    assert _state(runtime, parent)["goal"]["supervision_accepted"] is True
    assert runtime.mock_state.errors == 0
    for conversation in (parent, sidebar):
        saved = runtime.client.get(f"/api/v1/conversations/{conversation['id']}").json()
        assert saved["supervised"] and saved["supervision_locked"]
    # 刷新不能替换监督者；旧节点不能分支，也不能绕过监督者直接启动执行。
    assert runtime.client.delete(f"/api/v1/conversations/{sidebar['id']}").status_code == 409
    assert runtime.client.post(f"/api/v1/conversations/{parent['id']}/sidebar").json()["id"] == sidebar["id"]
    for conversation in (parent, sidebar):
        response = runtime.client.post(f"/api/v1/conversations/{conversation['id']}/messages/runs", headers={"Idempotency-Key": "forbidden:" + conversation["id"]}, json={
            "content": "echo:不应运行", "parent_node_id": conversation["current_node_id"],
            "tool_permission_mode": "full_allow" if conversation == sidebar else "auto_approve",
        })
        assert response.status_code >= 400
        assert runtime.client.delete(f"/api/v1/conversations/{conversation['id']}/nodes/{conversation['current_node_id']}").status_code == 409
    assert runtime.chat_manager.chat_repository.discard_sidebar_conversations() == 0


@pytest.mark.parametrize("turn,stopped,status,run_status,event", [
    (False, False, "active", "completed", None),
    (True, False, "active", "completed", "turn:"),
    (False, True, "active", "completed", None),
    (False, True, "complete", "completed", "goal:2:complete"),
    (True, True, "complete", "completed", "goal:2:complete"),
    (True, False, "complete", "completed", "turn:"),
    (False, True, "paused", "cancelled", "goal:2:paused"),
    (True, False, "paused", "cancelled", None),
])
def test_wakeup_events_are_independent_and_coincident_events_are_deduplicated(monkeypatch, turn, stopped, status, run_status, event):
    from types import SimpleNamespace

    monkeypatch.setitem(cfg.data, "experimental", {"supervision": {"turn_finished": turn, "goal_stopped": stopped}})
    goal = {"conversation_id": "main", "goal_id": "goal", "revision": 2, "status": status, "reason": "用户暂停"}
    pending = []
    producers = SimpleNamespace(create_background=lambda coroutine, **kwargs: pending.append(coroutine))
    execution = SimpleNamespace(repository=SimpleNamespace(goal=lambda _: goal), producers=producers,
                                run_manager=SimpleNamespace(list_active=lambda _: []))
    supervision = Supervision(execution, None, None)
    monkeypatch.setattr(supervision, "role", lambda _: "executor")
    events = []

    async def review(parent, key, reason):
        events.append((parent, key, reason))

    monkeypatch.setattr(supervision, "review", review)
    supervision.on_finished({"conversation_id": "main", "kind": "chat", "run_id": "run", "status": run_status})
    for coroutine in pending:
        asyncio.run(coroutine)
    assert len(events) == (1 if event else 0)
    if event:
        assert events[0][1].startswith(event)


def test_experimental_config_round_trips_and_rearms_existing_reviews(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    parent, sidebar = _pair(runtime)
    service = execution_for_app(runtime.app)
    changes = []
    monkeypatch.setattr(service.supervision, "watch", lambda conversation_id: changes.append(conversation_id))
    monkeypatch.setitem(SCENARIOS, "test_supervision_config_hold", {0: [Content("执行中"), Delay(30), Finish()]})
    _control(runtime, sidebar, "set_goal", objective="test_supervision_config_hold")
    changes.clear()
    config = {"turn_finished": False, "goal_stopped": True, "timed_review": False, "review_interval_seconds": 17}
    response = runtime.client.put("/api/v1/config", json={"experimental": {"supervision": config}})
    assert response.status_code == 200, response.text
    assert changes == [parent["id"]]
    assert runtime.client.get("/api/v1/config").json()["experimental"]["supervision"] == config
    saved = Config(runtime.app.state.config_manager.config_path)
    assert saved.data["experimental"]["supervision"] == config
    assert runtime.client.put("/api/v1/config", json={"experimental": {"supervision": {"turn_finished": True}}}).status_code == 200
    assert cfg.data["experimental"]["supervision"] == {**config, "turn_finished": True}
    for invalid in ({"turn_finished": "false"}, {"review_interval_seconds": 0}, {"review_interval_seconds": 1.5}):
        assert runtime.client.put("/api/v1/config", json={"experimental": {"supervision": invalid}}).status_code == 422
    runtime.client.patch(f"/api/v1/conversations/{parent['id']}/goal", json={"status": "paused"})


def test_completed_turn_wakes_supervisor_while_executor_continues(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    runtime.app.state.config_manager.data["tools"].update(max_result_length=8000, max_round_result_length=16000)
    parent, sidebar = _pair(runtime)
    monkeypatch.setitem(cfg.data, "experimental", {"supervision": {"turn_finished": True, "goal_stopped": False, "timed_review": False}})
    entered, release = threading.Event(), threading.Event()
    (runtime.home / "turn-evidence.txt").write_text("阶段执行证据", encoding="utf-8")
    original = ReadFileTool.execute
    count = 0

    async def hold(self, **kwargs):
        nonlocal count
        if kwargs.get("path") == "turn-evidence.txt":
            count += 1
            if count > 1:
                entered.set()
                await asyncio.to_thread(release.wait, 20)
        return await original(self, **kwargs)

    monkeypatch.setattr(ReadFileTool, "execute", hold)
    monkeypatch.setitem(SCENARIOS, "test_supervision_turns", {
        0: [ToolCall("read", '{"path":"turn-evidence.txt"}'), Finish("tool_calls")],
        1: [Content("本轮完成，目标继续推进"), Finish()],
    })
    monkeypatch.setitem(SCENARIOS, "test_supervision_turn_review", {
        0: [ToolCall("supervise", '{"action":"status"}'), Finish("tool_calls")],
        1: [VerifyToolResult('"active"'), Content("已在轮次结束后复核，执行者仍在推进"), Finish()],
    })
    runtime.mock_state.config["script"] = "test_supervision_turn_review"
    _control(runtime, sidebar, "set_goal", objective="test_supervision_turns")
    try:
        assert entered.wait(8)
        review = _wait_value(lambda: rows[0] if (rows := _runs(runtime, sidebar)) else None)
        assert _wait_finished(runtime, review["run_id"])["status"] == "completed"
        assert len(_runs(runtime, parent)) == 2 and _state(runtime, parent)["goal"]["status"] == "active"
    finally:
        runtime.client.patch(f"/api/v1/conversations/{parent['id']}/goal", json={"status": "paused"})
        release.set()
    assert runtime.mock_state.errors == 0


def test_timed_wakeup_rearms_on_supervisor_finish_and_respects_global_settings(monkeypatch):
    from types import SimpleNamespace

    config = {"turn_finished": False, "goal_stopped": False, "timed_review": False, "review_interval_seconds": 1}
    monkeypatch.setitem(cfg.data, "experimental", {"supervision": config})
    goal = {"goal_id": "goal", "revision": 0, "status": "active"}
    tasks, reviews = [], []

    async def check():
        def create(coroutine, **kwargs):
            task = asyncio.create_task(coroutine)
            tasks.append(task)
            return task

        execution = SimpleNamespace(repository=SimpleNamespace(goal=lambda _: goal),
                                    producers=SimpleNamespace(create_background=create),
                                    chat_manager=SimpleNamespace(get_conversation=lambda _: SimpleNamespace(metadata={"sidebar_parent_id": "main"})))
        supervision = Supervision(execution, None, None)
        monkeypatch.setattr(supervision, "role", lambda conversation_id: "supervisor" if conversation_id == "sidebar" else "executor")

        async def review(*args):
            reviews.append(args)

        monkeypatch.setattr(supervision, "review", review)
        supervision.watch("main")
        assert not tasks
        config["timed_review"] = True
        supervision.watch("main")
        await tasks[-1]
        assert len(reviews) == 1 and "1s" in reviews[0][2]
        # 监督者没有调用任何预约工具，运行结束事件仍会自动续排。
        finished = {"conversation_id": "sidebar", "kind": "chat", "run_id": "review", "status": "completed"}
        supervision.on_finished(finished)
        await tasks[-1]
        assert len(reviews) == 2
        config["review_interval_seconds"] = 2
        supervision.on_finished(finished)
        await tasks[-1]
        assert len(reviews) == 3 and "2s" in reviews[-1][2]
        goal["status"] = "paused"
        supervision.on_finished(finished)
        assert len(tasks) == 3 and not supervision._watches
        goal["status"] = "active"
        supervision.watch("main")
        config["timed_review"] = False
        supervision.watch("main")
        await asyncio.gather(*tasks, return_exceptions=True)
        assert len(reviews) == 3 and tasks[-1].cancelled()

    asyncio.run(check())


def test_final_acceptance_is_explicit_versioned_and_persisted(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    parent, sidebar = _pair(runtime)
    monkeypatch.setitem(cfg.data, "experimental", {"supervision": {"turn_finished": False, "goal_stopped": False, "timed_review": False}})
    monkeypatch.setitem(SCENARIOS, "test_supervision_claim", {
        0: [ToolCall("update_goal", '{"status":"complete"}'), Finish("tool_calls")],
        1: [Content("仅提交完成报告"), Finish()],
    })
    _control(runtime, sidebar, "set_goal", objective="test_supervision_claim")
    run = _wait_value(lambda: rows[0] if (rows := _runs(runtime, parent)) else None)
    _wait_finished(runtime, run["run_id"])
    goal = _state(runtime, parent)["goal"]
    assert goal["status"] == "complete" and goal["supervision_accepted"] is False
    service = execution_for_app(runtime.app)
    task = runtime.client.portal.call(partial(runtime.chat_manager.task_service.create_task,
                                             conversation_id=parent["id"], title="最终核验", steps=[{"title": "核验产物"}]))
    with pytest.raises(ValueError, match="任务步骤"):
        _control(runtime, sidebar, "accept", goal_id=goal["goal_id"], revision=goal["revision"])
    runtime.client.portal.call(partial(runtime.chat_manager.task_service.set_step_result,
                                     conversation_id=parent["id"], step=1, status="completed", evidence_summary="原始证据已核验",
                                     expected_generation=task.generation_id, expected_revision=task.revision))
    accepted = _control(runtime, sidebar, "accept", goal_id=goal["goal_id"], revision=goal["revision"])["goal"]
    assert accepted["supervision_accepted"] is True and accepted["revision"] == goal["revision"]
    assert service.repository.goal(parent["id"])["settings"]["supervision_accepted_revision"] == goal["revision"]
    changed = _control(runtime, sidebar, "set_goal", objective="test_supervision_claim", goal_id=goal["goal_id"], revision=goal["revision"])["goal"]
    assert changed["goal_id"] == goal["goal_id"] and changed["supervision_accepted"] is False
    with pytest.raises(ValueError, match="目标已变化"):
        _control(runtime, sidebar, "accept", goal_id=goal["goal_id"], revision=goal["revision"])
    run = _wait_value(lambda: rows[-1] if len(rows := _runs(runtime, parent)) == 2 else None)
    _wait_finished(runtime, run["run_id"])
    assert _state(runtime, parent)["goal"]["supervision_accepted"] is False
    assert runtime.mock_state.errors == 0


def test_supervisor_replans_shared_stages_mid_run_and_executor_receives_latest_position(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    parent, sidebar = _pair(runtime)
    entered, release = threading.Event(), threading.Event()
    (runtime.home / "stage-evidence.txt").write_text("原始执行证据", encoding="utf-8")
    (runtime.home / "stage-progress.txt").write_text("调用链已核对；原路线实现证据已记录", encoding="utf-8")
    original = ReadFileTool.execute

    async def hold(self, **kwargs):
        if kwargs.get("path") == "stage-evidence.txt" and not release.is_set():
            entered.set()
            await asyncio.to_thread(release.wait, 30)
        return await original(self, **kwargs)

    monkeypatch.setattr(ReadFileTool, "execute", hold)
    plan = {"title": "阶段化实现", "steps": [
        {"stage": "定位", "title": "核对入口", "detail": "读取入口并确认调用链"},
        {"stage": "实施", "title": "完成原实现", "detail": "按原路线修改实现"},
        {"stage": "验收", "title": "核验产物", "detail": "读取原始证据"},
    ]}
    revised = {"title": "阶段化实现", "replace": True, "steps": [
        {"stage": "定位", "title": "核对入口", "status": "completed", "evidence": "调用链已核对"},
        {"stage": "纠偏实施", "title": "按新路线返工", "detail": "原方案已失效，重新实施并检查接口。" * 12 + "验收必须保留全部接口约束"},
        {"stage": "验收", "title": "核验集成结果", "detail": "检查返工后的完整结果"},
    ]}
    monkeypatch.setitem(SCENARIOS, "test_stages_start", {
        0: [ToolCall("create_task", json.dumps(plan, ensure_ascii=False)), Finish("tool_calls")],
        1: [VerifyContext("system", "Current task position: step 1"), ToolCall("supervise", '{"action":"set_goal","objective":"test_stages_execute"}'), Finish("tool_calls")],
        2: [Content("已安排阶段和目标"), Finish()],
    })
    monkeypatch.setitem(SCENARIOS, "test_stages_execute", {
        0: [VerifyContext("system", "Stage: 定位"), ToolCall("read", '{"path":"stage-progress.txt"}'), Finish("tool_calls")],
        1: [ToolCall("read", '{"path":"stage-evidence.txt"}'), Finish("tool_calls")],
        2: [VerifyContext("system", "Stage: 纠偏实施"), VerifyContext("system", "Current task position: step 2"), VerifyContext("system", "验收必须保留全部接口约束"), ToolCall("update_goal", '{"status":"complete"}'), Finish("tool_calls")],
        3: [Content("按纠偏后的阶段完成，交由监督者核验任务状态"), Finish()],
    })
    monkeypatch.setitem(SCENARIOS, "test_stages_progress", {
        0: [ToolCall("read", '{"path":"stage-progress.txt"}'), Finish("tool_calls")],
        1: [VerifyToolResult("原路线实现证据"), ToolCall("set_task_step", '{"step":1,"status":"completed","evidence":"调用链已核对"}'), Finish("tool_calls")],
        2: [ToolCall("set_task_step", '{"step":2,"status":"completed","evidence":"原路线实现已核验，发现需返工"}'), Finish("tool_calls")],
        3: [Content("已核验前 2 步的执行事实"), Finish()],
    })
    monkeypatch.setitem(SCENARIOS, "test_stages_replan", {
        0: [VerifyContext("system", "Current task position: step 3"), ToolCall("create_task", json.dumps(revised, ensure_ascii=False)), Finish("tool_calls")],
        1: [VerifyContext("system", "Current task position: step 2"), Content("保留有效证据，回退至新路线实施"), Finish()],
    })
    monkeypatch.setitem(SCENARIOS, "test_stages_review", {
        0: [ToolCall("read", '{"path":"stage-evidence.txt"}'), Finish("tool_calls")],
        1: [ToolCall("set_task_step", '{"step":2,"status":"completed","evidence":"已核验纠偏证据"}'), Finish("tool_calls")],
        2: [ToolCall("set_task_step", '{"step":3,"status":"completed","evidence":"集成结果已核验"}'), Finish("tool_calls")],
        3: [Content("已复核纠偏结果并更新任务状态"), Finish()],
    })
    runtime.mock_state.config["script"] = "test_stages_review"
    first = _start_run(runtime, sidebar, "test_stages_start", "stages-start", permission_mode=None)
    try:
        assert _wait_finished(runtime, first["run_id"])["status"] == "completed"
        assert entered.wait(8)
        pending = runtime.chat_manager.task_service.get_active_task_snapshot(parent["id"])
        assert pending.current_step == 1 and pending.revision == 0
        current = runtime.client.get(f"/api/v1/conversations/{sidebar['id']}").json()
        progress = _start_run(runtime, current, "test_stages_progress", "stages-progress", permission_mode=None)
        assert _wait_finished(runtime, progress["run_id"])["status"] == "completed"
        before = runtime.chat_manager.task_service.get_active_task_snapshot(parent["id"])
        goal_before = _state(runtime, parent)["goal"]
        assert before.current_step == 3
        current = runtime.client.get(f"/api/v1/conversations/{sidebar['id']}").json()
        replan = _start_run(runtime, current, "test_stages_replan", "stages-replan", permission_mode=None)
        assert _wait_finished(runtime, replan["run_id"])["status"] == "completed"
        after = runtime.chat_manager.task_service.get_active_task_snapshot(parent["id"])
        assert after.generation_id == before.generation_id and after.revision > before.revision
        assert after.current_step == 2 and after.steps[0].evidence_summary == "调用链已核对"
        assert after.steps[1].stage == "纠偏实施"
        assert runtime.chat_manager.task_service.get_active_task_snapshot(sidebar["id"]) is None
        goal_after = _state(runtime, parent)["goal"]
        assert goal_after["goal_id"] == goal_before["goal_id"]
        assert goal_after["revision"] == goal_before["revision"]
        assert goal_after["tokens_used"] >= goal_before["tokens_used"]
        state = runtime.client.get(f"/api/v1/conversations/{parent['id']}/task-state").json()
        assert state["task"]["current_step"] == 2 and state["task"]["steps"][1]["stage"] == "纠偏实施"
    finally:
        release.set()
    main = _wait_value(lambda: rows[0] if (rows := _runs(runtime, parent)) else None)
    assert _wait_finished(runtime, main["run_id"])["status"] == "completed"
    reviews = _wait_value(lambda: rows if len(rows := _runs(runtime, sidebar)) == 4 else None)
    assert _wait_finished(runtime, reviews[-1]["run_id"])["status"] == "completed"
    assert _state(runtime, parent)["goal"]["status"] == "complete"
    requests = runtime.mock_state.snapshot()["requests"]
    assert all(any("Current task context mode: attached" in str(message.get("content") or "")
                   for message in request["messages"] if message["role"] == "system") for request in requests)
    assert runtime.mock_state.errors == 0


def test_completed_execution_evidence_can_be_recovered_after_history_truncation(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    parent, sidebar = _pair(runtime)
    (runtime.home / "original-output.txt").write_text("原始执行证据\n" * 2000 + "完整证据结尾", encoding="utf-8")
    monkeypatch.setitem(SCENARIOS, "test_supervision_large_evidence", {
        0: [ToolCall("read", '{"path":"original-output.txt","max_chars_per_file":20000}'), Finish("tool_calls")],
        1: [ToolCall("update_goal", '{"status":"complete"}'), Finish("tool_calls")],
        2: [Content("已读取原始证据"), Finish()],
    })
    _control(runtime, sidebar, "set_goal", objective="test_supervision_large_evidence")
    main = _wait_value(lambda: runs[0] if (runs := _runs(runtime, parent)) else None)
    assert _wait_finished(runtime, main["run_id"])["status"] == "completed"
    context = {"chat_manager": runtime.chat_manager, "conversation_id": sidebar["id"]}
    history = json.loads(runtime.client.portal.call(partial(ReadMainConversationTool().execute, _runtime_context=context)))
    assert any(item.get("read") == "original-output.txt" for item in history["items"])
    pieces = []
    options = {"view": "detail", "tool": "read", "match": "original-output.txt"}
    while True:
        page = json.loads(runtime.client.portal.call(partial(ReadMainConversationTool().execute, **options, _runtime_context=context)))
        assert len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= 8000
        pieces.extend(item["detail"] for item in page["items"])
        if not page["page"]["more"]:
            break
        options["cursor"] = page["page"]["cursor"]
    assert "完整证据结尾" in json.loads("".join(pieces))["output"]
    result_id = next(record["result_id"] for record in _records(runtime, main["run_id"])
                     if record["record_type"] == "tool_result_committed")

    def recover(conversation_id):
        return json.loads(runtime.client.portal.call(partial(
            runtime.tool_manager.execute_tool, "read", {"tool_result_id": result_id, "limit":50000},
            workspace=parent["workspace"], runtime_context={"conversation_id": conversation_id},
        )))

    assert "完整证据结尾" in recover(sidebar["id"])["content"]
    unrelated = runtime.client.post("/api/v1/conversations", json={"title":"无关会话"}).json()
    assert recover(unrelated["id"])["error"]["type"] == "not_found"
    assert runtime.mock_state.errors == 0


def test_full_allow_does_not_grant_supervisor_execution_or_third_agent_tools(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    parent, sidebar = _pair(runtime)
    monkeypatch.setitem(SCENARIOS, "test_supervision_forbidden", {
        0: [ToolCall("edit", '{"operation":"create","path":"forbidden.txt","content":"不应写入"}'), Finish("tool_calls")],
        1: [VerifyToolResult("监督者只能读取"), ToolCall("shell", '{"command":"echo forbidden"}'), Finish("tool_calls")],
        2: [VerifyToolResult("监督者只能读取"), ToolCall("agent", '{"action":"spawn"}'), Finish("tool_calls")],
        3: [VerifyToolResult("监督者只能读取"), Content("角色边界生效"), Finish()],
    })
    run = _start_run(runtime, sidebar, "test_supervision_forbidden", "role-boundary", permission_mode=None)
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    assert not (runtime.home / "forbidden.txt").exists()
    assert _runs(runtime, parent) == [] and len(_runs(runtime, sidebar)) == 1
    assert runtime.mock_state.errors == 0


def test_executor_cannot_mutate_task_or_bind_commands_and_supervisor_owns_progress(http_v3_runtime):
    runtime = http_v3_runtime
    parent, sidebar = _pair(runtime)

    def call(name, arguments, actor=parent):
        task = runtime.chat_manager.task_service.get_active_task_snapshot(parent["id"])
        return json.loads(runtime.client.portal.call(partial(
            runtime.tool_manager.execute_tool, name, arguments, workspace=parent["workspace"],
            runtime_context={"conversation_id": actor["id"], "task_conversation_id": parent["id"],
                             "run_kind": "chat", "node_id": actor["current_node_id"],
                             "task_context_mode": "attached", "permission_mode": "auto_approve",
                             "task_generation_id": task.generation_id if task else None,
                             "task_revision": task.revision if task else None},
        )))

    created = call("create_task", {"title": "命令结果核验", "steps": [
        {"stage": "验收", "title": "验证成功与失败命令的真实结果"},
    ]}, sidebar)
    before = runtime.chat_manager.task_service.get_active_task_snapshot(parent["id"])
    for name, arguments in (
        ("create_task", {"title": "不应改写", "steps": [{"title": "不应生效"}], "replace": True}),
        ("set_task_step", {"step": 1, "status": "completed", "evidence": "执行者自报"}),
        ("cancel_task", {"reason": "不应取消"}),
        ("shell", {"command": "Write-Output '不应运行'", "step": 1, "background": True}),
    ):
        assert "任务状态只能由监督者更新" in call(name, arguments)["error"]
        assert runtime.chat_manager.task_service.get_active_task_snapshot(parent["id"]) == before
    assert created["task"]["current_step"] == 1 and _runs(runtime, parent) == []
    for exit_code in (7, 0):
        command = f"Write-Output '任务只读执行证据'; exit {exit_code}"
        started = call("shell", {"command": command, "background": True})
        result = call("wait_command", {"command_run_id": started["command_run_id"], "timeout_seconds": 60})
        assert result["exit_code"] == exit_code
        assert "任务只读执行证据" in result["stdout"]
        assert runtime.chat_manager.task_service.get_active_task_snapshot(parent["id"]) == before
    finished = call("set_task_step", {"step": 1, "status": "completed", "evidence": "监督者核验了退出码 7 和 0 及其原始输出"}, sidebar)
    assert finished["completed"] and runtime.chat_manager.task_service.get_active_task_snapshot(parent["id"]) is None
    with runtime.persistence.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM task_run_bindings WHERE conversation_id = ?", (parent["id"],)).fetchone()[0] == 0


def test_supervisor_queue_serializes_inputs_and_rebases_stale_tips(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    _parent, sidebar = _pair(runtime)
    monkeypatch.setitem(SCENARIOS, "test_supervision_queue", {0: [Content("监督者正在处理"), Delay(0.5), Finish()]})
    first = _start_run(runtime, sidebar, "test_supervision_queue", "first-input", permission_mode=None)
    for index in range(2):
        response = runtime.client.post(f"/api/v1/conversations/{sidebar['id']}/messages/queue", json={
            "id": f"supervisor-input-{index}", "blocking_run_ids": [first["run_id"]],
            "request": {"content": f"echo:补充要求 {index}", "parent_node_id": sidebar["current_node_id"],
                        "provider_id": "mock", "model_id": "kimi-k2.6", "tool_permission_mode": "full_allow"},
        })
        assert response.status_code == 200, response.text
    runs = _wait_value(lambda: rows if len(rows := _runs(runtime, sidebar)) == 3 else None)
    assert all(_wait_finished(runtime, run["run_id"])["status"] == "completed" for run in runs)
    assert [run["anchor_node_id"] for run in runs[1:]] == [run["target_node_id"] for run in runs[:-1]]
    assert runtime.mock_state.errors == 0


def test_supervisor_compacts_in_place_and_preserves_new_request(http_v3_runtime):
    runtime = http_v3_runtime
    _parent, sidebar = _pair(runtime)
    runtime.mock_state.config["script"] = "test_compact_summary"
    first = _start_run(runtime, sidebar, "test_auto_compact", "supervisor-context-first", permission_mode=None)
    assert _wait_finished(runtime, first["run_id"])["status"] == "completed"
    assert runtime.client.put("/api/v1/config", json={"context_window": 200_000}).status_code == 200
    second = _start_run(runtime, sidebar, "test_after_compact", "supervisor-context-second", parent_node_id=first["target_node_id"], permission_mode=None)
    assert _wait_finished(runtime, second["run_id"])["status"] == "completed"
    records = _records(runtime, second["run_id"])
    assert sum(record.get("subtype") == "compact_boundary" for record in records) == 1
    assert all(run["kind"] == "chat" for run in _runs(runtime, sidebar))
    assert len(runtime.chat_manager.get_conversation(sidebar["id"]).nodes) == 3
    request = runtime.mock_state.snapshot()["requests"][-1]
    assert any(message["role"] == "user" and message["content"] == "test_after_compact" for message in request["messages"])
    assert runtime.mock_state.errors == 0


def test_timed_review_reads_live_background_output_and_pause_stops_owned_commands(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    monkeypatch.setitem(cfg.data, "experimental", {"supervision": {"review_interval_seconds": 1}})
    runtime.app.state.config_manager.data["tools"].update(max_result_length=8000, max_round_result_length=16000)
    parent, sidebar = _pair(runtime)
    command = f'& "{sys.executable}" -u -c "import time; print(\'后台进度证据\', flush=True); time.sleep(30)"'
    monkeypatch.setitem(SCENARIOS, "test_supervision_hold", {
        0: [ToolCall("shell", json.dumps({"command": command, "background": True})), Finish("tool_calls")],
        1: [Content("等待已有后台命令，不重复启动。"), Delay(30), Finish()],
    })
    monkeypatch.setitem(SCENARIOS, "test_supervision_start_hold", {
        0: [ToolCall("supervise", '{"action":"set_goal","objective":"test_supervision_hold"}'), Finish("tool_calls")],
        1: [Content("执行已启动"), Finish()],
    })
    monkeypatch.setitem(SCENARIOS, "test_supervision_live_review", {
        0: [ToolCall("supervise", '{"action":"status"}'), Finish("tool_calls")],
        1: [VerifyToolResult("后台进度证据"), ToolCall("notify_main_conversation", '{"message":"先核对当前后台命令，不要重复启动","expectedRunId":"{executor_run_id}"}'), Finish("tool_calls")],
        2: [VerifyToolResult('"accepted"'), Content("已观察到真实后台进度并引导，沉默不作为故障判据。"), Finish()],
    })
    runtime.mock_state.config["script"] = "test_supervision_live_review"
    initial = _start_run(runtime, sidebar, "test_supervision_start_hold", "timed-review", permission_mode=None)
    _wait_finished(runtime, initial["run_id"])
    review = _wait_value(lambda: runs[-1] if len(runs := _runs(runtime, sidebar)) == 2 else None)
    assert _wait_finished(runtime, review["run_id"])["status"] == "completed"
    # 自动续排另有覆盖；关闭定时复核后独立检查暂停及目标停止事件。
    config = execution_for_app(runtime.app).supervision.config
    config["timed_review"] = False
    assert runtime.client.put("/api/v1/config", json={"experimental": {"supervision": config}}).status_code == 200
    command_run = next(run for run in _runs(runtime, parent) if run["kind"] == "command")
    assert command_run["cancellation_parent_run_id"] is None
    assert runtime.run_manager.get_run(command_run["run_id"])["finished_at"] is None
    main_run = next(run for run in _runs(runtime, parent) if run["kind"] == "chat")
    assert any(record.get("subtype") == "delegation" and record["role"] == "tool" for record in _records(runtime, main_run["run_id"]))
    monkeypatch.setitem(SCENARIOS, "test_supervision_pause", {
        0: [ToolCall("supervise", '{"action":"status"}'), Finish("tool_calls")],
        1: [ToolCall("supervise", '{"action":"pause","goal_id":"{goal_id}","revision":{goal_revision}}'), Finish("tool_calls")],
        2: [VerifyToolResult('"paused"'), Content("目标和所属后台命令已暂停"), Finish()],
    })
    monkeypatch.setitem(SCENARIOS, "test_supervision_paused_review", {
        0: [ToolCall("supervise", '{"action":"status"}'), Finish("tool_calls")],
        1: [VerifyToolResult('"paused"'), Content("已核对暂停结果，保持暂停"), Finish()],
    })
    runtime.mock_state.config["script"] = "test_supervision_paused_review"
    current = runtime.client.get(f"/api/v1/conversations/{sidebar['id']}").json()
    pause = _start_run(runtime, current, "test_supervision_pause", "pause-owned", permission_mode=None)
    assert _wait_finished(runtime, pause["run_id"])["status"] == "completed"
    assert _wait_finished(runtime, command_run["run_id"])["status"] == "cancelled"
    assert _state(runtime, parent)["goal"]["status"] == "paused"
    assert runtime.run_manager.list_active(parent["id"]) == []
    paused_review = _wait_value(lambda: runs[-1] if len(runs := _runs(runtime, sidebar)) == 4 else None)
    assert _wait_finished(runtime, paused_review["run_id"])["status"] == "completed"
    assert runtime.mock_state.errors == 0


def test_goal_retarget_preserves_identity_usage_and_current_tool(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    parent, sidebar = _pair(runtime)
    entered, release = threading.Event(), threading.Event()
    (runtime.home / "evidence.txt").write_text("完整验收证据", encoding="utf-8")
    original = ReadFileTool.execute

    async def hold(self, **kwargs):
        if kwargs.get("path") == "evidence.txt":
            entered.set()
            await asyncio.to_thread(release.wait, 8)
        return await original(self, **kwargs)

    monkeypatch.setattr(ReadFileTool, "execute", hold)
    monkeypatch.setitem(SCENARIOS, "test_supervision_retarget", {
        0: [ToolCall("read", '{"path":"evidence.txt"}'), Finish("tool_calls")],
        1: [VerifyContext("system", "补齐全部验收条件"), ToolCall("update_goal", '{"status":"complete"}'), Finish("tool_calls")],
        2: [Content("按新目标完成"), Finish()],
    })
    runtime.mock_state.config["script"] = "test1"
    first = _control(runtime, sidebar, "set_goal", objective="test_supervision_retarget")["goal"]
    try:
        assert entered.wait(5)
        before = _state(runtime, parent)["goal"]
        changed = _control(runtime, sidebar, "set_goal", objective="补齐全部验收条件", goal_id=before["goal_id"], revision=before["revision"])["goal"]
        assert changed["goal_id"] == first["goal_id"] and changed["tokens_used"] == before["tokens_used"] > 0
        assert changed["time_used_seconds"] >= before["time_used_seconds"]
        assert len(_runs(runtime, parent)) == 1
        with pytest.raises(ValueError, match="目标已变化"):
            _control(runtime, sidebar, "set_goal", objective="过期目标", goal_id=first["goal_id"], revision=first["revision"])
        with pytest.raises(ValueError, match="预算"):
            _control(runtime, sidebar, "set_goal", objective="擅改预算", goal_id=changed["goal_id"], revision=changed["revision"], token_budget=100)
    finally:
        release.set()
    assert _wait_value(lambda: _state(runtime, parent)["goal"]["status"] == "complete")
    _wait_finished(runtime, _runs(runtime, parent)[0]["run_id"])
    assert runtime.mock_state.errors == 0


def test_user_attachments_reach_both_roles_without_cross_conversation_access(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    parent, sidebar = _pair(runtime)
    reference = runtime.chat_manager.storage.save_import_file(parent["id"], "requirements.txt", "附件中的硬性验收要求".encode("utf-8"))
    monkeypatch.setitem(SCENARIOS, "test_supervision_attachment", {
        0: [VerifyContext("system", "附件中的硬性验收要求"), ToolCall("supervise", '{"action":"set_goal","objective":"test_supervision_attachment_execute"}'), Finish("tool_calls")],
        1: [Content("附件已交给执行者"), Finish()],
    })
    monkeypatch.setitem(SCENARIOS, "test_supervision_attachment_execute", {
        0: [VerifyContext("system", "附件中的硬性验收要求"), ToolCall("update_goal", '{"status":"complete"}'), Finish("tool_calls")],
        1: [Content("附件要求已满足"), Finish()],
    })
    response = runtime.client.post(f"/api/v1/conversations/{sidebar['id']}/messages/queue", json={
        "id": "shared-attachment", "blocking_run_ids": [], "request": {
            "content": "test_supervision_attachment", "parent_node_id": sidebar["current_node_id"],
            "provider_id": "mock", "model_id": "kimi-k2.6", "import_files": [reference],
        },
    })
    assert response.status_code == 200, response.text
    assert _wait_value(lambda: _state(runtime, parent)["goal"] and _state(runtime, parent)["goal"]["status"] == "complete")
    assert runtime.mock_state.errors == 0


def test_restart_preserves_pair_and_history_but_requires_user_resume(tmp_path, mock_server, monkeypatch):
    monkeypatch.setitem(SCENARIOS, "test_supervision_restart", {0: [Content("执行中"), Delay(30), Finish()]})
    with _open_http_v3_runtime(tmp_path, mock_server) as runtime:
        parent, sidebar = _pair(runtime)
        goal = _control(runtime, sidebar, "set_goal", objective="test_supervision_restart")["goal"]
        _wait_value(lambda: any("执行中" in json.dumps(runtime.run_manager.timeline_snapshot(run["run_id"]), ensure_ascii=False)
                               for run in runtime.run_manager.list_active(parent["id"]) if run["kind"] == "chat"))
        current = _state(runtime, parent)["goal"]
        _control(runtime, sidebar, "pause", goal_id=current["goal_id"], revision=current["revision"])
        _wait_value(lambda: not runtime.run_manager.list_active(parent["id"]))
        assert _state(runtime, parent)["goal"]["reason"] == "监督暂停"
    with _open_http_v3_runtime(tmp_path, mock_server) as restored:
        service = execution_for_app(restored.app)
        restored.chat_manager.chat_repository.discard_sidebar_conversations()
        restored.client.portal.call(service.restore)
        saved = _state(restored, parent)["goal"]
        assert saved["goal_id"] == goal["goal_id"] and saved["status"] == "paused"
        assert "重启" in saved["reason"]
        assert restored.client.post(f"/api/v1/conversations/{parent['id']}/sidebar").json()["id"] == sidebar["id"]
        assert len(_runs(restored, parent)) == 1
        with pytest.raises(ValueError, match="用户点击继续"):
            _control(restored, sidebar, "resume", goal_id=saved["goal_id"], revision=saved["revision"])
        count = restored.mock_state.stream_request_count
        sleep(0.1)
        assert restored.mock_state.stream_request_count == count
        monkeypatch.setitem(SCENARIOS, "test_supervision_restart", {
            0: [VerifyContext("assistant", "执行中"), ToolCall("update_goal", '{"status":"complete"}'), Finish("tool_calls")],
            1: [Content("重启后基于原历史继续完成"), Finish()],
        })
        assert restored.client.patch(f"/api/v1/conversations/{parent['id']}/goal", json={"status": "active"}).status_code == 200
        assert _wait_value(lambda: _state(restored, parent)["goal"]["status"] == "complete")
        assert len(_runs(restored, parent)) == 2
        assert restored.mock_state.errors == 0
