from __future__ import annotations

import asyncio

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api.routes import conversations as conversations_route
from backend.api.routes import runs as runs_route
from backend.api.routes import tool_results as tool_results_route
from backend.core.persistence.database import SQLitePersistence
from backend.core.persistence.repository import ChatRepository
from backend.core.persistence.run_repository import SQLiteRunRepository
from backend.core.runs import RunManager, RunStatus, canonical_run_record
from backend.core.transcript import TranscriptAssembler


CHAT_METADATA = {
    "provider_id": "provider",
    "model_id": "model",
    "permission_mode": "default",
    "task_context_mode": "attached",
}

SUBAGENT_METADATA = {
    "agent_name": "implementer",
    "provider_id": "provider",
    "model_id": "model",
    "context_mode": "fresh",
    "task_context_mode": "detached",
    "delivery_policy": "notify",
    "permission_mode": "default",
}


def _runtime(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    repository = ChatRepository(persistence)
    conversation_id = repository.create_conversation(title="Transcript")
    root_node_id = repository.create_node(conversation_id, parent_id=None)
    manager = RunManager(repository=SQLiteRunRepository(persistence))
    return persistence, repository, conversation_id, root_node_id, manager


def _client(persistence, manager):
    app = FastAPI()
    app.include_router(conversations_route.router)
    app.include_router(runs_route.router)
    app.include_router(tool_results_route.router)
    app.state.persistence = persistence
    app.state.transcript_assembler = TranscriptAssembler(persistence)
    app.state.run_manager = manager
    return TestClient(app)


def _message(manager, message_id, role, content, **extra):
    return canonical_run_record("message_committed", {
        "message_id": message_id,
        "role": role,
        "content": manager.stored_text(content),
        "audience": "both",
        "created_at": 1.0,
        **extra,
    })


def test_conversation_transcript_projects_committed_v3_records(tmp_path):
    persistence, _repository, conversation_id, root_node_id, manager = _runtime(tmp_path)

    async def create_turn():
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind="chat",
            target_node_id=root_node_id,
            metadata=CHAT_METADATA,
            initial_records=[
                _message(manager, "user-1", "user", "hello from journal"),
                _message(
                    manager,
                    "assistant-1",
                    "assistant",
                    "answer from journal",
                    round_index=0,
                ),
            ],
        )
        await manager.finish_run(run.run_id, RunStatus.COMPLETED)

    asyncio.run(create_turn())
    response = _client(persistence, manager).get(
        f"/conversations/{conversation_id}/transcript",
        params={"node_id": root_node_id},
    )

    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["type"] for item in items] == ["user_message", "assistant_answer"]
    assert items[0]["content"] == "hello from journal"
    assert items[1]["content"] == "answer from journal"


def test_conversation_transcript_includes_active_transient_buffer(tmp_path):
    persistence, _repository, conversation_id, root_node_id, manager = _runtime(tmp_path)

    async def create_live_run():
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind="chat",
            target_node_id=root_node_id,
            metadata=CHAT_METADATA,
            initial_records=[_message(manager, "user-live", "user", "question")],
        )
        await manager.append_event(run.run_id, {
            "event_type": "process_content_delta",
            "text": "正在回答",
        })
        return run.run_id

    run_id = asyncio.run(create_live_run())
    response = _client(persistence, manager).get(
        f"/conversations/{conversation_id}/transcript",
        params={"node_id": root_node_id},
    )

    assert response.status_code == 200
    process = next(
        item for item in response.json()["items"]
        if item["type"] == "assistant_process"
    )
    assert process["run_id"] == run_id
    assert process["blocks"][0]["content"] == "正在回答"


def test_transcript_patch_keeps_later_stream_content_after_user_message(tmp_path):
    persistence, _repository, conversation_id, root_node_id, manager = _runtime(tmp_path)

    async def stream_patches():
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind="chat",
            target_node_id=root_node_id,
            metadata=CHAT_METADATA,
            initial_records=[_message(manager, "user-live", "user", "question")],
        )
        session = TranscriptAssembler(persistence).patch_session(run.to_dict())
        bound = await manager.append_event(run.run_id, {
            "event_type": "assistant_message_bound",
            "assistant_message_id": "assistant-live",
        })
        assert bound is not None
        first = session.feed(bound)
        delta = await manager.append_event(run.run_id, {
            "event_type": "process_content_delta",
            "text": "正在回答",
        })
        assert delta is not None
        second = session.feed(delta)
        return first, second

    first, second = asyncio.run(stream_patches())
    assert first is not None and second is not None
    assert [
        (operation["item"]["type"], operation["index"])
        for operation in first["operations"]
        if operation["op"] == "upsert"
    ] == [("user_message", 0)]
    assert [
        (operation["item"]["type"], operation["index"])
        for operation in second["operations"]
        if operation["op"] == "upsert"
    ] == [("assistant_process", 1)]


