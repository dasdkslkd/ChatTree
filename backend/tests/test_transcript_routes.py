from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api.routes import conversations as conversations_route
from backend.api.routes import messages as messages_route
from backend.api.routes import notifications as notifications_route
from backend.api.routes import plans as plans_route
from backend.api.routes import runs as runs_route
from backend.api.routes import tool_results as tool_results_route
from backend.core.config.types import Message
from backend.core.persistence.blob_store import BlobStore
from backend.core.persistence.database import SQLitePersistence
from backend.core.persistence.plan_repository import SQLitePlanRepository
from backend.core.persistence.repository import ChatRepository
from backend.core.persistence.run_repository import SQLiteRunRepository
from backend.core.plans import PlanLedger
from backend.core.runs import RunJournal, RunManager
from backend.core.transcript import TranscriptAssembler


def _subagent_metadata():
    return {
        "delegated_task": "timeline",
        "agent_name": "implementer",
        "context_mode": "fresh",
        "task_context_mode": "detached",
        "delivery_policy": "notify",
        "permission_mode": "default",
    }


def test_plan_action_stream_skips_empty_delta_before_patch_projection(tmp_path):
    class ChatManagerStub:
        async def send_message_stream(self, **_kwargs):
            yield {"status": "content", "event_type": "process_content_delta", "text": ""}
            yield {"status": "content", "event_type": "process_content_delta", "text": "answer"}

    class PatchSessionStub:
        def __init__(self):
            self.payloads = []

        def feed(self, payload):
            assert payload is not None
            self.payloads.append(payload)
            return None

    class AssemblerStub:
        def __init__(self):
            self.session = PatchSessionStub()

        def patch_session(self, _run_id, _revision):
            return self.session

    async def scenario():
        manager = RunManager(journal=RunJournal(tmp_path))
        run = await manager.create_run(
            conversation_id="conversation",
            kind="chat",
            target_node_id="node",
        )
        assembler = AssemblerStub()
        stream = plans_route._plan_action_stream(
            conversation_id="conversation",
            node_id="node",
            call={},
            tool_message=Message({"role": "tool", "content": ""}),
            first_patch={"revision": 0},
            run=run,
            chat_manager=ChatManagerStub(),
            run_manager=manager,
            assembler=assembler,
            permission_mode="plan",
        )

        output = [item async for item in stream]

        assert output[-1] == "data: [DONE]\n\n"
        assert any(payload.get("text") == "answer" for payload in assembler.session.payloads)
        assert all(payload.get("text") != "" for payload in assembler.session.payloads)

    asyncio.run(scenario())


def client_for(
    assembler: TranscriptAssembler,
    run_manager: RunManager | None = None,
    *,
    raise_server_exceptions: bool = True,
) -> TestClient:
    app = FastAPI()
    app.include_router(conversations_route.router)
    app.include_router(runs_route.router)
    app.state.transcript_assembler = assembler
    app.state.run_manager = run_manager or RunManager(repository=SQLiteRunRepository(assembler.persistence))
    return TestClient(app, raise_server_exceptions=raise_server_exceptions)


