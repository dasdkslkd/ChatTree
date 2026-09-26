from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api.routes import agents as agents_route
from backend.api.routes import notifications as notifications_route
from backend.core.agents.runtime import AgentRuntime
from backend.core.agents.types import AgentSource
from backend.core.notifications import TaskNotificationService, TaskNotificationTransitionError
from backend.core.persistence.database import SQLitePersistence
from backend.core.persistence.repository import ChatRepository
from backend.core.persistence.run_repository import SQLiteRunRepository
from backend.core.runs import RunKind, RunManager, RunStatus
from backend.core.transcript import TranscriptAssembler


def _storage(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    repository = ChatRepository(persistence)
    conversation_id = repository.create_conversation(title="notification")
    node_id = repository.create_node(conversation_id, parent_id=None)
    runs = SQLiteRunRepository(persistence)
    service = TaskNotificationService(persistence)
    return persistence, conversation_id, node_id, runs, service


def _notifications_client(persistence: SQLitePersistence, service: TaskNotificationService) -> TestClient:
    app = FastAPI()
    app.include_router(notifications_route.router)
    app.state.persistence = persistence
    app.state.task_notification_service = service
    app.state.transcript_assembler = TranscriptAssembler(persistence)
    return TestClient(app)


def _create_run(runs, conversation_id, node_id, kind):
    metadata = {
        "workflow": {
            "script": "export default () => null",
            "args": {},
            "budget": {},
            "permission_mode": "default",
        },
        "chat": {
            "provider_id": "provider",
            "model_id": "model",
            "permission_mode": "default",
            "task_context_mode": "attached",
        },
        "subagent": {
            "agent_name": "implementer",
            "provider_id": "provider",
            "model_id": "model",
            "context_mode": "fresh",
            "task_context_mode": "detached",
            "delivery_policy": "notify",
            "permission_mode": "default",
        },
    }[kind]

    async def create():
        manager = RunManager(repository=runs)
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind=kind,
            anchor_node_id=node_id,
            target_node_id=node_id if kind == "chat" else None,
            metadata=metadata,
        )
        return run.run_id

    return asyncio.run(create())


def test_create_route_forbids_status_override_and_uses_unbound(tmp_path):
    persistence, conversation_id, node_id, runs, service = _storage(tmp_path)
    run_id = _create_run(runs, conversation_id, node_id, "workflow")
    client = _notifications_client(persistence, service)

    invalid = client.post(
        f"/conversations/{conversation_id}/task-notifications",
        json={
            "source_run_id": run_id,
            "status": "delivered",
            "summary": "bad",
        },
    )
    created = client.post(
        f"/conversations/{conversation_id}/task-notifications",
        json={
            "source_run_id": run_id,
            "source_run_kind": "workflow",
            "summary": "工作流完成",
            "content": "产物已生成",
            "notification_id": "notification-1",
        },
    )

    assert invalid.status_code == 422
    assert created.status_code == 200
    assert created.json()["notification"]["status"] == "unbound"


def test_notification_state_machine_rejects_illegal_transitions(tmp_path):
    persistence, conversation_id, node_id, runs, service = _storage(tmp_path)
    source_run_id = _create_run(runs, conversation_id, node_id, "workflow")
    delivery_run_id = _create_run(runs, conversation_id, node_id, "chat")
    service.create(
        conversation_id=conversation_id,
        source_run_id=source_run_id,
        source_run_kind="workflow",
        notification_id="notification-1",
    )

    bound = service.bind(conversation_id, "notification-1", node_id)
    service.consume(conversation_id, source_run_id, delivery_run_id)
    delivered = service.get(conversation_id, "notification-1")

    assert bound["status"] == "bound"
    assert delivered["status"] == "delivered"
    assert delivered["delivery_run_id"] == delivery_run_id
    with pytest.raises(TaskNotificationTransitionError):
        service.delete(conversation_id, "notification-1")
    with pytest.raises(TaskNotificationTransitionError):
        service.bind(conversation_id, "notification-1", node_id)


