import asyncio

from backend.core.agents.runtime import AgentRuntime
from backend.core.agents.types import AgentSource
from backend.core.persistence.database import SQLitePersistence
from backend.core.persistence.repository import ChatRepository
from backend.core.persistence.run_repository import SQLiteRunRepository
from backend.core.runs import RunKind, RunManager, RunStatus, canonical_run_record


def _subagent_metadata(agent_name="general"):
    return {
        "delegated_task": "test",
        "agent_name": agent_name,
        "provider_id": "provider",
        "model_id": "model",
        "context_mode": "fresh",
        "task_context_mode": "detached",
        "delivery_policy": "notify",
        "permission_mode": "default",
    }

async def _wait_agent_reads_terminal_subagent_snapshot():
    run_manager = RunManager()
    runtime = AgentRuntime(
        run_manager=run_manager,
        mailbox=None,
        subagent_executor=object(),
        capability_registry=object(),
    )
    run = await run_manager.create_run(
        conversation_id="conversation-1",
        kind=RunKind.SUBAGENT,
        created_by_run_id="chat-1",
        cancellation_parent_run_id=None,
        summary="general: ok",
        metadata=_subagent_metadata(),
    )
    await run_manager.update_metadata(run.run_id, {
        "task_outcome": {
            "kind": "run_finished",
            "task_status": "completed",
            "step": 2,
            "step_status": "completed",
            "run_status": "completed",
        },
    })
    await run_manager.append_event(run.run_id, canonical_run_record(
        "message_committed",
        {
            "message_id": "subagent-answer",
            "role": "assistant",
            "content": run_manager.stored_text("OK"),
            "audience": "both",
            "round_index": 0,
            "created_at": 1.0,
        },
    ))
    await run_manager.finish_run(run.run_id, RunStatus.COMPLETED)

    result = await runtime.wait_agent(
        source=AgentSource(
            conversation_id="conversation-1",
            run_id="chat-1",
            run_kind=RunKind.CHAT.value,
        ),
        run_ids=[run.run_id],
        timeout_seconds=0.01,
    )

    assert list(result) == ["runs"]
    assert result["runs"][0]["content"] == "OK"
    assert result["runs"][0]["status"] == "completed"
    assert result["runs"][0]["task_outcome"]["task_status"] == "completed"


def test_wait_agent_reads_terminal_subagent_snapshot():
    asyncio.run(_wait_agent_reads_terminal_subagent_snapshot())


async def _wait_agent_reads_workflow_error_from_timeline_snapshot(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    chat = ChatRepository(persistence)
    runs = SQLiteRunRepository(persistence)
    conversation_id = chat.create_conversation(title="workflow")
    node_id = chat.create_node(conversation_id, parent_id=None)
    run_manager = RunManager(repository=runs)
    runtime = AgentRuntime(
        run_manager=run_manager,
        mailbox=None,
        subagent_executor=object(),
        capability_registry=object(),
    )
    chat_run = await run_manager.create_run(
        conversation_id=conversation_id,
        kind=RunKind.CHAT,
        anchor_node_id=node_id,
        summary="chat",
        metadata={
            "provider_id": "provider",
            "model_id": "model",
            "permission_mode": "default",
            "task_context_mode": "attached",
        },
    )
    run = await run_manager.create_run(
        conversation_id=conversation_id,
        kind=RunKind.WORKFLOW,
        created_by_run_id=chat_run.run_id,
        cancellation_parent_run_id=None,
        anchor_node_id=node_id,
        summary="Dynamic workflow",
        metadata={
            "script": "export default () => null",
            "args": {},
            "budget": {},
        },
    )
    await run_manager.finish_run(run.run_id, RunStatus.FAILED, "workflow boom")

    result = await runtime.wait_agent(
        source=AgentSource(
            conversation_id=conversation_id,
            run_id=chat_run.run_id,
            run_kind=RunKind.CHAT.value,
        ),
        run_ids=[run.run_id],
        timeout_seconds=0.01,
    )

    assert list(result) == ["runs"]
    assert result["runs"][0]["status"] == "failed"
    assert result["runs"][0]["error"] == "workflow boom"
    assert "content" not in result["runs"][0]


def test_wait_agent_reads_workflow_error_from_timeline_snapshot(tmp_path):
    asyncio.run(_wait_agent_reads_workflow_error_from_timeline_snapshot(tmp_path))


async def _wait_agent_timeout_reports_running_progress():
    run_manager = RunManager()
    runtime = AgentRuntime(
        run_manager=run_manager,
        mailbox=None,
        subagent_executor=object(),
        capability_registry=object(),
    )
    run = await run_manager.create_run(
        conversation_id="conversation-1",
        kind=RunKind.SUBAGENT,
        created_by_run_id="chat-1",
        cancellation_parent_run_id=None,
        summary="explorer: scan",
        metadata=_subagent_metadata("explorer"),
    )
    result = await runtime.wait_agent(
        source=AgentSource(
            conversation_id="conversation-1",
            run_id="chat-1",
            run_kind=RunKind.CHAT.value,
        ),
        run_ids=[run.run_id],
        timeout_seconds=0.01,
    )

    assert list(result) == ["runs"]
    assert result["runs"][0]["status"] == "running"
    assert result["runs"][0]["timed_out"] is True
    assert set(result["runs"][0]) == {"run_id", "status", "timed_out"}


def test_wait_agent_timeout_reports_running_progress():
    asyncio.run(_wait_agent_timeout_reports_running_progress())


async def _resume_agent_reports_running_progress():
    run_manager = RunManager()
    runtime = AgentRuntime(
        run_manager=run_manager,
        mailbox=None,
        subagent_executor=object(),
        capability_registry=object(),
    )
    run = await run_manager.create_run(
        conversation_id="conversation-1",
        kind=RunKind.SUBAGENT,
        created_by_run_id="chat-1",
        cancellation_parent_run_id=None,
        summary="explorer: scan",
        metadata=_subagent_metadata("explorer"),
    )
    await run_manager.append_events(run.run_id, [
        canonical_run_record("message_committed", {
            "message_id": "subagent-tool-call",
            "role": "assistant",
            "content": run_manager.stored_text(""),
            "audience": "both",
            "round_index": 0,
            "created_at": 1.0,
            "tool_calls": [{
                "ref": 0,
                "tool_call_id": "call-1",
                "name": "glob",
                "arguments": run_manager.stored_text("{}"),
            }],
        }),
        canonical_run_record(
            "tool_execution_started",
            {"ref": 0, "started_at": 2.0},
        ),
        canonical_run_record("tool_result_committed", {
            "ref": 0,
            "result_id": "result-1",
            "status": "completed",
            "output": "ok",
            "created_at": 3.0,
        }),
    ])

    result = await runtime.resume_agent(run_id=run.run_id)

    assert result["status"] == "running"
    assert result["stream_revision"] == 3
    assert result["last_event"]["event_type"] == "tool_result_committed"
    assert result["last_event"]["tool_name"] == "glob"


def test_resume_agent_reports_running_progress():
    asyncio.run(_resume_agent_reports_running_progress())
