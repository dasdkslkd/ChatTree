"""异常退出仍须关闭执行者，并保持实时事件、日志和数据库的结束事实一致。"""
import asyncio
import sqlite3
from unittest.mock import Mock

import pytest

from backend.core.persistence.database import SQLitePersistence
from backend.core.runs import RunStatus, canonical_run_record
from backend.tests.test_mock_provider_http_v3 import (
    http_v3_runtime, _create_conversation, _start_run, _wait_finished, _wait_value, _records,
)
from backend.tests.test_run_journal_v3 import _runtime, _active_tool_run


@pytest.mark.parametrize("failure_point", ["message_committed", "tool_execution_started", "tool_result_committed"])
def test_stream_consumer_failure_closes_tools_and_persists_terminal(http_v3_runtime, monkeypatch, failure_point):
    from mock_provider.scripts import Finish, SCENARIOS, ToolCall

    runtime = http_v3_runtime
    scenario = "test_consumer_storage_failure"
    runtime.mock_state.config["script"] = scenario
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [ToolCall("read", '{"path":"marker.txt"}'), Finish("tool_calls")],
    })
    (runtime.home / "marker.txt").write_text("已读取", encoding="utf-8")
    original_append = runtime.run_manager._append_events_core
    original_get = runtime.chat_manager.get_conversation
    failed = False
    cleanup_failed = False

    async def fail_after_durable_record(run_id, payloads):
        nonlocal failed
        result = await original_append(run_id, payloads)
        if not failed and any(
            item.get("event_type") == failure_point
            and (failure_point != "message_committed" or item.get("tool_calls"))
            for item in payloads
        ):
            failed = True
            raise sqlite3.OperationalError("disk I/O error")
        return result

    def fail_cleanup_once(conversation_id):
        nonlocal cleanup_failed
        if failed and not cleanup_failed:
            cleanup_failed = True
            raise sqlite3.OperationalError("disk I/O error")
        return original_get(conversation_id)

    monkeypatch.setattr(runtime.run_manager, "_append_events_core", fail_after_durable_record)
    monkeypatch.setattr(runtime.chat_manager, "get_conversation", fail_cleanup_once)
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, scenario, scenario, permission_mode="auto_approve")
    finished = _wait_finished(runtime, run["run_id"])
    assert finished["status"] == "failed"
    assert "disk I/O error" in finished["metadata"]["error"]
    assert failed and cleanup_failed
    assert run["target_node_id"] not in runtime.chat_manager._active_controllers
    registry = runtime.app.state.producer_registry
    _wait_value(lambda: registry.task_for(run["run_id"]) is None)
    records = _records(runtime, run["run_id"])
    results = [record for record in records if record["record_type"] == "tool_result_committed"]
    assert len(results) == 1
    assert results[0]["status"] == {
        "message_committed": "cancelled", "tool_execution_started": "failed", "tool_result_committed": "completed",
    }[failure_point]
    assert records[-1]["record_type"] == "run_finished"
    assert runtime.run_repository.get_run(run["run_id"])["committed_at"] is not None
    assert runtime.client.get("/api/v1/runs/active").json() == []
    assert not runtime.run_manager.journal.path_for(conversation["id"], run["run_id"]).exists()
    assert runtime.mock_state.stream_request_count == 1


@pytest.mark.parametrize("status", [RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.INTERRUPTED])
def test_abnormal_finish_seals_only_missing_tool_results(tmp_path, status):
    async def scenario():
        _persistence, _chat, journal, manager, conversation_id, node_id = _runtime(tmp_path)
        run = await _active_tool_run(manager, conversation_id, node_id)
        await manager.append_event(run.run_id, canonical_run_record("message_committed", {
            "message_id": "parallel-tools", "role": "assistant", "content": {"inline": ""},
            "audience": "both", "created_at": 2.0, "round_index": 1,
            "tool_calls": [{"ref": ref, "tool_call_id": f"call-{ref}", "name": "read", "arguments": {"inline": "{}"}}
                           for ref in (1, 2)],
        }))
        for ref in (1, 2):
            await manager.append_event(run.run_id, canonical_run_record("tool_execution_started", {"ref": ref, "started_at": 2.0}))
        await manager.append_event(run.run_id, canonical_run_record("tool_result_committed", {
            "ref": 2, "result_id": "completed-result", "status": "completed", "output": "真实结果", "created_at": 3.0,
        }))
        # 保持订阅，验证异常补全也会出现在实时事件中。
        signal = asyncio.Event()
        manager._subscribers.setdefault(run.run_id, set()).add(signal)
        await manager.finish_run(run.run_id, status, "存储异常")
        await manager.finish_run(run.run_id, status, "存储异常")
        records = manager.repository.read_records(run.run_id)
        results = [record for record in records if record["record_type"] == "tool_result_committed"]
        assert {record["ref"]: record["status"] for record in results} == {0: "cancelled", 1: "failed", 2: "completed"}
        assert len(results) == 3
        assert next(record for record in results if record["ref"] == 2)["output"] == "真实结果"
        events = list(journal.read_stream(manager._events[run.run_id]))
        assert [event["ref"] for event in events if event["event_type"] == "tool_result_committed"] == [2, 0, 1]
        assert events[-1]["event_type"] == "run_finished"
        assert signal.is_set()
        assert manager.repository.get_run(run.run_id)["committed_at"] is not None
        assert manager.list_active() == []
        await manager.close()
    asyncio.run(scenario())


def test_successful_finish_still_rejects_missing_tool_result(tmp_path):
    async def scenario():
        _persistence, _chat, journal, manager, conversation_id, node_id = _runtime(tmp_path)
        run = await _active_tool_run(manager, conversation_id, node_id)
        with pytest.raises(ValueError, match="every declared tool call"):
            await manager.finish_run(run.run_id, RunStatus.COMPLETED)
        assert not any(record["record_type"] == "tool_result_committed" for record in journal.read_records(conversation_id, run.run_id))
        await manager.close()
    asyncio.run(scenario())


def test_database_setup_failure_closes_connection(tmp_path, monkeypatch):
    connection = Mock()
    monkeypatch.setattr(sqlite3, "connect", lambda *args: connection)
    connection.execute.side_effect = sqlite3.OperationalError("disk I/O error")
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        with SQLitePersistence(tmp_path).connect():
            pytest.fail("连接初始化失败后不能交给调用者")
    connection.close.assert_called_once()