def test_consumed_notification_can_bind_later(tmp_path):
    _, conversation_id, node_id, runs, service = _storage(tmp_path)
    source_run_id = _create_run(runs, conversation_id, node_id, "subagent")
    delivery_run_id = _create_run(runs, conversation_id, node_id, "chat")
    service.create(
        conversation_id=conversation_id,
        source_run_id=source_run_id,
        notification_id="notification-1",
    )

    service.consume(conversation_id, source_run_id, delivery_run_id)
    bound = service.bind(conversation_id, "notification-1", node_id)

    assert bound["status"] == "delivered"
    assert bound["delivery_node_id"] == node_id
    assert bound["delivery_run_id"] == delivery_run_id


def test_bind_delete_do_not_create_messages_or_nodes(tmp_path):
    persistence, conversation_id, node_id, runs, service = _storage(tmp_path)
    source_run_id = _create_run(runs, conversation_id, node_id, "subagent")
    service.create(
        conversation_id=conversation_id,
        source_run_id=source_run_id,
        source_run_kind="subagent",
        notification_id="notification-1",
    )

    service.bind(conversation_id, "notification-1", node_id)
    service.delete(conversation_id, "notification-1")

    with persistence.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM run_records").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] == 1
        row = conn.execute("SELECT status FROM task_notifications").fetchone()
    assert row["status"] == "delivery_cancelled"


def test_duplicate_create_does_not_rewind_state(tmp_path):
    _, conversation_id, node_id, runs, service = _storage(tmp_path)
    source_run_id = _create_run(runs, conversation_id, node_id, "workflow")
    service.create(
        conversation_id=conversation_id,
        source_run_id=source_run_id,
        source_run_kind="workflow",
        summary="first",
        notification_id="notification-1",
    )
    service.bind(conversation_id, "notification-1", node_id)

    duplicate = service.create(
        conversation_id=conversation_id,
        source_run_id=source_run_id,
        source_run_kind="workflow",
        summary="updated",
        notification_id="notification-1",
    )

    assert duplicate["status"] == "bound"
    assert duplicate["summary"] == "updated"
    assert duplicate["delivery_node_id"] == node_id


def test_duplicate_create_cannot_change_source_run(tmp_path):
    _, conversation_id, node_id, runs, service = _storage(tmp_path)
    first_run_id = _create_run(runs, conversation_id, node_id, "workflow")
    second_run_id = _create_run(runs, conversation_id, node_id, "workflow")
    service.create(
        conversation_id=conversation_id,
        source_run_id=first_run_id,
        source_run_kind="workflow",
        notification_id="notification-1",
    )

    with pytest.raises(TaskNotificationTransitionError):
        service.create(
            conversation_id=conversation_id,
            source_run_id=second_run_id,
            source_run_kind="workflow",
            notification_id="notification-1",
        )


async def _finished_run_creates_canonical_notification(tmp_path):
    persistence, conversation_id, node_id, runs, service = _storage(tmp_path)
    run_manager = RunManager(repository=runs)
    run_manager.add_finish_listener(service.create_from_finished_run)
    run = await run_manager.create_run(
        conversation_id=conversation_id,
        kind=RunKind.SUBAGENT,
        anchor_node_id=node_id,
        summary="实现子任务",
        metadata={
            "agent_name": "implementer",
            "provider_id": "provider",
            "model_id": "model",
            "context_mode": "fresh",
            "task_context_mode": "detached",
            "delivery_policy": "notify",
            "permission_mode": "default",
        },
    )
    await run_manager.append_event(
        run.run_id,
        {
            "event_type": "message_committed",
            "message_id": "assistant-final",
            "role": "assistant",
            "content": run_manager.stored_text("子任务完成"),
            "audience": "both",
            "created_at": 1.0,
            "round_index": 0,
        },
    )
    await run_manager.finish_run(run.run_id, RunStatus.COMPLETED)

    notification = service.get(conversation_id, f"task_notification_{run.run_id}")
    assert notification["status"] == "unbound"
    assert notification["source_run_id"] == run.run_id
    assert notification["source_run_kind"] == "subagent"
    assert notification["summary"] == "实现子任务"
    assert notification["content"] == "子任务完成"