def test_transcript_patch_reconciles_committed_message_with_streamed_text(tmp_path):
    persistence, _repository, conversation_id, root_node_id, manager = _runtime(tmp_path)

    async def create_live_run():
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind="chat",
            target_node_id=root_node_id,
            metadata=CHAT_METADATA,
            initial_records=[_message(manager, "user-live", "user", "question")],
        )
        session = TranscriptAssembler(persistence).patch_session(run.to_dict())
        reasoning_event = await manager.append_event(run.run_id, {
            "event_type": "reasoning_delta",
            "text": "先分析",
        })
        assert reasoning_event is not None
        session.feed(reasoning_event)
        content_event = await manager.append_event(run.run_id, {
            "event_type": "content_delta",
            "text": "最终回答",
        })
        assert content_event is not None
        session.feed(content_event)
        committed_event = await manager.append_event(run.run_id, _message(
            manager,
            "assistant-live",
            "assistant",
            "最终回答",
            reasoning=manager.stored_text("先分析"),
            round_index=0,
        ))
        assert committed_event is not None
        return session.feed(committed_event)

    patch = asyncio.run(create_live_run())
    assert patch is not None
    rendered = [
        operation["item"]
        for operation in patch["operations"]
        if operation["op"] == "upsert"
    ]
    process = next(item for item in rendered if item["type"] == "assistant_process")
    answer = next(item for item in rendered if item["type"] == "assistant_answer")
    assert [(block["type"], block["content"]) for block in process["blocks"]] == [
        ("reasoning", "先分析"),
    ]
    assert answer["content"] == "最终回答"


def test_conversation_transcript_shows_interrupted_run_without_process_blocks(tmp_path):
    persistence, _repository, conversation_id, root_node_id, manager = _runtime(tmp_path)

    async def create_interrupted_run():
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind="chat",
            target_node_id=root_node_id,
            metadata=CHAT_METADATA,
            initial_records=[_message(manager, "user-interrupted", "user", "question")],
        )
        await manager.finish_run(
            run.run_id,
            RunStatus.INTERRUPTED,
            "interrupted on startup",
        )
        return run.run_id

    run_id = asyncio.run(create_interrupted_run())
    response = _client(persistence, manager).get(
        f"/conversations/{conversation_id}/transcript",
        params={"node_id": root_node_id},
    )

    assert response.status_code == 200
    status = next(
        item for item in response.json()["items"]
        if item["type"] == "run_status"
    )
    assert status == {
        "type": "run_status",
        "id": f"run-status:{run_id}",
        "conversation_id": conversation_id,
        "node_id": root_node_id,
        "run_id": run_id,
        "status": "stopped",
        "message": "interrupted on startup",
    }


def test_conversation_transcript_uses_run_status_for_cancelled_process(tmp_path):
    persistence, _repository, conversation_id, root_node_id, manager = _runtime(tmp_path)

    async def create_cancelled_run():
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind="chat",
            target_node_id=root_node_id,
            metadata=CHAT_METADATA,
            initial_records=[_message(manager, "user-cancelled", "user", "question")],
        )
        await manager.append_event(run.run_id, _message(
            manager,
            "tool-round-cancelled",
            "assistant",
            "",
            round_index=0,
            tool_calls=[{
                "ref": 0,
                "tool_call_id": "call-cancelled",
                "name": "shell",
                "arguments": manager.stored_text("{}"),
            }],
        ))
        await manager.append_event(run.run_id, canonical_run_record(
            "tool_execution_started", {"ref": 0, "started_at": 2.0}
        ))
        await manager.append_event(run.run_id, canonical_run_record(
            "tool_result_committed",
            {
                "ref": 0,
                "result_id": "result-cancelled",
                "status": "completed",
                "output": "done",
                "created_at": 3.0,
            },
        ))
        await manager.append_event(run.run_id, _message(
            manager,
            "answer-cancelled",
            "assistant",
            "partial answer",
            round_index=1,
        ))
        await manager.finish_run(run.run_id, RunStatus.CANCELLED)
        return run.run_id

    run_id = asyncio.run(create_cancelled_run())
    response = _client(persistence, manager).get(
        f"/conversations/{conversation_id}/transcript",
        params={"node_id": root_node_id},
    )

    assert response.status_code == 200
    items = response.json()["items"]
    assert next(item for item in items if item["type"] == "assistant_process")["status"] == "stopped"
    assert next(item for item in items if item["type"] == "assistant_answer")["status"] == "stopped"
    assert next(item for item in items if item["type"] == "run_status") == {
        "type": "run_status",
        "id": f"run-status:{run_id}",
        "conversation_id": conversation_id,
        "node_id": root_node_id,
        "run_id": run_id,
        "status": "stopped",
    }
    assert items[-1]["type"] == "run_status"