def test_run_queries_project_live_and_finished_command_workflow_timelines(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    chat = ChatRepository(persistence)
    conversation_id = chat.create_conversation(title="Run projections")
    node_id = chat.create_node(conversation_id, parent_id=None, child_order=0)
    manager = RunManager(
        repository=SQLiteRunRepository(persistence),
        journal=RunJournal(tmp_path / "journal"),
    )

    async def scenario():
        command = await manager.create_run(
            conversation_id=conversation_id,
            kind="command",
            anchor_node_id=node_id,
            metadata={
                "command": "echo ready",
                "cwd": str(tmp_path),
                "shell": "powershell",
            },
        )
        await manager.append_event(command.run_id, {
            "event_type": "command_started",
            "pid": 1234,
        })
        await manager.append_event(command.run_id, {
            "event_type": "command_output",
            "channel": "stdout",
            "text": "ready\n",
        })
        await manager.update_metadata(command.run_id, {
            "shell_auto_backgrounded": True,
        })

        workflow = await manager.create_run(
            conversation_id=conversation_id,
            kind="workflow",
            anchor_node_id=node_id,
            metadata={
                "script": "export default async function workflow(ctx) {}",
                "args": {},
                "budget": {},
            },
        )
        await manager.append_event(workflow.run_id, {
            "event_type": "workflow_phase",
            "state": "started",
            "name": "collect",
            "data": {"batch": 1},
        })
        return command.run_id, workflow.run_id

    command_run_id, workflow_run_id = asyncio.run(scenario())
    client = client_for(TranscriptAssembler(persistence), manager)

    active = {
        item["run_id"]: item
        for item in client.get(
            "/runs/active",
            params={"conversation_id": conversation_id},
        ).json()
    }
    assert active[command_run_id]["metadata"]["shell_auto_backgrounded"] is True
    assert active[command_run_id]["timeline"] == {
        "revision": 2,
        "command_output": {"stdout": "ready\n", "stderr": ""},
    }
    assert active[workflow_run_id]["timeline"] == {
        "revision": 1,
        "workflow_phases": [{
            "state": "started",
            "name": "collect",
            "data": {"batch": 1},
        }],
        "workflow_logs": [],
    }

    async def finish():
        await manager.append_event(command_run_id, {
            "event_type": "run_result",
            "data": {"exit_code": 0, "duration_seconds": 0.25},
        })
        await manager.finish_run(command_run_id, "completed")
        await manager.append_event(workflow_run_id, {
            "event_type": "workflow_phase",
            "state": "finished",
            "name": "collect",
            "data": {"batch": 1},
        })
        await manager.append_event(workflow_run_id, {
            "event_type": "run_result",
            "content": "workflow completed",
            "data": {"items": 1},
        })
        await manager.finish_run(workflow_run_id, "completed")

    asyncio.run(finish())
    finished = {
        item["run_id"]: item
        for item in client.get(f"/conversations/{conversation_id}/runs").json()
    }
    assert finished[command_run_id]["timeline"] == {
        "revision": 4,
        "command_output": {"stdout": "ready\n", "stderr": ""},
        "run_result": {
            "data": {"exit_code": 0, "duration_seconds": 0.25},
        },
    }
    assert finished[workflow_run_id]["timeline"] == {
        "revision": 4,
        "workflow_phases": [
            {"state": "started", "name": "collect", "data": {"batch": 1}},
            {"state": "finished", "name": "collect", "data": {"batch": 1}},
        ],
        "workflow_logs": [],
        "run_result": {
            "content": "workflow completed",
            "data": {"items": 1},
        },
    }


def test_completed_non_subagent_sse_matches_full_canonical_reduction(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    chat = ChatRepository(persistence)
    conversation_id = chat.create_conversation(title="Completed SSE fidelity")
    node_id = chat.create_node(conversation_id, parent_id=None, child_order=0)
    chat.add_message(
        conversation_id,
        node_id,
        role="user",
        content="question",
    )
    manager = RunManager(
        repository=SQLiteRunRepository(persistence),
        journal=RunJournal(tmp_path / "journal"),
    )

    async def finish_run():
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind="chat",
            target_node_id=node_id,
        )
        await manager.append_event(run.run_id, {
            "event_type": "reasoning_delta",
            "text": "inspect",
        })
        await manager.append_event(run.run_id, {
            "event_type": "process_content_delta",
            "text": "complete answer",
        })
        await manager.finish_run(run.run_id, "completed")
        return run.run_id

    run_id = asyncio.run(finish_run())
    run = manager.get_run(run_id)
    assert run is not None
    canonical_events = manager.read_events(run_id, 0)

    replay_assembler = TranscriptAssembler(persistence)
    replay_session = replay_assembler.patch_session(run)
    for event in canonical_events[:-1]:
        assert replay_session.feed(event, emit=False) is None
    expected = replay_session.feed(canonical_events[-1])
    assert expected is not None

    response = client_for(TranscriptAssembler(persistence), manager).get(
        f"/runs/{run_id}/events"
    )
    assert response.status_code == 200
    payloads = [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]

    assert payloads == [expected]
    upserts = [
        operation["item"]
        for operation in payloads[0]["operations"]
        if operation["op"] == "upsert"
    ]
    assert any(
        item.get("type") == "assistant_process"
        and item["blocks"][0]["content"] == "inspect"
        for item in upserts
    )
    assert any(
        item.get("type") == "assistant_answer"
        and item["content"] == "complete answer"
        for item in upserts
    )
    assert response.text.endswith("data: [DONE]\n\n")


def test_subagent_run_transcript_routes_are_run_scoped(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    repository = ChatRepository(persistence)
    conversation_id = repository.create_conversation(title="Run transcript route")
    anchor_node_id = repository.create_node(conversation_id, parent_id=None, child_order=0)
    repository.add_message(
        conversation_id,
        anchor_node_id,
        role="user",
        content="parent remains isolated",
    )
    run_manager = RunManager(repository=SQLiteRunRepository(persistence))

    async def create_finished_child():
        run = await run_manager.create_run(
            conversation_id=conversation_id,
            kind="subagent",
            anchor_node_id=anchor_node_id,
            summary="timeline",
            metadata=_subagent_metadata(),
        )
        await run_manager.append_event(run.run_id, {
            "event_type": "reasoning_delta",
            "text": "inspect file",
        })
        repository.add_tool_call(
            conversation_id,
            None,
            tool_call_id="call-run-route",
            name="read",
            arguments='{"path":"hello.txt"}',
            run_id=run.run_id,
            status="running",
        )
        await run_manager.append_event(run.run_id, {
            "event_type": "tool_call_declared",
            "ref": 0,
            "tool_call_id": "call-run-route",
            "name": "read",
        })
        await run_manager.append_event(run.run_id, {
            "event_type": "tool_call_arguments",
            "ref": 0,
            "mode": "replace",
            "text": '{"path":"hello.txt"}',
        })
        await run_manager.append_event(run.run_id, {
            "event_type": "tool_calls_committed",
            "refs": [0],
        })
        await run_manager.append_event(run.run_id, {
            "event_type": "tool_execution_started",
            "ref": 0,
        })
        repository.add_tool_result(
            conversation_id,
            None,
            tool_call_id="call-run-route",
            output='{"content":"MOCK_FILE_SENTINEL_HELLO"}',
            run_id=run.run_id,
        )
        await run_manager.append_event(run.run_id, {
            "event_type": "tool_result",
                "ref": 0,
                "status": "completed",
                "output": "MOCK_FILE_SENTINEL_HELLO",
                "raw_output": '{"content":"MOCK_FILE_SENTINEL_HELLO"}',
            })
        await run_manager.append_event(run.run_id, {
            "event_type": "process_content_delta",
            "text": "final child answer",
        })
        await run_manager.finish_run(run.run_id, "completed")
        return run.run_id

    run_id = asyncio.run(create_finished_child())
    assembler = TranscriptAssembler(persistence)
    client = client_for(assembler, run_manager)

    response = client.get(f"/runs/{run_id}/transcript")
    assert response.status_code == 200
    snapshot = response.json()
    assert snapshot["scope"] == "run"
    assert snapshot["run_id"] == run_id
    assert snapshot["node_id"] is None
    assert snapshot["status"] == "completed"
    assert [item["type"] for item in snapshot["items"]] == [
        "assistant_process",
        "assistant_answer",
    ]
    assert snapshot["items"][0]["blocks"][1]["result_preview"] == (
        '{"content":"MOCK_FILE_SENTINEL_HELLO"}'
    )
    assert snapshot["items"][1]["content"] == "final child answer"

    generic_stream = client.get(f"/runs/{run_id}/events")
    assert generic_stream.status_code == 400
    assert generic_stream.json()["detail"] == (
        "subagent 运行必须使用 run transcript events"
    )

    stream = client.get(
        f"/runs/{run_id}/transcript/events",
        params={"from_revision": 0},
    )
    assert stream.status_code == 409
    assert stream.json()["detail"] == {
        "code": "snapshot_required",
        "run_id": run_id,
        "requested_revision": 0,
        "snapshot_revision": snapshot["revision"],
    }

    current = client.get(
        f"/runs/{run_id}/transcript/events",
        params={"from_revision": snapshot["revision"]},
    )
    assert current.status_code == 200
    assert current.text == "data: [DONE]\n\n"

    ahead = client.get(
        f"/runs/{run_id}/transcript/events",
        params={"from_revision": snapshot["revision"] + 1},
    )
    assert ahead.status_code == 409
    assert ahead.json()["detail"]["code"] == "cursor_ahead"

    restarted_manager = RunManager(
        repository=SQLiteRunRepository(persistence),
        journal=RunJournal(tmp_path / "restart-journal"),
    )
    restarted = client_for(TranscriptAssembler(persistence), restarted_manager).get(
        f"/runs/{run_id}/transcript"
    )
    assert restarted.status_code == 200
    assert restarted.json() == snapshot

    parent = assembler.snapshot(conversation_id, anchor_node_id)
    assert [item["type"] for item in parent["items"]] == ["user_message"]


def test_run_transcript_stream_replays_suffix_when_run_finishes_before_body_starts(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    chat = ChatRepository(persistence)
    conversation_id = chat.create_conversation(title="Transcript finish race")
    node_id = chat.create_node(conversation_id, parent_id=None, child_order=0)
    manager = RunManager(
        repository=SQLiteRunRepository(persistence),
        journal=RunJournal(tmp_path / "journal"),
    )
    assembler = TranscriptAssembler(persistence)

    async def scenario():
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind="subagent",
            anchor_node_id=node_id,
            metadata=_subagent_metadata(),
        )
        await manager.append_event(run.run_id, {
            "event_type": "reasoning_delta",
            "text": "race reasoning",
        })
        await manager.append_event(run.run_id, {
            "event_type": "process_content_delta",
            "text": "race answer",
        })
        from_revision = 1
        response = await runs_route.stream_run_transcript_events(
            run.run_id,
            from_revision=from_revision,
            run_manager=manager,
            transcript_assembler=assembler,
        )
        finished = await manager.finish_run(run.run_id, "completed")
        chunks = [chunk async for chunk in response.body_iterator]
        body = "".join(
            chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
            for chunk in chunks
        )
        payloads = [
            json.loads(line[6:])
            for line in body.splitlines()
            if line.startswith("data: ") and line != "data: [DONE]"
        ]
        assert [payload["revision"] for payload in payloads] == list(
            range(from_revision + 1, finished.event_count + 1)
        )
        assert payloads[-1]["status"] == "completed"
        assert body.endswith("data: [DONE]\n\n")

    asyncio.run(scenario())


def test_finished_run_transcript_requires_atomic_timeline_snapshot(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    chat = ChatRepository(persistence)
    conversation_id = chat.create_conversation(title="Missing run snapshot")
    node_id = chat.create_node(conversation_id, parent_id=None, child_order=0)
    manager = RunManager(repository=SQLiteRunRepository(persistence))

    async def finish_run():
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind="subagent",
            target_node_id=node_id,
            metadata=_subagent_metadata(),
        )
        await manager.append_event(run.run_id, {
            "event_type": "process_content_delta",
            "text": "answer",
        })
        await manager.finish_run(run.run_id, "completed")
        return run.run_id

    run_id = asyncio.run(finish_run())
    with persistence.connect() as conn:
        conn.execute("DELETE FROM run_timeline_snapshots WHERE run_id = ?", (run_id,))

    response = client_for(TranscriptAssembler(persistence), manager).get(
        f"/runs/{run_id}/transcript"
    )

    assert response.status_code == 500
    assert response.json()["detail"] == "finished run is missing its timeline snapshot"


def test_finished_run_transcript_rejects_snapshot_status_mismatch(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    chat = ChatRepository(persistence)
    conversation_id = chat.create_conversation(title="Invalid timeline snapshot")
    manager = RunManager(repository=SQLiteRunRepository(persistence))

    async def finish_run():
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind="subagent",
            metadata=_subagent_metadata(),
        )
        await manager.append_event(run.run_id, {
            "event_type": "process_content_delta",
            "text": "answer",
        })
        await manager.finish_run(run.run_id, "completed")
        return run.run_id

    run_id = asyncio.run(finish_run())
    snapshot = manager.repository.get_timeline_snapshot(run_id)
    assert snapshot is not None
    snapshot["state"]["status"] = "error"
    with persistence.connect() as conn:
        conn.execute(
            """
            UPDATE run_timeline_snapshots
            SET payload_inline = ?, payload_blob_id = NULL
            WHERE run_id = ?
            """,
            (json.dumps(snapshot, ensure_ascii=False), run_id),
        )

    response = client_for(
        TranscriptAssembler(persistence),
        manager,
        raise_server_exceptions=False,
    ).get(f"/runs/{run_id}/transcript")

    assert response.status_code == 500
    assert manager.repository.get_timeline_snapshot(run_id)["state"]["status"] == "error"


class _PlanActionChatManager:
    def __init__(self, node_id: str) -> None:
        self.node_id = node_id
        self.calls = []

    def get_conversation(self, conversation_id: str):
        return None

    async def send_message_stream(self, **kwargs):
        self.calls.append(kwargs)
        assert kwargs["parent_node_id"] == self.node_id
        assert kwargs["suppress_user_message"] is True
        assert kwargs["append_to_existing_node"] is True
        assert kwargs["continuation_messages"][0]["tool_call_id"] == "call-exit"
        yield {
            "status": "start",
            "content": None,
            "node_id": self.node_id,
            "target_node_id": self.node_id,
            "conversation_id": kwargs["conversation_id"],
            "run_id": kwargs["run_id"],
            "assistant_message_id": "assistant-continuation",
        }
        yield {
            "event_type": "process_content_delta",
            "text": "继续执行",
            "node_id": self.node_id,
            "target_node_id": self.node_id,
            "conversation_id": kwargs["conversation_id"],
            "run_id": kwargs["run_id"],
            "assistant_message_id": "assistant-continuation",
        }


def test_conversation_transcript_route_returns_backend_assembled_snapshot(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    repository = ChatRepository(persistence)
    conversation_id = repository.create_conversation(title="Transcript route")
    node_id = repository.create_node(conversation_id, parent_id=None, child_order=0)
    message_id = repository.add_message(
        conversation_id,
        node_id,
        role="user",
        content="hello from sqlite",
    )
    client = client_for(TranscriptAssembler(persistence))

    response = client.get(
        f"/conversations/{conversation_id}/transcript",
        params={"node_id": node_id},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["conversation_id"] == conversation_id
    assert payload["node_id"] == node_id
    assert isinstance(payload["revision"], int)
    assert payload["items"] == [
        {
            "type": "user_message",
            "id": f"message:{message_id}",
            "conversation_id": conversation_id,
            "node_id": node_id,
            "parent_node_id": None,
            "message_id": message_id,
            "content": "hello from sqlite",
            "import_files": [],
            "image_refs": [],
            "tool_permission_mode": None,
            "task_context_mode": "attached",
            "created_at": payload["items"][0]["created_at"],
        }
    ]


def test_messages_router_does_not_publish_legacy_history_routes():
    route_paths = {
        getattr(route, "path", "")
        for route in messages_route.router.routes
        if "GET" in getattr(route, "methods", set())
    }

    assert "/conversations/{conversation_id}/messages" not in route_paths
    assert "/conversations/{conversation_id}/messages/{node_id}" not in route_paths


def test_conversation_transcript_route_includes_active_run_buffer(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    repository = ChatRepository(persistence)
    conversation_id = repository.create_conversation(title="Transcript route")
    node_id = repository.create_node(conversation_id, parent_id=None, child_order=0)
    repository.add_message(conversation_id, node_id, role="user", content="hello")
    run_manager = RunManager(repository=SQLiteRunRepository(persistence))

    async def create_live_run():
        run = await run_manager.create_run(
            conversation_id=conversation_id,
            kind="chat",
            target_node_id=node_id,
            summary="live",
        )
        await run_manager.append_event(run.run_id, {
            "event_type": "assistant_message_bound",
            "assistant_message_id": "assistant-live",
        })
        await run_manager.append_event(run.run_id, {
            "event_type": "process_content_delta",
            "text": "正在回答",
        })

    asyncio.run(create_live_run())
    client = client_for(TranscriptAssembler(persistence), run_manager)

    response = client.get(
        f"/conversations/{conversation_id}/transcript",
        params={"node_id": node_id},
    )

    assert response.status_code == 200
    items = response.json()["items"]
    assert "assistant_answer" not in {item["type"] for item in items}
    process = next(item for item in items if item["type"] == "assistant_process")
    assert process["blocks"] == [
        {
            "type": "content",
            "id": f"content:{next(iter(run_manager.list_active(conversation_id)))['run_id']}:0",
            "content": "正在回答",
            "streaming": True,
        }
    ]


def test_conversation_transcript_route_returns_404_for_unknown_conversation(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    client = client_for(TranscriptAssembler(persistence))

    response = client.get("/conversations/missing/transcript", params={"node_id": "missing-tip"})

    assert response.status_code == 404


def test_conversation_transcript_route_returns_empty_items_for_empty_branch(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    repository = ChatRepository(persistence)
    conversation_id = repository.create_conversation(title="Empty")
    node_id = repository.create_node(conversation_id, parent_id=None, child_order=0)
    client = client_for(TranscriptAssembler(persistence))

    response = client.get(f"/conversations/{conversation_id}/transcript", params={"node_id": node_id})

    assert response.status_code == 200
    assert response.json() == {
        "conversation_id": conversation_id,
        "node_id": node_id,
        "revision": 0,
        "items": [],
    }


def test_tool_result_route_falls_back_to_sqlite_blob_result(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    repository = ChatRepository(persistence)
    conversation_id = repository.create_conversation(title="Tool result route")
    node_id = repository.create_node(conversation_id, parent_id=None, child_order=0)
    blob = BlobStore(persistence).put_text("0123456789")
    with persistence.connect() as conn:
        conn.execute(
            """
            INSERT INTO tool_calls (
              id,
              conversation_id,
              node_id,
              call_index,
              name,
              status,
              created_at,
              updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, strftime('%s', 'now'), strftime('%s', 'now'))
            """,
            ("call-1", conversation_id, node_id, 0, "shell", "complete"),
        )
        conn.execute(
            """
            INSERT INTO tool_results (
              id,
              conversation_id,
              node_id,
              tool_call_id,
              status,
              output_preview,
              output_blob_id,
              output_size,
              created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, strftime('%s', 'now'))
            """,
            (
                "tool-result-1",
                conversation_id,
                node_id,
                "call-1",
                "complete",
                "0123",
                blob.blob_id,
                10,
            ),
        )
    app = FastAPI()
    app.include_router(tool_results_route.router)
    app.state.persistence = persistence
    client = TestClient(app)

    response = client.get("/tool-results/tool-result-1", params={"offset": 3, "limit": 4})

    assert response.status_code == 200
    assert response.json() == {
        "tool_result_id": "tool-result-1",
        "tool_name": "shell",
        "offset": 3,
        "limit": 4,
        "next_offset": 7,
        "total_chars": 10,
        "has_more": True,
        "content": "3456",
    }


def test_plan_approve_stream_updates_tool_result_without_user_message_or_node(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    repository = ChatRepository(persistence)
    plan_repository = SQLitePlanRepository(persistence)
    ledger = PlanLedger(repository=plan_repository)
    conversation_id = repository.create_conversation(title="Plan route")
    node_id = repository.create_node(conversation_id, parent_id=None, child_order=0)
    run_repository = SQLiteRunRepository(persistence)
    run_manager = RunManager(
        repository=run_repository,
        journal=RunJournal(tmp_path / "journal"),
    )

    async def create_finished_run():
        run = await run_manager.create_run(
            conversation_id=conversation_id,
            kind="chat",
            target_node_id=node_id,
            summary="plan",
        )
        await run_manager.finish_run(run.run_id, "completed")
        return run.run_id

    run_id = asyncio.run(create_finished_run())
    plan_id = plan_repository.create_plan(
        conversation_id,
        entered_node_id=node_id,
        entered_run_id=run_id,
    )
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-exit",
        name="exit_plan_mode",
        arguments={"plan": "后端实现计划"},
        run_id=run_id,
    )
    plan_repository.await_approval(
        conversation_id,
        plan_id,
        tool_call_id="call-exit",
        node_id=node_id,
        run_id=run_id,
    )
    repository.add_tool_result(
        conversation_id,
        node_id,
        tool_result_id="result-exit",
        tool_call_id="call-exit",
        output='{"status":"awaiting_approval"}',
        run_id=run_id,
    )
    with persistence.connect() as conn:
        before_nodes = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        before_user_messages = conn.execute("SELECT COUNT(*) FROM messages WHERE role = 'user'").fetchone()[0]

    app = FastAPI()
    app.include_router(plans_route.router)
    app.state.persistence = persistence
    app.state.plan_ledger = ledger
    app.state.transcript_assembler = TranscriptAssembler(persistence)
    app.state.run_manager = run_manager
    app.state.chat_manager = _PlanActionChatManager(node_id)
    client = TestClient(app)

    response = client.post(f"/conversations/{conversation_id}/plans/{plan_id}/approve")

    assert response.status_code == 200
    patches = [
        json.loads(line.removeprefix("data: "))
        for line in response.text.splitlines()
        if line.startswith("data: {")
    ]
    assert [patch["revision"] for patch in patches] == sorted({patch["revision"] for patch in patches})
    assert "plan" not in patches[0]
    assert patches[0]["type"] == "transcript_patch"
    assert patches[0]["operations"][0]["item"]["id"] == "plan-approval:call-exit"
    assert patches[0]["operations"][0]["item"]["status"] == "approved"
    assert patches[-1]["type"] == "transcript_patch"
    final_ops = patches[-1]["operations"]
    assert any(operation["op"] == "remove" and operation["id"].startswith(f"process:{node_id}:") for operation in final_ops)
    final_answer = next(operation["item"] for operation in final_ops if operation["op"] == "upsert" and operation["item"]["type"] == "assistant_answer")
    assert final_answer["id"] == "message:assistant-continuation"
    assert final_answer["content"] == "继续执行"
    with persistence.connect() as conn:
        after_nodes = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        after_user_messages = conn.execute("SELECT COUNT(*) FROM messages WHERE role = 'user'").fetchone()[0]
        result = conn.execute(
            """
            SELECT output_preview
            FROM tool_results
            WHERE conversation_id = ? AND tool_call_id = ?
            """,
            (conversation_id, "call-exit"),
        ).fetchone()
    assert after_nodes == before_nodes
    assert after_user_messages == before_user_messages
    assert result is not None
    assert json.loads(result["output_preview"])["status"] == "approved"
    with persistence.connect() as conn:
        continuation = conn.execute(
            """
            SELECT id, anchor_node_id, target_node_id
            FROM runs
            WHERE conversation_id = ? AND id != ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (conversation_id, run_id),
        ).fetchone()
    assert continuation is not None
    assert continuation["anchor_node_id"] == node_id
    assert continuation["target_node_id"] == node_id


def test_task_notification_bind_and_delete_return_patch_for_same_item(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    repository = ChatRepository(persistence)
    conversation_id = repository.create_conversation(title="Notification route")
    node_id = repository.create_node(conversation_id, parent_id=None, child_order=0)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="workflow",
        anchor_node_id=node_id,
        summary="workflow finished",
    )
    with persistence.connect() as conn:
        conn.execute(
            """
            INSERT INTO task_notifications (
              id,
              conversation_id,
              source_run_id,
              source_run_kind,
              status,
              summary,
              content,
              created_at,
              updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, strftime('%s', 'now'), strftime('%s', 'now'))
            """,
            (
                "notification-1",
                conversation_id,
                run_id,
                "workflow",
                "unbound",
                "工作流完成",
                "产物已生成",
            ),
        )
    app = FastAPI()
    app.include_router(notifications_route.router)
    app.state.persistence = persistence
    app.state.transcript_assembler = TranscriptAssembler(persistence)
    client = TestClient(app)

    bind_response = client.post(
        f"/conversations/{conversation_id}/task-notifications/notification-1/bind",
        json={"delivery_node_id": node_id},
    )
    delete_response = client.delete(
        f"/conversations/{conversation_id}/task-notifications/notification-1"
    )

    assert bind_response.status_code == 200
    assert delete_response.status_code == 200
    bind_patch = bind_response.json()["transcript_patch"]
    delete_patch = delete_response.json()["transcript_patch"]
    assert [bind_patch["revision"], delete_patch["revision"]] == [1, 2]
    assert bind_patch["operations"][0]["item"]["id"] == "task-notification:notification-1"
    assert bind_patch["operations"][0]["item"]["status"] == "bound"
    assert delete_patch["operations"][0]["item"]["id"] == "task-notification:notification-1"
    assert delete_patch["operations"][0]["item"]["status"] == "delivery_cancelled"
    with persistence.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] == 1
