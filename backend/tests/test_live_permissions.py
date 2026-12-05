"""运行中的权限选择同时影响工具审批、后续调用和持久化结果。"""
import json
import os
import sys
from pathlib import Path

import pytest

from backend.core.persistence.repository import ChatRepository
from backend.tests.test_mock_provider_http_v3 import (
    http_v3_runtime, _create_conversation, _start_run, _wait_value, _wait_finished, _records,
)
from mock_provider.scripts import Content, Delay, Finish, SCENARIOS, ToolCall, VerifyContext


@pytest.mark.parametrize("mode", ["auto_approve", "full_allow", "modify_only"])
def test_pending_approval_rechecks_mode_and_persists(http_v3_runtime, monkeypatch, mode):
    runtime = http_v3_runtime
    monkeypatch.setitem(SCENARIOS, "test_live_permission", {
        0: [ToolCall("edit", json.dumps({"operation": "create", "path": name, "content": "ok"}))
            for name in ["first.txt", "second.txt"]] + [Finish("tool_calls")],
        1: [VerifyContext("system", f"Current tool permission mode: {mode}"), ToolCall("edit", '{"operation":"create","path":"third.txt","content":"ok"}'), Finish("tool_calls")],
        2: [Content("权限切换完成。"), Finish()],
    })
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, "test_live_permission", "permission", permission_mode="ask_always")
    pending = _wait_value(lambda: runtime.approval_manager.list_pending(conversation["id"]))
    assert pending[0]["tool_name"] == "edit"
    url = f"/api/v1/runs/{run['run_id']}/permission-mode"
    assert runtime.client.patch(url, json={"permission_mode": "plan"}).status_code == 409
    response = runtime.client.patch(url, json={"permission_mode": mode})
    assert response.status_code == 200, response.text
    assert response.json()["metadata"]["permission_mode"] == mode
    finished = _wait_finished(runtime, run["run_id"])
    assert finished["status"] == "completed"
    assert finished["metadata"]["permission_mode"] == mode
    assert not runtime.approval_manager.list_pending(conversation["id"])
    assert (runtime.home / "first.txt").exists()
    assert (runtime.home / "second.txt").exists()
    records = _records(runtime, run["run_id"])
    changes = [item for item in records if item["record_type"] == "permission_mode_changed"]
    assert len(changes) == 1 and changes[0]["permission_mode"] == mode
    approvals = [item for item in records if item["record_type"] == "tool_approval"]
    assert [item["phase"] for item in approvals] == ["requested", "resolved"]
    assert approvals[-1]["decision"] == "approved"
    assert not runtime.approval_manager.is_session_allowed(conversation["id"], "edit")
    node = next(item for item in ChatRepository(runtime.persistence).list_nodes(conversation["id"])
                if item["id"] == run["target_node_id"])
    assert node["tool_permission_mode"] == mode
    assert runtime.run_repository.get_run(run["run_id"])["metadata"]["permission_mode"] == mode
    # 同一分支的新运行继承改变后的权限，而不是启动时的权限。
    followup = _start_run(runtime, conversation, "test1", "next", parent_node_id=run["target_node_id"], permission_mode=None)
    assert _wait_finished(runtime, followup["run_id"])["metadata"]["permission_mode"] == mode
    assert runtime.client.patch(f"/api/v1/runs/{run['run_id']}/permission-mode", json={"permission_mode": "ask_always"}).status_code == 409


def test_tightening_while_model_streams_applies_to_next_tool(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    monkeypatch.setitem(SCENARIOS, "test_live_tighten", {
        0: [Content("准备读取"), Delay(0.8), ToolCall("glob", '{"pattern":"*.txt"}'), Finish("tool_calls")],
        1: [Content("完成"), Finish()],
    })
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, "test_live_tighten", "tighten", permission_mode="full_allow")
    _wait_value(lambda: any(event["event_type"] == "process_content_delta"
                           for event in runtime.run_manager.read_events(run["run_id"])))
    url = f"/api/v1/runs/{run['run_id']}/permission-mode"
    assert runtime.client.patch(url, json={"permission_mode": "ask_always"}).status_code == 200
    pending = _wait_value(lambda: runtime.approval_manager.list_pending(conversation["id"]))
    assert pending[0]["tool_name"] == "glob"
    assert not any(item["record_type"] == "tool_execution_started" for item in _records(runtime, run["run_id"]))
    assert runtime.client.patch(url, json={"permission_mode": "auto_approve"}).status_code == 200
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"