def test_subagent_transcript_is_run_scoped_and_restart_stable(tmp_path):
    persistence, _repository, conversation_id, root_node_id, manager = _runtime(tmp_path)

    async def create_child():
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind="subagent",
            anchor_node_id=root_node_id,
            summary="inspect",
            metadata=SUBAGENT_METADATA,
            initial_records=[_message(manager, "child-user", "user", "inspect")],
        )
        await manager.append_event(run.run_id, _message(
            manager,
            "child-tool-round",
            "assistant",
            "",
            round_index=0,
            tool_calls=[{
                "ref": 0,
                "tool_call_id": "call-read",
                "name": "read",
                "arguments": manager.stored_text('{"path":"hello.txt"}'),
            }],
        ))
        await manager.append_event(run.run_id, canonical_run_record(
            "tool_execution_started", {"ref": 0, "started_at": 2.0}
        ))
        await manager.append_event(run.run_id, canonical_run_record(
            "tool_result_committed",
            {
                "ref": 0,
                "result_id": "result-read",
                "status": "completed",
                "output": "MOCK_FILE_SENTINEL_HELLO",
                "created_at": 3.0,
            },
        ))
        await manager.append_event(run.run_id, _message(
            manager,
            "child-final",
            "assistant",
            "final child answer",
            round_index=1,
        ))
        await manager.finish_run(run.run_id, RunStatus.COMPLETED)
        return run.run_id

    run_id = asyncio.run(create_child())
    client = _client(persistence, manager)
    snapshot = client.get(f"/runs/{run_id}/transcript").json()
    assert snapshot["scope"] == "run"
    assert snapshot["node_id"] is None
    assert snapshot["status"] == "completed"
    tool_block = next(
        block
        for block in snapshot["items"][0]["blocks"]
        if block["type"] == "tool_call"
    )
    assert tool_block["result_preview"] == "MOCK_FILE_SENTINEL_HELLO"
    assert snapshot["items"][1]["content"] == "final child answer"

    restarted = RunManager(repository=SQLiteRunRepository(persistence))
    assert _client(persistence, restarted).get(
        f"/runs/{run_id}/transcript"
    ).json() == snapshot


def test_tool_result_route_reads_raw_blob_by_result_index(tmp_path):
    persistence, _repository, conversation_id, root_node_id, manager = _runtime(tmp_path)
    raw = "0123456789"

    async def create_tool_result():
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind="chat",
            target_node_id=root_node_id,
            metadata=CHAT_METADATA,
            initial_records=[_message(
                manager,
                "assistant-tool",
                "assistant",
                "",
                round_index=0,
                tool_calls=[{
                    "ref": 0,
                    "tool_call_id": "call-shell",
                    "name": "shell",
                    "arguments": manager.stored_text("{}"),
                }],
            )],
        )
        await manager.append_event(run.run_id, canonical_run_record(
            "tool_execution_started", {"ref": 0, "started_at": 2.0}
        ))
        await manager.append_event(run.run_id, canonical_run_record(
            "tool_result_committed",
            {
                "ref": 0,
                "result_id": "tool-result-1",
                "status": "completed",
                "output": "0123",
                "raw_ref": manager.blob_reference(raw),
                "created_at": 3.0,
            },
        ))
        await manager.append_event(run.run_id, _message(
            manager, "assistant-final", "assistant", "done", round_index=1
        ))
        await manager.finish_run(run.run_id, RunStatus.COMPLETED)

    asyncio.run(create_tool_result())
    transcript = _client(persistence, manager).get(
        f"/conversations/{conversation_id}/transcript",
        params={"node_id": root_node_id},
    ).json()
    tool_block = next(
        block
        for item in transcript["items"]
        if item["type"] == "assistant_process"
        for block in item["blocks"]
        if block["type"] == "tool_call"
    )
    assert tool_block["tool_result_id"] == "tool-result-1"

    response = _client(persistence, manager).get(
        "/tool-results/tool-result-1",
        params={"conversation_id": conversation_id, "offset": 3, "limit": 4},
    )

    assert response.status_code == 200
    assert response.json()["content"] == "3456"
    assert response.json()["next_offset"] == 7


def test_unknown_conversation_transcript_returns_404(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    manager = RunManager(repository=SQLiteRunRepository(persistence))
    response = _client(persistence, manager).get(
        "/conversations/missing/transcript", params={"node_id": "missing"}
    )
    assert response.status_code == 404
