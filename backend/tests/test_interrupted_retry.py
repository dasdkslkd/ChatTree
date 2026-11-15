"""启动恢复后的继续入口必须沿原运行续跑，而不是只显示一个按钮。"""
import asyncio
import json

from backend.core.runs import RunJournal, RunManager, RunStatus, canonical_run_record
from backend.core.runs.repository import MemoryRunRepository
from backend.tests.test_mock_provider_http_v3 import (
    _open_http_v3_runtime, _create_conversation, _wait_finished, _records,
)


async def seed_unfinished_tool_run(manager, conversation_id, node_id):
    run = await manager.create_run(
        conversation_id=conversation_id, kind="chat", anchor_node_id=node_id,
        target_node_id=node_id,
        metadata={"provider_id": "mock", "model_id": "mock-model", "permission_mode": "auto_approve", "task_context_mode": "attached"},
        initial_records=[canonical_run_record("message_committed", {
            "message_id": "original-user", "role": "user", "content": {"inline": "echo:已从中断位置继续"},
            "audience": "both", "created_at": 1.0,
        })],
    )
    await manager.append_events(run.run_id, [
        canonical_run_record("message_committed", {
            "message_id": "original-assistant", "role": "assistant", "content": {"inline": ""},
            "audience": "both", "created_at": 2.0, "round_index": 0,
            "tool_calls": [{"ref": ref, "tool_call_id": f"call-{ref}", "name": "read", "arguments": {"inline": '{"path":"marker.txt"}'}}
                           for ref in (0, 1)],
            "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
        }),
        canonical_run_record("tool_execution_started", {"ref": 0, "started_at": 2.0}),
        canonical_run_record("tool_result_committed", {
            "ref": 0, "result_id": "original-result", "status": "completed", "output": "已有工具结果", "created_at": 3.0,
        }),
    ])
    return run


def test_http_continue_after_startup_recovery_preserves_history(tmp_path, mock_server):
    with _open_http_v3_runtime(tmp_path, mock_server) as runtime:
        conversation = _create_conversation(runtime, "启动恢复后继续")
        run = runtime.client.portal.call(lambda: seed_unfinished_tool_run(
            runtime.run_manager, conversation["id"], conversation["current_node_id"],
        ))
    recovered = RunManager.recover_incomplete_runs(runtime.run_repository, runtime.run_manager.journal)
    assert recovered == [run.run_id]

    with _open_http_v3_runtime(tmp_path, mock_server) as resumed:
        before = _records(resumed, run.run_id)
        assert before[-1]["status"] == "interrupted"
        assert before[-2]["ref"] == 1 and before[-2]["status"] == "cancelled"
        response = resumed.client.post(f"/api/v1/runs/{run.run_id}/retry")
        assert response.status_code == 202, response.text
        assert response.json()["run_id"] == run.run_id
        assert response.json()["target_node_id"] == run.target_node_id
        assert _wait_finished(resumed, run.run_id)["status"] == "completed"
        after = _records(resumed, run.run_id)
        assert after[:len(before)-1] == before[:-1]
        assert sum(record["record_type"] == "run_finished" for record in after) == 1
        assert sum(record.get("role") == "user" for record in after) == 1
        assert len(resumed.run_manager.list_runs(conversation["id"])) == 1
        assert resumed.run_repository.get_run(run.run_id)["committed_at"] is not None
        assert resumed.client.get("/api/v1/runs/active").json() == []
        requests = resumed.mock_state.snapshot()["requests"]
        assert len(requests) == 1
        tool_messages = [message for message in requests[0]["messages"] if message["role"] == "tool"]
        assert len(tool_messages) == 2
        assert "已有工具结果" in json.dumps(tool_messages, ensure_ascii=False)
        assert "运行在工具执行前中断" in json.dumps(tool_messages, ensure_ascii=False)
        usage = resumed.client.get("/api/v1/usage/stats", params={"period": "total"}).json()["totals"]
        assert usage["calls"] == 2
        assert usage["total_tokens"] == sum(record["usage"]["total_tokens"] for record in after if record.get("usage"))
        assert resumed.client.post(f"/api/v1/runs/{run.run_id}/retry").status_code == 409


def test_memory_repository_can_resume_interrupted_run(tmp_path):
    async def scenario():
        manager = RunManager(repository=MemoryRunRepository(), journal=RunJournal(tmp_path))
        run = await seed_unfinished_tool_run(manager, "conversation", "node")
        await manager.finish_run(run.run_id, RunStatus.INTERRUPTED, "执行者中断")
        resumed = await manager.reactivate_run(run.run_id)
        assert resumed.status == RunStatus.RUNNING
        assert resumed.target_node_id == run.target_node_id
        assert manager.repository.get_run(run.run_id)["committed_at"] is None
        records = manager.read_records(run.run_id)
        assert [record["status"] for record in records if record["record_type"] == "tool_result_committed"] == ["completed", "cancelled"]
        await manager.close()
    asyncio.run(scenario())