def test_mode_change_keeps_system_sensitive_approval(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    target = os.environ["SystemRoot"] if os.name == "nt" else "/etc"
    command = f"Get-Item -LiteralPath '{target}'" if os.name == "nt" else f"ls -ld '{target}'"
    monkeypatch.setitem(SCENARIOS, "test_live_sensitive", {
        0: [ToolCall("shell", json.dumps({"command": command})), Finish("tool_calls")],
        1: [Content("完成"), Finish()],
    })
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, "test_live_sensitive", "sensitive", permission_mode="ask_always")
    pending = _wait_value(lambda: runtime.approval_manager.list_pending(conversation["id"]))[0]
    url = f"/api/v1/runs/{run['run_id']}/permission-mode"
    assert runtime.client.patch(url, json={"permission_mode": "full_allow"}).status_code == 200
    assert runtime.approval_manager.get(pending["id"]).status == "pending"
    runtime.client.post(f"/api/v1/runs/{run['run_id']}/stop")
    _wait_finished(runtime, run["run_id"])
    assert not any(item["record_type"] == "tool_execution_started" for item in _records(runtime, run["run_id"]))


@pytest.mark.skipif(os.name != "nt", reason="requires Windows PowerShell")
def test_mode_change_distinguishes_installed_program_from_file_target(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    executable = Path(sys.executable).resolve()
    monkeypatch.setenv("ProgramFiles", str(executable.parent))
    literal = "'" + str(executable).replace("'", "''") + "'"
    binding = f"$app = {literal}"
    launch = f"{binding}; $label = 'sample-app-profile'; & $app --version"
    direct_launch = f"& {literal} --version"
    start_process = (
        f"{binding}\n$argsText = @'\n--version\n'@\n"
        "$proc = Start-Process -NoNewWindow -FilePath $app -ArgumentList $argsText -Wait -PassThru\n"
        "exit $proc.ExitCode"
    )
    use_as_file = f"{launch}; Get-Item -LiteralPath $app"
    scenario = "test_live_installed_program"
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [ToolCall("shell", json.dumps({"command": launch})), Finish("tool_calls")],
        1: [ToolCall("shell", json.dumps({"command": direct_launch})), Finish("tool_calls")],
        2: [ToolCall("shell", json.dumps({"command": start_process})), Finish("tool_calls")],
        3: [ToolCall("shell", json.dumps({"command": use_as_file})), Finish("tool_calls")],
    })
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, scenario, scenario, permission_mode="ask_always")
    run_id = run["run_id"]
    pending = _wait_value(lambda: runtime.approval_manager.list_pending(conversation["id"]))[0]
    response = runtime.client.patch(f"/api/v1/runs/{run_id}/permission-mode", json={"permission_mode": "full_allow"})
    assert response.status_code == 200

    def records_after_file_approval():
        records = _records(runtime, run_id)
        if any(item["record_type"] == "tool_approval" and item["phase"] == "requested"
               and item["approval_id"] != pending["id"] for item in records):
            return records

    records = _wait_value(records_after_file_approval)
    approvals = [item for item in records if item["record_type"] == "tool_approval"]
    assert [item["phase"] for item in approvals] == ["requested", "resolved", "requested"]
    assert approvals[1]["decision"] == "approved"
    calls = [call for item in records for call in item.get("tool_calls", [])]
    assert len(calls) == 4
    assert [item["ref"] for item in records if item["record_type"] == "tool_execution_started"] == [
        call["ref"] for call in calls[:-1]
    ]
    assert approvals[2]["ref"] == calls[-1]["ref"]
    results = [json.loads(item["output"]) for item in records if item["record_type"] == "tool_result_committed"]
    assert len(results) == 3 and all(result["stdout"].startswith("Python ") for result in results)
    assert runtime.client.post(f"/api/v1/runs/{run_id}/stop").status_code == 200
    _wait_finished(runtime, run_id)


def test_goal_continuations_keep_changed_permission(http_v3_runtime, monkeypatch):
    from backend.tests.test_conversation_goals import _set_goal, _runs, _state

    runtime = http_v3_runtime
    monkeypatch.setitem(SCENARIOS, "test_goal_live_permission", {
        0: [Content("阶段进展"), Delay(0.8), Finish()],
    })
    conversation = _create_conversation(runtime)
    _set_goal(runtime, conversation, "test_goal_live_permission")
    run = _wait_value(lambda: _runs(runtime, conversation))[0]
    url = f"/api/v1/runs/{run['run_id']}/permission-mode"
    assert runtime.client.patch(url, json={"permission_mode": "ask_always"}).status_code == 200
    _wait_value(lambda: _state(runtime, conversation)["goal"]["status"] == "blocked")
    runs = _runs(runtime, conversation)
    assert len(runs) == 3
    assert all(item["metadata"]["permission_mode"] == "ask_always" for item in runs)
    goal = runtime.app.state.conversation_execution.repository.goal(conversation["id"])
    assert goal["settings"]["tool_permission_mode"] == "ask_always"
