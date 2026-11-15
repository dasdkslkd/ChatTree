"""通过真实消息入口验证目标续跑、持久化、预算和排队优先级。"""
from time import sleep
import asyncio
import threading
from functools import partial
import pytest

from backend.tests.test_mock_provider_http_v3 import (
    http_v3_runtime, _create_conversation, _start_run, _wait_finished, _wait_value, _records,
)
from backend.core.persistence.execution_repository import SQLiteExecutionRepository
from backend.core.tools.code import ReadFileTool
from mock_provider.scripts import Content, Delay, Finish, Fail, SCENARIOS, ToolCall, VerifyContext


def _set_goal(runtime, conversation, objective, *, budget=None, replace=False, node_id=None):
    response = runtime.client.put(f"/api/v1/conversations/{conversation['id']}/goal", json={
        "request": {"content": objective, "parent_node_id": node_id or conversation["current_node_id"],
                    "provider_id": "mock", "model_id": "mock-model", "tool_permission_mode": "auto_approve"},
        "token_budget": budget, "replace": replace,
    })
    assert response.status_code == 200, response.text
    return response.json()


def _state(runtime, conversation):
    return runtime.client.get(f"/api/v1/conversations/{conversation['id']}/execution").json()


def _runs(runtime, conversation):
    return runtime.run_manager.list_runs(conversation_id=conversation["id"])