def test_finished_run_creates_canonical_notification(tmp_path):
    asyncio.run(_finished_run_creates_canonical_notification(tmp_path))


async def _wait_agent_consumes_persisted_notification(tmp_path):
    persistence, conversation_id, node_id, runs, service = _storage(tmp_path)
    run_manager = RunManager(repository=runs)
    run_manager.add_finish_listener(service.create_from_finished_run)
    parent = await run_manager.create_run(
        conversation_id=conversation_id,
        kind=RunKind.CHAT,
        anchor_node_id=node_id,
        metadata={
            "provider_id": "provider",
            "model_id": "model",
            "permission_mode": "default",
            "task_context_mode": "attached",
        },
    )
    child = await run_manager.create_run(
        conversation_id=conversation_id,
        kind=RunKind.SUBAGENT,
        anchor_node_id=node_id,
        metadata={
            "agent_name": "implementer",
            "provider_id": "provider",
            "model_id": "model",
            "context_mode": "fresh",
            "task_context_mode": "detached",
            "delivery_policy": "notify",
            "permission_mode": "default",
        },
    )
    await run_manager.append_event(
        child.run_id,
        {
            "event_type": "message_committed",
            "message_id": "assistant-final",
            "role": "assistant",
            "content": run_manager.stored_text("子任务完成"),
            "audience": "both",
            "created_at": 1.0,
            "round_index": 0,
        },
    )
    await run_manager.finish_run(child.run_id, RunStatus.COMPLETED)
    notification_id = f"task_notification_{child.run_id}"
    service.bind(conversation_id, notification_id, node_id)
    runtime = AgentRuntime(
        run_manager=run_manager,
        mailbox=None,
        subagent_executor=object(),
        capability_registry=object(),
        task_notification_service=service,
    )

    result = await runtime.wait_agent(
        source=AgentSource(conversation_id=conversation_id, run_id=parent.run_id, run_kind="chat"),
        run_ids=[child.run_id],
    )

    assert result["runs"][0]["status"] == "completed"
    persisted = TaskNotificationService(persistence).get(conversation_id, notification_id)
    assert persisted["status"] == "delivered"
    assert persisted["delivery_node_id"] == node_id
    assert persisted["delivery_run_id"] == parent.run_id


def test_wait_agent_consumes_persisted_notification(tmp_path):
    asyncio.run(_wait_agent_consumes_persisted_notification(tmp_path))


async def _silent_finished_run_does_not_create_notification(tmp_path):
    _, conversation_id, node_id, runs, service = _storage(tmp_path)
    run_manager = RunManager(repository=runs)
    run_manager.add_finish_listener(service.create_from_finished_run)
    run = await run_manager.create_run(
        conversation_id=conversation_id,
        kind=RunKind.WORKFLOW,
        anchor_node_id=node_id,
        summary="silent workflow",
        metadata={
            "script": "export default () => null",
            "args": {},
            "budget": {},
            "permission_mode": "default",
        },
    )
    await run_manager.update_metadata(run.run_id, {"delivery_policy": "silent"})
    await run_manager.append_event(
        run.run_id,
        {
            "event_type": "run_result",
            "content": "done",
            "created_at": 1.0,
        },
    )
    await run_manager.finish_run(run.run_id, RunStatus.COMPLETED)

    with pytest.raises(KeyError):
        service.get(conversation_id, f"task_notification_{run.run_id}")


def test_silent_finished_run_does_not_create_notification(tmp_path):
    asyncio.run(_silent_finished_run_does_not_create_notification(tmp_path))


def test_agent_mailbox_pending_route_is_deleted():
    app = FastAPI()
    app.include_router(agents_route.router)
    client = TestClient(app, raise_server_exceptions=False)

    response = client.get("/conversations/conv-1/agents/mailbox/pending")

    assert response.status_code == 404
