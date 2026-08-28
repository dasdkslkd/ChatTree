import asyncio

from backend.core.agents.runtime import AgentRuntime
from backend.core.agents.types import AgentSource
from backend.core.persistence.database import SQLitePersistence
from backend.core.persistence.repository import ChatRepository
from backend.core.persistence.run_repository import SQLiteRunRepository
from backend.core.runs import RunKind, RunManager, RunStatus


def _subagent_metadata(agent_name="general"):
    return {
        "delegated_task": "test",
        "agent_name": agent_name,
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
        metadata={
            **_subagent_metadata(),
            "task_outcome": {
                "kind": "run_finished",
                "task_status": "completed",
                "step": 2,
                "step_status": "completed",
                "run_status": "completed",
            },
        },
    )
    await run_manager.append_event(run.run_id, {
        "event_type": "process_content_delta",
        "text": "OK",
    })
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
    await run_manager.append_events(run.run_id, [
        {"event_type": "tool_call_declared", "ref": 0, "tool_call_id": "call-1", "name": "glob"},
        {"event_type": "tool_call_arguments", "ref": 0, "mode": "replace", "text": "{}"},
        {"event_type": "tool_calls_committed", "refs": [0]},
        {"event_type": "tool_execution_started", "ref": 0},
    ])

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
        {"event_type": "tool_call_declared", "ref": 0, "tool_call_id": "call-1", "name": "glob"},
        {"event_type": "tool_call_arguments", "ref": 0, "mode": "replace", "text": "{}"},
        {"event_type": "tool_calls_committed", "refs": [0]},
        {"event_type": "tool_execution_started", "ref": 0},
        {"event_type": "tool_result", "ref": 0, "status": "completed", "output": "ok"},
    ])

    result = await runtime.resume_agent(run_id=run.run_id)

    assert result["status"] == "running"
    assert result["event_count"] == 5
    assert result["last_event"]["event_type"] == "tool_result"
    assert result["last_event"]["tool_name"] == "glob"


def test_resume_agent_reports_running_progress():
    asyncio.run(_resume_agent_reports_running_progress())