def test_goal_completion_is_persisted_and_usage_is_not_counted_twice(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    monkeypatch.setitem(SCENARIOS, "test_goal_complete", {
        0: [VerifyContext("system", "Current conversation goal"), ToolCall("update_goal", '{"status":"complete"}'), Finish("tool_calls")],
        1: [Content("目标已核验完成"), Finish()],
    })
    _set_goal(runtime, conversation, "test_goal_complete")
    goal = _wait_value(lambda: (value if (value := _state(runtime, conversation)["goal"])["status"] == "complete" else None))
    runs = _runs(runtime, conversation)
    assert len(runs) == 1
    _wait_finished(runtime, runs[0]["run_id"])
    service = runtime.app.state.conversation_execution
    before = service.snapshot(conversation["id"])["goal"]["tokens_used"]
    service.record_usage(runs[0]["run_id"], _records(runtime, runs[0]["run_id"]))
    saved = SQLiteExecutionRepository(runtime.persistence).goal(conversation["id"])
    assert saved["tokens_used"] == before > 0
    assert saved["goal_id"] == goal["goal_id"] and saved["status"] == "complete"
    records = _records(runtime, runs[0]["run_id"])
    assert next(record for record in records if record.get("role") == "user")["audience"] == "model"
    assert runtime.mock_state.errors == 0


def test_goal_continues_on_its_branch_and_blocks_after_three_empty_turns(http_v3_runtime):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    _set_goal(runtime, conversation, "echo:阶段汇报")
    goal = _wait_value(lambda: (value if (value := _state(runtime, conversation)["goal"])["status"] == "blocked" else None))
    runs = sorted(_runs(runtime, conversation), key=lambda run: run["created_at"])
    assert len(runs) == 3 and goal["no_progress_turns"] == 3
    assert runs[0]["anchor_node_id"] == conversation["current_node_id"]
    assert [run["anchor_node_id"] for run in runs[1:]] == [run["target_node_id"] for run in runs[:-1]]
    assert len({run["metadata"]["goal_id"] for run in runs}) == 1
    sleep(0.1)
    assert len(_runs(runtime, conversation)) == 3


def test_goal_budget_stops_automatic_work_and_can_be_edited_then_resumed(http_v3_runtime):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    _set_goal(runtime, conversation, "echo:预算边界", budget=1)
    goal = _wait_value(lambda: (value if (value := _state(runtime, conversation)["goal"])["status"] == "budget_limited" else None))
    assert goal["tokens_used"] >= 1 and len(_runs(runtime, conversation)) == 1
    _wait_finished(runtime, _runs(runtime, conversation)[0]["run_id"])
    edited = _set_goal(runtime, conversation, "echo:增加预算后继续", budget=10000, replace=True)["goal"]
    assert edited["status"] == "paused" and edited["tokens_used"] == goal["tokens_used"]
    response = runtime.client.patch(f"/api/v1/conversations/{conversation['id']}/goal", json={"status": "active"})
    assert response.status_code == 200
    _wait_value(lambda: len(_runs(runtime, conversation)) == 4)
    assert _wait_value(lambda: _state(runtime, conversation)["goal"]["status"] == "blocked")


def test_user_queue_precedes_goal_continuation_and_preserves_parent_chain(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    monkeypatch.setitem(SCENARIOS, "test_goal_queue_hold", {0: [Delay(1), Content("原任务结束"), Finish()]})
    monkeypatch.setitem(SCENARIOS, "test_goal_queue_done", {
        0: [ToolCall("update_goal", '{"status":"complete"}'), Finish("tool_calls")],
        1: [Content("目标完成"), Finish()],
    })
    run = _start_run(runtime, conversation, "test_goal_queue_hold", "goal-queue-original")
    _wait_value(lambda: runtime.mock_state.snapshot()["requests"])
    _set_goal(runtime, conversation, "test_goal_queue_done", node_id=run["target_node_id"])
    for index in range(2):
        response = runtime.client.post(f"/api/v1/conversations/{conversation['id']}/messages/queue", json={
            "id": f"goal-queue-{index}", "blocking_run_ids": [run["run_id"]] if index == 0 else [],
            "request": {"content": f"echo:排队 {index}", "parent_node_id": run["target_node_id"] if index == 0 else conversation["current_node_id"],
                        "provider_id": "mock", "model_id": "mock-model", "tool_permission_mode": "auto_approve"},
        })
        assert response.status_code == 200, response.text
    _wait_value(lambda: _state(runtime, conversation)["goal"]["status"] == "complete")
    runs = sorted(_runs(runtime, conversation), key=lambda row: row["created_at"])
    assert len(runs) == 4 and _state(runtime, conversation)["queued_messages"] == []
    assert [row["summary"] for row in runs] == ["test_goal_queue_hold", "echo:排队 0", "echo:排队 1", "test_goal_queue_done"]
    assert [row["anchor_node_id"] for row in runs[1:]] == [row["target_node_id"] for row in runs[:-1]]


def test_stop_pauses_goal_without_affecting_other_branch(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    monkeypatch.setitem(SCENARIOS, "test_goal_stop", {0: [Content("正在处理目标"), Delay(30), Finish()]})
    _set_goal(runtime, conversation, "test_goal_stop")
    run = _wait_value(lambda: next(iter(_runs(runtime, conversation)), None))
    _wait_value(lambda: runtime.mock_state.snapshot()["requests"])
    other = _start_run(runtime, conversation, "test_goal_stop", "independent-branch")
    response = runtime.client.post(f"/api/v1/runs/{other['run_id']}/stop")
    assert response.status_code == 200
    _wait_finished(runtime, other["run_id"])
    assert _state(runtime, conversation)["goal"]["status"] == "active"
    response = runtime.client.post(f"/api/v1/runs/{run['run_id']}/stop")
    assert response.status_code == 200
    _wait_finished(runtime, run["run_id"])
    assert _state(runtime, conversation)["goal"]["status"] == "paused"
    sleep(0.1)
    assert len(_runs(runtime, conversation)) == 2


def test_queue_receipt_prevents_replay_and_steer_is_atomic(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    other = _create_conversation(runtime)
    monkeypatch.setitem(SCENARIOS, "test_queue_receipt", {0: [Content("等待补充"), Delay(30), Finish()]})
    run = _start_run(runtime, conversation, "test_queue_receipt", "queue-receipt-main")
    _wait_value(lambda: runtime.mock_state.snapshot()["requests"])
    path = f"/api/v1/conversations/{conversation['id']}/messages/queue"
    payload = {"id": "queue-receipt", "blocking_run_ids": [run["run_id"]],
               "request": {"content": "echo:新的方向", "parent_node_id": run["target_node_id"],
                           "provider_id": "mock", "model_id": "mock-model"}}
    assert runtime.client.post(path, json=payload).status_code == 200
    assert runtime.client.post(path, json=payload).status_code == 200
    rejected = runtime.client.post(f"/api/v1/conversations/{other['id']}/messages/queue", json=payload)
    assert rejected.status_code == 422
    steer_path = path + "/queue-receipt/steer"
    assert runtime.client.post(steer_path, json={"expected_run_id": run["run_id"]}).status_code == 200
    _wait_finished(runtime, run["run_id"])
    assert runtime.client.post(steer_path, json={"expected_run_id": run["run_id"]}).status_code == 200
    assert runtime.client.post(path, json=payload).status_code == 200
    sleep(0.1)
    assert _state(runtime, conversation)["queued_messages"] == []
    assert len(_runs(runtime, conversation)) == 1
    assert sum(record["record_type"] == "run_input_received" for record in _records(runtime, run["run_id"])) == 1


def test_editing_goal_preserves_current_tool_and_rejects_old_completion(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    entered, release = threading.Event(), threading.Event()
    (runtime.home / "goal-evidence.txt").write_text("验收证据", encoding="utf-8")
    original = ReadFileTool.execute

    async def held_read(self, **kwargs):
        if kwargs.get("path") == "goal-evidence.txt":
            entered.set()
            await asyncio.to_thread(release.wait, 8)
        return await original(self, **kwargs)

    monkeypatch.setattr(ReadFileTool, "execute", held_read)
    monkeypatch.setitem(SCENARIOS, "test_goal_edit", {
        0: [ToolCall("read", '{"path":"goal-evidence.txt"}'), Finish("tool_calls")],
        1: [VerifyContext("system", "调整后的验收目标"), ToolCall("update_goal", '{"status":"complete"}'), Finish("tool_calls")],
        2: [Content("新目标已经完成"), Finish()],
    })
    first = _set_goal(runtime, conversation, "test_goal_edit")["goal"]
    try:
        assert entered.wait(5)
        changed = _set_goal(runtime, conversation, "调整后的验收目标", replace=True)["goal"]
        assert changed["goal_id"] == first["goal_id"]
        service = runtime.app.state.conversation_execution
        with pytest.raises(ValueError, match="目标已被用户修改"):
            runtime.client.portal.call(partial(service.change_status, conversation["id"], "complete",
                                              expected_goal_id=first["goal_id"], expected_revision=first["revision"]))
    finally:
        release.set()
    _wait_value(lambda: _state(runtime, conversation)["goal"]["status"] == "complete")
    runs = _runs(runtime, conversation)
    assert len(runs) == 1
    _wait_finished(runtime, runs[0]["run_id"])
    results = [row for row in _records(runtime, runs[0]["run_id"]) if row["record_type"] == "tool_result_committed"]
    assert len(results) == 2 and all(row["status"] == "completed" for row in results)
    assert runtime.mock_state.errors == 0


@pytest.mark.parametrize(("code", "expected_status"), [(400, "blocked"), (429, "usage_limited")])
def test_provider_failure_stops_goal_instead_of_restarting_forever(http_v3_runtime, monkeypatch, code, expected_status):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    monkeypatch.setitem(SCENARIOS, "test_goal_failure", {0: [Fail(code, '{"error":{"message":"目标执行被上游拒绝"}}')]})
    _set_goal(runtime, conversation, "test_goal_failure fail_first=99")
    assert _wait_value(lambda: _state(runtime, conversation)["goal"]["status"] == expected_status)
    assert len(_runs(runtime, conversation)) == 1
