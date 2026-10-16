from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api.routes import conversations as conversations_route
from backend.api.routes import runs as runs_route
from backend.api.routes import tool_results as tool_results_route
from backend.api.routes.notifications import _notification_patch
from backend.api.routes.plans import _patch_for_tool_call
from backend.core.config.config import cfg
from backend.core.persistence.database import SQLitePersistence
from backend.core.persistence.repository import ChatRepository
from backend.core.persistence.run_repository import SQLiteRunRepository
from backend.core.runs import RunManager, RunStatus, canonical_run_record, canonical_usage_event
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


def test_transcript_pages_keep_whole_nodes_and_original_identifiers(tmp_path, monkeypatch):
    persistence, repository, conversation_id, root, manager = _runtime(tmp_path)
    nodes = []
    contents = ["早期甲" * 500, "早期乙" * 500, "```python\n" + "过程🙂" * 12000 + "\n```", "最近甲" * 500, "最近乙" * 500]

    async def complete():
        parent = root
        for index, content in enumerate(contents):
            node = repository.create_node(conversation_id, parent_id=parent)
            nodes.append(node)
            run = await manager.create_run(
                conversation_id=conversation_id, kind="chat", target_node_id=node,
                metadata=CHAT_METADATA,
                initial_records=[_message(manager, f"user-page-{index}", "user", "问题"),
                                 _message(manager, f"answer-page-{index}", "assistant", content)],
            )
            await manager.finish_run(run.run_id, RunStatus.COMPLETED)
            parent = node

    asyncio.run(complete())
    assembler = TranscriptAssembler(persistence)
    full = assembler.snapshot(conversation_id, nodes[-1])
    first = assembler.snapshot(conversation_id, nodes[-1], budget_bytes=32768)
    assert first["node_ids"] == nodes[-2:]
    assert first["next_cursor"] == nodes[-2]
    assert first["branch_node_ids"] == [root, *nodes]
    assert {item["node_id"] for item in first["items"]} == set(nodes[-2:])

    loaded = []
    load_messages = assembler._load_messages
    def observed(conn, conversation_id, node_ids):
        loaded.extend(node_ids)
        return load_messages(conn, conversation_id, node_ids)
    monkeypatch.setattr(assembler, "_load_messages", observed)
    middle = assembler.snapshot(conversation_id, nodes[-1], before=first["next_cursor"], budget_bytes=32768)
    assert middle["node_ids"] == [nodes[2]]
    assert loaded == [nodes[2]], "超预算节点单独成页，不读取更早节点的正文"
    assert middle["items"][-1]["content"] == contents[2]
    assert len(json.dumps(middle["items"], ensure_ascii=False).encode("utf-8")) > 32768
    older = assembler.snapshot(conversation_id, nodes[-1], before=middle["next_cursor"], budget_bytes=32768)
    assert older["next_cursor"] is None
    assert older["items"] + middle["items"] + first["items"] == full["items"]
    assert {**older["run_revisions"], **middle["run_revisions"], **first["run_revisions"]} == full["run_revisions"]

    new_tip = repository.create_node(conversation_id, parent_id=nodes[-1])
    stable = assembler.snapshot(conversation_id, new_tip, before=first["next_cursor"], budget_bytes=32768)
    assert stable["items"] == middle["items"], "尾部增长不改变旧节点游标"
    client = _client(persistence, manager)
    page = client.get(f"/conversations/{conversation_id}/transcript", params={"node_id": nodes[-1], "budget_bytes": 32768})
    assert page.status_code == 200
    assert page.json() == first
    invalid = client.get(f"/conversations/{conversation_id}/transcript", params={"node_id": nodes[-1], "before": new_tip})
    assert invalid.status_code == 409


def test_transcript_page_default_budget_and_empty_root(tmp_path):
    persistence, _repository, conversation_id, root, manager = _runtime(tmp_path)
    client = _client(persistence, manager)
    response = client.get(f"/conversations/{conversation_id}/transcript", params={"node_id": root})
    assert response.status_code == 200
    page = response.json()
    assert page["items"] == []
    assert page["node_ids"] == [root]
    assert page["next_cursor"] is None


def test_live_status_and_progress_reuse_node_history(tmp_path, monkeypatch):
    persistence, _repository, conversation_id, node_id, manager = _runtime(tmp_path)
    assembler = TranscriptAssembler(persistence)
    queries = []
    connect = persistence.connect

    @contextmanager
    def observed_connect():
        with connect() as conn:
            conn.set_trace_callback(queries.append)
            yield conn

    monkeypatch.setattr(persistence, "connect", observed_connect)

    async def scenario():
        run = await manager.create_run(
            conversation_id=conversation_id, kind="chat", target_node_id=node_id,
            metadata=CHAT_METADATA,
            initial_records=[_message(manager, "user-cache", "user", "question")],
        )
        assert assembler._load_node_projection(conversation_id, node_id)["runs"][0]["run_id"] == run.run_id
        session = assembler.patch_session(run.to_dict())
        session.restore(manager.timeline_snapshot(run.run_id))
        session.restored_patch()
        session.feed(await manager.append_event(run.run_id, _message(
            manager, "tool-cache", "assistant", "", tool_calls=[{
                "ref": 0, "tool_call_id": "cache-read", "name": "read",
                "arguments": {"inline": '{"path":"hello.txt"}'},
            }], round_index=0,
        )))
        events = [
            {"event_type": "tool_execution_started", "ref": 0, "started_at": 2.0},
            {"event_type": "tool_progress", "ref": 0, "phase": "read"},
            {"event_type": "provider_status", "phase": "waiting", "started_at": 2.0, "retry_count": 0, "error_code": None},
            {"event_type": "provider_status", "phase": "active", "started_at": 2.0, "retry_count": 0, "error_code": None},
            {"event_type": "content_delta", "text": "正文"},
            canonical_usage_event({"input_tokens": 5, "output_tokens": 2, "total_tokens": 7}),
        ]
        for payload in events:
            event = await manager.append_event(run.run_id, payload)
            queries.clear()
            session.feed(event)
            assert queries == [], payload["event_type"]
        event = await manager.append_event(run.run_id, canonical_run_record("tool_result_committed", {
            "ref": 0, "result_id": "cache-result", "status": "completed", "output": "读取完成", "created_at": 3.0,
        }))
        session.feed(event)
        session.feed(await manager.append_event(run.run_id, _message(manager, "answer-cache", "assistant", "正文", round_index=1)))
        await manager.finish_run(run.run_id, RunStatus.COMPLETED)
        session.restore(manager.timeline_snapshot(run.run_id))
        terminal = session.restored_patch()
        assert [op["item"] for op in terminal["operations"] if op["op"] == "upsert"] == assembler.snapshot(conversation_id, node_id)["items"]

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED])
def test_node_projection_does_not_read_sibling_records(tmp_path, monkeypatch, status):
    persistence, repository, conversation_id, root, manager = _runtime(tmp_path)
    target = repository.create_node(conversation_id, parent_id=root)
    sibling = repository.create_node(conversation_id, parent_id=root)
    run_repository = SQLiteRunRepository(persistence)

    async def history():
        for node in (root, target, sibling):
            run = await manager.create_run(
                conversation_id=conversation_id, kind="chat", target_node_id=node,
                metadata={**CHAT_METADATA, "task_context_mode": "detached"},
                initial_records=[
                    _message(manager, "u-" + node, "user", "问题", slash_command={
                        "name": "review", "args": "target", "tool_policy": "inherit",
                        "persistence_policy": "record", "run_kind": "chat",
                    }),
                    _message(manager, "a-" + node, "assistant", "历史正文" * 1000, round_index=0),
                ],
            )
            await manager.append_events(run.run_id, [
                canonical_run_record("provider_status", {
                    "phase": "retry_wait", "started_at": 2.0, "retry_count": 1, "error_code": "rate_limit",
                }),
                canonical_run_record("permission_mode_changed", {"permission_mode": "auto_approve", "changed_at": 3.0}),
            ])
            await manager.finish_run(run.run_id, status)

    asyncio.run(history())
    expected = [node for node in repository.list_nodes(conversation_id) if node["id"] in {root, target}]
    assert repository.list_nodes(conversation_id, tip_node_id=target) == expected
    for run in run_repository.list_runs(conversation_id):
        assert run == run_repository.get_run(run["id"])
    target_runs = run_repository.list_runs(conversation_id, node_ids=[target])
    assert len(target_runs) == 1
    assert target_runs[0]["target_node_id"] == target
    allowed_runs = {run["id"] for run in run_repository.list_runs(conversation_id, node_ids=[root, target])}
    connect = persistence.connect
    records_read = []

    @contextmanager
    def observed_connect():
        with connect() as conn:
            def row_factory(cursor, values):
                row = sqlite3.Row(cursor, values)
                if "payload_json" in row.keys():
                    if "node_id" in row.keys():
                        assert row["node_id"] in {root, target}
                    if "run_id" in row.keys():
                        assert row["run_id"] in allowed_runs
                    records_read.append(row["record_type"])
                return row
            conn.row_factory = row_factory
            yield conn

    monkeypatch.setattr(persistence, "connect", observed_connect)
    assembler = TranscriptAssembler(persistence)
    projection = assembler._load_node_projection(conversation_id, target)
    assert projection["node"] == expected[-1]
    assert len(projection["runs"]) == 1
    records_read.clear()
    assert run_repository.list_runs(conversation_id, node_ids=[target]) == target_runs
    assert records_read == ["run_opened", "message_committed", "provider_status", "permission_mode_changed", "run_finished"]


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
                    created_at=1788686966.6633654,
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
    assert items[1]["created_at"] == 1788686966.6633654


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


@pytest.mark.parametrize(("retry_mode", "terminal_status"), [
    ("manual", RunStatus.FAILED),
    ("manual", RunStatus.CANCELLED),
    ("automatic", None),
])
def test_retry_keeps_committed_text_and_uses_its_own_run_duration(tmp_path, monkeypatch, retry_mode, terminal_status):
    persistence, _repository, conversation_id, node_id, manager = _runtime(tmp_path)
    assembler = TranscriptAssembler(persistence)
    clock = [100.0]
    monkeypatch.setattr("backend.core.runs.run_manager.time", lambda: clock[0])
    monkeypatch.setattr("backend.core.transcript.time.time", lambda: clock[0])

    async def scenario():
        previous = await manager.create_run(
            conversation_id=conversation_id, kind="chat", target_node_id=node_id,
            metadata=CHAT_METADATA,
            initial_records=[_message(manager, "previous-answer", "assistant", "上一轮回答",
                                      reasoning=manager.stored_text("上一轮思考"))],
        )
        clock[0] = 105.0
        await manager.finish_run(previous.run_id, RunStatus.COMPLETED)
        clock[0] = 200.0
        run = await manager.create_run(
            conversation_id=conversation_id, kind="chat", target_node_id=node_id,
            metadata=CHAT_METADATA,
            initial_records=[_message(manager, "retry-question", "user", "继续")],
        )
        await manager.append_event(run.run_id, _message(
            manager, "retry-round", "assistant", "已提交正文", round_index=0,
            reasoning=manager.stored_text("已提交思考"),
            tool_calls=[{"ref": 0, "tool_call_id": "retry-read", "name": "read",
                         "arguments": manager.stored_text('{"path":"hello.txt"}')}],
        ))
        await manager.append_event(run.run_id, canonical_run_record("tool_result_committed", {
            "ref": 0, "result_id": "retry-result", "status": "completed",
            "output": "读取完成", "created_at": 205.0,
        }))
        if retry_mode == "manual":
            clock[0] = 210.0
            await manager.finish_run(run.run_id, terminal_status, "连接中断" if terminal_status == RunStatus.FAILED else None)
            await manager.reactivate_run(run.run_id)
        clock[0] = 300.0

        def check(items):
            processes = [item for item in items if item["type"] == "assistant_process" and item["run_id"] == run.run_id]
            assert len(processes) == 1
            assert processes[0]["duration_ms"] == 100_000
            blocks = processes[0]["blocks"]
            assert [block["type"] for block in blocks] == ["reasoning", "content", "tool_call"]
            assert [block["content"] for block in blocks[:2]] == ["已提交思考", "已提交正文"]
            assert blocks[2]["tool_result_id"] == "retry-result"

        with _client(persistence, manager) as client:
            page = client.get(f"/conversations/{conversation_id}/transcript", params={"node_id": node_id}).json()
            check(page["items"])
            assert page["run_revisions"][run.run_id] == manager.get_run(run.run_id)["stream_revision"]

            # 无新事件时的恢复与已有新事件时的恢复必须保留同一份历史。
            session = assembler.patch_session(manager.get_run(run.run_id))
            snapshot = manager.timeline_snapshot(run.run_id)
            assert snapshot["revision"] == manager.get_run(run.run_id)["stream_revision"]
            session.restore(snapshot)
            check([op["item"] for op in session.restored_patch()["operations"] if op["op"] == "upsert"])
            event = await manager.append_event(run.run_id, {
                "event_type": "provider_status", "phase": "waiting", "started_at": 300.0,
                "retry_count": 1, "error_code": None,
            })
            session.feed(event)
            stream = runs_route._subscribe_sse(manager, assembler, run.run_id)
            try:
                patch = json.loads((await anext(stream)).removeprefix("data: "))
                check([op["item"] for op in patch["operations"] if op["op"] == "upsert"])
            finally:
                await stream.aclose()

            for payload in [
                {"event_type": "reasoning_delta", "text": "未提交思考"},
                {"event_type": "process_content_delta", "text": "未提交正文"},
                {"event_type": "provider_status", "phase": "retrying", "started_at": 300.0,
                 "retry_count": 2, "error_code": "NETWORK"},
            ]:
                session.feed(await manager.append_event(run.run_id, payload))
            check(list(session._emitted.values()))
            check(client.get(f"/conversations/{conversation_id}/transcript", params={"node_id": node_id}).json()["items"])
            restored = assembler.patch_session(manager.get_run(run.run_id))
            restored.restore(manager.timeline_snapshot(run.run_id))
            check([op["item"] for op in restored.restored_patch()["operations"] if op["op"] == "upsert"])
            await manager.append_event(run.run_id, _message(manager, "retry-answer", "assistant", "重试完成"))
            await manager.finish_run(run.run_id, RunStatus.COMPLETED)
            check(assembler.snapshot(conversation_id, node_id)["items"])

    asyncio.run(scenario())


def test_provider_wait_status_survives_snapshot_and_is_removed_before_retry_output(tmp_path):
    persistence, _repository, conversation_id, node_id, manager = _runtime(tmp_path)
    assembler = TranscriptAssembler(persistence)

    async def scenario():
        run = await manager.create_run(
            conversation_id=conversation_id, kind="chat", target_node_id=node_id,
            metadata=CHAT_METADATA,
            initial_records=[_message(manager, "question", "user", "继续回答")],
        )
        session = assembler.patch_session(run.to_dict())
        await manager.append_event(run.run_id, {"event_type": "process_content_delta", "text": "已有内容"})
        status = {"phase": "retry_wait", "started_at": 123.0, "retry_count": 2, "error_code": "503"}
        event = await manager.append_event(run.run_id, {"event_type": "provider_status", **status})
        for previous in manager.read_events(run.run_id, 0)[:-1]:
            session.feed(previous)
        patch = session.feed(event)
        card = next(op["item"] for op in patch["operations"] if op["op"] == "upsert" and op["item"]["type"] == "run_status")
        assert card["provider_status"] == status

        restored = assembler.patch_session(run.to_dict())
        restored.restore(manager.timeline_snapshot(run.run_id))
        snapshot_patch = restored.restored_patch()
        assert any(op.get("item", {}).get("provider_status") == status for op in snapshot_patch["operations"])
        with _client(persistence, manager) as client:
            items = client.get(f"/conversations/{conversation_id}/transcript", params={"node_id": node_id}).json()["items"]
        assert next(item for item in items if item["type"] == "run_status")["provider_status"] == status

        event = await manager.append_event(run.run_id, {
            "event_type": "provider_status", **status,
            "phase": "retrying", "started_at": 130.0, "retry_count": 3,
        })
        retry_patch = session.feed(event)
        assert {"op": "remove", "id": card["id"]} in retry_patch["operations"]
        event = await manager.append_event(run.run_id, {"event_type": "process_content_delta", "text": "，继续输出"})
        output_patch = session.feed(event)
        assert output_patch["operations"][0]["op"] == "upsert"
        assert session.reducer.snapshot()["entries"][-1]["block"]["content"] == "，继续输出"
        assert not any(op.get("item", {}).get("type") == "run_status" for op in output_patch["operations"])
        await manager.append_event(run.run_id, _message(manager, "answer", "assistant", "，继续输出"))
        await manager.finish_run(run.run_id, RunStatus.COMPLETED)
        assert manager.timeline_snapshot(run.run_id)["state"]["provider_status"] is None

    asyncio.run(scenario())


def test_provider_error_is_persisted_but_cleared_when_continuation_starts(tmp_path):
    persistence, _repository, conversation_id, node_id, manager = _runtime(tmp_path)
    assembler = TranscriptAssembler(persistence)

    async def scenario():
        parent = await manager.create_run(
            conversation_id=conversation_id, kind="chat", target_node_id=node_id, metadata=CHAT_METADATA,
            initial_records=[_message(manager, "question", "user", "继续回答")],
        )
        status = {"phase": "error", "started_at": 123.0, "retry_count": 2, "error_code": "TIMEOUT"}
        await manager.append_event(parent.run_id, _message(manager, "parent-partial", "assistant", "前半段"))
        await manager.append_event(parent.run_id, {"event_type": "provider_status", **status})
        await manager.finish_run(parent.run_id, RunStatus.FAILED, "供应商响应超时")
        snapshot = TranscriptAssembler(persistence).snapshot(conversation_id, node_id)
        card = next(item for item in snapshot["items"] if item["type"] == "run_status")
        assert card["provider_status"] == status
        assert card["message"] == "供应商响应超时"
        parent_session = assembler.patch_session(parent.to_dict())
        parent_session.restore(manager.timeline_snapshot(parent.run_id))
        parent_session.restored_patch()

        child = await manager.create_run(
            conversation_id=conversation_id, kind="chat", anchor_node_id=node_id,
            created_by_run_id=parent.run_id, metadata=CHAT_METADATA,
        )
        await manager.bind_target_node(child.run_id, node_id)
        child_session = assembler.patch_session(child.to_dict())
        event = await manager.append_event(child.run_id, {
            "event_type": "provider_status", "phase": "retrying",
            "started_at": 130.0, "retry_count": 3, "error_code": None,
        })
        patch = child_session.feed(event)
        assert patch["reset"] is True
        assert all(operation.get("item", {}).get("id") != card["id"] for operation in patch["operations"])
        assert not any(op.get("item", {}).get("type") == "run_status" for op in patch["operations"])
        # 续写收到用量和正文后，状态项仍不能带回父运行的错误。
        event = await manager.append_event(child.run_id, canonical_usage_event({"output_tokens": 1}))
        patch = child_session.feed(event)
        live_status = next(op["item"] for op in patch["operations"] if op.get("item", {}).get("type") == "run_status")
        assert live_status["status"] == "running"
        assert "message" not in live_status
        child_session.feed(await manager.append_event(child.run_id, {"event_type": "process_content_delta", "text": "后半段"}))
        with _client(persistence, manager) as client:
            items = client.get(f"/conversations/{conversation_id}/transcript", params={"node_id": node_id}).json()["items"]
        assert "message" not in next(item for item in items if item["type"] == "run_status")
        patch = child_session.feed(await manager.append_event(child.run_id, _message(manager, "child-answer", "assistant", "后半段")))
        answer = next(op["item"] for op in patch["operations"] if op.get("item", {}).get("type") == "assistant_answer")
        assert answer["content"] == "前半段后半段"
        assert {"op": "remove", "id": "message:parent-partial"} in patch["operations"]
        await manager.finish_run(child.run_id, RunStatus.CANCELLED)
        assert manager.timeline_snapshot(child.run_id)["state"]["provider_status"] is None
        final_answers = [item for item in TranscriptAssembler(persistence).snapshot(conversation_id, node_id)["items"] if item["type"] == "assistant_answer"]
        assert len(final_answers) == 1
        assert final_answers[0]["content"] == "前半段后半段"
        assert final_answers[0]["status"] == "stopped"

    asyncio.run(scenario())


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
            created_at=1788686966.6633654,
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
    assert answer["created_at"] == 1788686966.6633654


def test_transcript_hides_whitespace_but_restores_it_before_later_text(tmp_path):
    persistence, _repository, conversation_id, node_id, manager = _runtime(tmp_path)
    assembler = TranscriptAssembler(persistence)

    async def stream_and_restore():
        run = await manager.create_run(
            conversation_id=conversation_id, kind="chat", target_node_id=node_id,
            metadata=CHAT_METADATA,
            initial_records=[_message(manager, "question", "user", "继续")],
        )
        await manager.append_event(run.run_id, {"event_type": "content_delta", "text": "\n\n"})
        snapshot = manager.timeline_snapshot(run.run_id)
        assert snapshot["state"]["entries"][0]["block"]["content"] == "\n\n"
        session = assembler.patch_session(run.to_dict())
        session.restore(snapshot)
        assert not any(op.get("item", {}).get("type") == "assistant_process"
                       for op in session.restored_patch()["operations"])
        event = await manager.append_event(run.run_id, {"event_type": "content_delta", "text": "第一段。\n\n第二段。"})
        patch = session.feed(event)
        process = next(op["item"] for op in patch["operations"]
                       if op["op"] == "upsert" and op["item"]["type"] == "assistant_process")
        assert process["blocks"][0]["content"] == "\n\n第一段。\n\n第二段。"
        await manager.finish_run(run.run_id, RunStatus.CANCELLED)

    asyncio.run(stream_and_restore())


@pytest.mark.parametrize("audience", ["both", "model", "internal"])
def test_final_reasoning_projection_respects_message_audience(tmp_path, audience):
    persistence, _repository, conversation_id, node_id, manager = _runtime(tmp_path)

    async def complete():
        run = await manager.create_run(
            conversation_id=conversation_id, kind="chat", target_node_id=node_id,
            metadata=CHAT_METADATA,
            initial_records=[_message(manager, "answer", "assistant", "回答",
                                      reasoning=manager.stored_text("思考"), audience=audience)],
        )
        await manager.finish_run(run.run_id, RunStatus.COMPLETED)

    asyncio.run(complete())
    items = _client(persistence, manager).get(
        f"/conversations/{conversation_id}/transcript", params={"node_id": node_id},
    ).json()["items"]
    assert [item["type"] for item in items] == (["assistant_process", "assistant_answer"] if audience == "both" else [])
    if audience == "both":
        assert items[0]["blocks"][0]["content"] == "思考"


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
    input_text = "检查完整输入。\n" + "子代理必须读取这段完整任务说明。" * 2500

    async def create_child():
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind="subagent",
            anchor_node_id=root_node_id,
            summary="inspect",
            metadata=SUBAGENT_METADATA,
            initial_records=[_message(manager, "child-user", "user", input_text)],
        )
        assembler = TranscriptAssembler(persistence)
        live_events = manager.read_events(run.run_id, 0)
        initial_records = manager.read_records(run.run_id, 0)[:2]
        live_snapshot = assembler.run_snapshot(
            manager.get_run(run.run_id), live_events,
            initial_records=initial_records,
        )
        assert live_snapshot["items"][0]["content"] == input_text
        session = assembler.run_patch_session(
            manager.get_run(run.run_id), initial_records=initial_records,
        )
        session.prime(live_events)
        assert session.items[0]["content"] == input_text
        first_event = await manager.append_event(run.run_id, _message(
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
        session.feed(first_event, run=manager.get_run(run.run_id))
        assert session.items[0]["content"] == input_text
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
    assert snapshot["items"][0]["type"] == "user_message"
    assert snapshot["items"][0]["content"] == input_text
    assert sum(item["type"] == "user_message" for item in snapshot["items"]) == 1
    process = next(item for item in snapshot["items"] if item["type"] == "assistant_process")
    tool_block = next(block for block in process["blocks"] if block["type"] == "tool_call")
    assert tool_block["result_preview"] == "MOCK_FILE_SENTINEL_HELLO"
    assert next(item for item in snapshot["items"] if item["type"] == "assistant_answer")["content"] == "final child answer"

    restarted = RunManager(repository=SQLiteRunRepository(persistence))
    assert _client(persistence, restarted).get(
        f"/runs/{run_id}/transcript"
    ).json() == snapshot


def test_tool_result_route_reads_raw_blob_by_result_index(tmp_path):
    persistence, _repository, conversation_id, root_node_id, manager = _runtime(tmp_path)
    raw = "0123456789"
    raw_ref = manager.blob_reference(raw)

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
                "raw_ref": raw_ref,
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

    blob_id = raw_ref["blob_id"]
    (persistence.blobs_dir / blob_id[:2] / f"{blob_id}.gz").unlink()
    missing = _client(persistence, manager).get(
        "/tool-results/tool-result-1",
        params={"conversation_id": conversation_id},
    )
    assert missing.status_code == 404
    assert missing.json()["detail"] == "工具结果 blob 不存在"


def test_run_event_stream_heartbeats_without_closing_subscription(tmp_path, monkeypatch):
    persistence, _repository, conversation_id, root_node_id, manager = _runtime(tmp_path)
    monkeypatch.setitem(
        cfg.data["model_transport"],
        "sse_heartbeat_seconds",
        0.01,
    )

    async def scenario():
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind="chat",
            target_node_id=root_node_id,
            metadata=CHAT_METADATA,
            initial_records=[_message(manager, "user-idle", "user", "wait")],
        )
        stream = runs_route._subscribe_sse(
            manager,
            TranscriptAssembler(persistence),
            run.run_id,
        )
        try:
            async with asyncio.timeout(0.5):
                while await anext(stream) != ": keepalive\n\n":
                    pass

            await manager.append_event(
                run.run_id,
                _message(
                    manager,
                    "assistant-after-idle",
                    "assistant",
                    "after idle",
                    round_index=0,
                ),
            )
            async with asyncio.timeout(0.5):
                while True:
                    event = await anext(stream)
                    if event.startswith("data: {"):
                        payload = json.loads(event.removeprefix("data: "))
                        if payload["type"] == "transcript_patch":
                            break
            assert payload["operations"]

            await manager.finish_run(run.run_id, RunStatus.COMPLETED)
            async with asyncio.timeout(0.5):
                while "[DONE]" not in await anext(stream):
                    pass
        finally:
            await stream.aclose()

    asyncio.run(scenario())


def test_two_transcript_subscribers_keep_independent_items_and_event_cursors(tmp_path):
    persistence, _repository, conversation_id, node_id, manager = _runtime(tmp_path)

    async def scenario():
        run = await manager.create_run(
            conversation_id=conversation_id, kind="chat", target_node_id=node_id,
            metadata=CHAT_METADATA,
            initial_records=[_message(manager, "double-input", "user", "question")],
        )
        assembler = TranscriptAssembler(persistence)
        streams = [runs_route._subscribe_sse(manager, assembler, run.run_id) for _ in range(2)]
        try:
            initial = [json.loads((await anext(stream)).removeprefix("data: ")) for stream in streams]
            assert initial[0] == initial[1]
            assert initial[0]["reset"] is True
            previous_revision = initial[0]["revision"]
            for text in ("开头", "\n😀续片", "末尾"):
                event = await manager.append_event(run.run_id, {"event_type": "content_delta", "text": text})
                async with asyncio.timeout(1):
                    patches = [json.loads((await anext(stream)).removeprefix("data: ")) for stream in streams]
                for patch in patches:
                    assert patch["run_id"] == run.run_id
                    assert patch["base_revision"] == previous_revision
                    assert patch["revision"] == event["stream_revision"] + 1
                    assert patch["reset"] is False
                    assert patch["operations"]
                if text != "开头":
                    assert patches[0] == patches[1]
                    assert patches[0]["operations"][0]["text"] == text
                previous_revision = patches[0]["revision"]
            response = _client(persistence, manager).get(
                f"/conversations/{conversation_id}/transcript", params={"node_id": node_id},
            )
            assert response.json()["run_revisions"] == {run.run_id: previous_revision}
        finally:
            for stream in streams:
                await stream.aclose()
            await manager.finish_run(run.run_id, RunStatus.CANCELLED)

    asyncio.run(scenario())


def test_run_reconnect_sends_full_snapshot_then_only_new_events(tmp_path):
    persistence, _repository, conversation_id, root_node_id, manager = _runtime(tmp_path)

    async def scenario():
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind="chat",
            target_node_id=root_node_id,
            metadata=CHAT_METADATA,
            initial_records=[_message(manager, "user-reconnect", "user", "question")],
        )
        await manager.append_events(run.run_id, [
            {"event_type": "content_delta", "text": "字"} for _ in range(1000)
        ])
        rate = {"instant": 30.0, "low": 20.0, "peak": 40.0, "avg": 25.0}
        usage = {
            "input_tokens": 4000, "output_tokens": 1000, "total_tokens": 5000,
            "input_breakdown": {
                "history": 0, "user_input": 5, "system_prompt": 3000, "dynamic_prompt": 400, "tool_schema": 500,
            },
        }
        await manager.append_event(run.run_id, canonical_usage_event(usage, rate))
        child = await manager.create_run(
            conversation_id=conversation_id,
            kind="subagent",
            anchor_node_id=root_node_id,
            created_by_run_id=run.run_id,
            metadata=SUBAGENT_METADATA,
            initial_records=[_message(manager, "child-input", "user", "child task")],
        )
        assembler = TranscriptAssembler(persistence)
        previous_session = assembler.patch_session(run.to_dict())
        previous_session.restore(manager.timeline_snapshot(run.run_id))
        previous_patch = previous_session.restored_patch()
        stream = runs_route._subscribe_sse(manager, assembler, run.run_id)
        try:
            discovery = json.loads((await anext(stream)).removeprefix("data: "))
            assert discovery["type"] == "run_discovered"
            assert discovery["run"]["run_id"] == child.run_id
            snapshot = json.loads((await anext(stream)).removeprefix("data: "))
            items = [op["item"] for op in snapshot["operations"] if op["op"] == "upsert"]
            assert [item["type"] for item in items] == ["user_message", "assistant_process", "run_status"]
            assert items[1]["blocks"][0]["content"] == "字" * 1000
            assert items[2]["usage"] == usage
            assert items[2]["generation_rate"] == rate
            assert previous_patch["operations"][-1]["item"]["generation_rate"] == rate
            assert previous_patch["operations"][-1]["item"]["usage"] == usage

            # 快照已经发出、订阅尚未登记时产生的增量也不能丢失。
            await manager.append_event(run.run_id, {"event_type": "content_delta", "text": "末尾"})
            async with asyncio.timeout(0.5):
                patch = json.loads((await anext(stream)).removeprefix("data: "))
            assert patch["operations"] == [{
                "op": "append_text", "id": items[1]["id"],
                "block_id": items[1]["blocks"][0]["id"], "text": "末尾",
            }]
            assert patch["revision"] == snapshot["revision"] + 1
        finally:
            await stream.aclose()
            await manager.finish_run(run.run_id, RunStatus.CANCELLED)
            await manager.finish_run(child.run_id, RunStatus.CANCELLED)

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [RunStatus.COMPLETED, RunStatus.CANCELLED])
def test_run_reconnect_keeps_terminal_and_child_created_after_snapshot(tmp_path, status):
    persistence, _repository, conversation_id, root_node_id, manager = _runtime(tmp_path)

    async def scenario():
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind="chat",
            target_node_id=root_node_id,
            metadata=CHAT_METADATA,
            initial_records=[_message(manager, "user-terminal-race", "user", "question")],
        )
        assembler = TranscriptAssembler(persistence)
        stream = runs_route._subscribe_sse(manager, assembler, run.run_id)
        try:
            initial = json.loads((await anext(stream)).removeprefix("data: "))
            assert initial["type"] == "transcript_patch"
            child = await manager.create_run(
                conversation_id=conversation_id,
                kind="subagent",
                anchor_node_id=root_node_id,
                created_by_run_id=run.run_id,
                metadata=SUBAGENT_METADATA,
                initial_records=[_message(manager, "child-terminal-race", "user", "child task")],
            )
            await manager.append_event(run.run_id, _message(
                manager, "assistant-terminal-race", "assistant", "保存的回答", round_index=0,
            ))
            await manager.finish_run(run.run_id, status)
            assert run.run_id not in manager._events
            async with asyncio.timeout(0.5):
                remaining = [json.loads(event.removeprefix("data: ")) async for event in stream if "[DONE]" not in event]
            discoveries = [event["run"]["run_id"] for event in remaining if event["type"] == "run_discovered"]
            assert discoveries == [child.run_id]
            terminal_items = [op["item"] for op in remaining[-1]["operations"] if op["op"] == "upsert"]
            assert next(item for item in terminal_items if item["type"] == "assistant_answer")["content"] == "保存的回答"
            if status == RunStatus.CANCELLED:
                assert next(item for item in terminal_items if item["type"] == "run_status")["status"] == "stopped"
            await manager.finish_run(child.run_id, RunStatus.CANCELLED)
        finally:
            await stream.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED])
@pytest.mark.parametrize("finish_before_subscribe", [False, True])
def test_status_only_subscription_skips_content_and_keeps_terminal_and_child_events(
    tmp_path, monkeypatch, status, finish_before_subscribe,
):
    persistence, _repository, conversation_id, root, manager = _runtime(tmp_path)
    assembler = TranscriptAssembler(persistence)

    def unexpected_projection(*_args):
        raise AssertionError("仅状态订阅不应构造正文投影")

    monkeypatch.setattr(assembler, "patch_session", unexpected_projection)
    monkeypatch.setattr(manager, "timeline_snapshot", unexpected_projection)

    async def scenario():
        run = await manager.create_run(
            conversation_id=conversation_id, kind="chat", target_node_id=root,
            metadata=CHAT_METADATA,
            initial_records=[_message(manager, "hidden-input", "user", "后台任务")],
        )
        stream = runs_route._subscribe_sse(manager, assembler, run.run_id, include_transcript=False)
        initial = json.loads((await anext(stream)).removeprefix("data: "))
        assert initial["type"] == "run_updated"
        assert initial["run"]["status"] == "running"
        await manager.append_events(run.run_id, [
            {"event_type": "content_delta", "text": "隐藏内容" * 1000} for _ in range(100)
        ])
        child = await manager.create_run(
            conversation_id=conversation_id, kind="subagent", anchor_node_id=root,
            created_by_run_id=run.run_id, metadata=SUBAGENT_METADATA,
            initial_records=[_message(manager, "hidden-child", "user", "子任务")],
        )
        await manager.append_event(run.run_id, _message(
            manager, "hidden-answer", "assistant", "隐藏内容" * 1000, round_index=0,
        ))
        if finish_before_subscribe:
            await manager.finish_run(run.run_id, status)
        else:
            await manager.update_status(run.run_id, RunStatus.WAITING_APPROVAL)
        async with asyncio.timeout(2):
            discovery = json.loads((await anext(stream)).removeprefix("data: "))
            assert discovery["type"] == "run_discovered"
            assert discovery["run"]["run_id"] == child.run_id
            if not finish_before_subscribe:
                waiting = json.loads((await anext(stream)).removeprefix("data: "))
                assert waiting["run"]["status"] == "waiting_approval"
                await manager.update_status(run.run_id, RunStatus.RUNNING)
                resumed = json.loads((await anext(stream)).removeprefix("data: "))
                assert resumed["run"]["status"] == "running"
                await manager.finish_run(run.run_id, status)
            remaining = [event async for event in stream]
        terminal = json.loads(remaining[-2].removeprefix("data: "))
        assert terminal["type"] == "run_updated"
        assert terminal["run"]["status"] == status.value
        assert remaining[-1] == "data: [DONE]\n\n"
        assert "隐藏内容" not in "".join(remaining)
        assert manager.get_run(run.run_id)["status"] == status.value
        await manager.finish_run(child.run_id, RunStatus.CANCELLED)

    asyncio.run(scenario())


def test_unknown_conversation_transcript_returns_404(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    manager = RunManager(repository=SQLiteRunRepository(persistence))
    response = _client(persistence, manager).get(
        "/conversations/missing/transcript", params={"node_id": "missing"}
    )
    assert response.status_code == 404


def test_prune_summary_visibility_follows_successful_terminal_record(tmp_path):
    persistence, _repository, conversation_id, node_id, manager = _runtime(tmp_path)
    assembler = TranscriptAssembler(persistence)
    summary_data = {
        "covered_node_ids": [node_id], "covered_direct_child_ids": [], "compact_node_ids": [],
        "truncated_node_ids": [], "coverage_notes": ["保留覆盖说明"],
    }

    async def scenario():
        for status in (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.INTERRUPTED):
            run = await manager.create_run(
                conversation_id=conversation_id, kind="direct_response", anchor_node_id=node_id, target_node_id=node_id,
                metadata={"permission_mode": "default", "task_context_mode": "attached"},
                initial_records=[_message(manager, f"input-{status.value}", "user", "/prune-summary", slash_command={
                    "name": "prune-summary", "args": "", "tool_policy": "disabled",
                    "persistence_policy": "side_run", "run_kind": "direct_response",
                })],
            )
            assert manager.get_run(run.run_id)["metadata"]["slash_command"]["name"] == "prune-summary"
            await manager.append_event(run.run_id, _message(
                manager, f"summary-{status.value}", "user", f"摘要正文 {status.value}", subtype="prune_summary", data=summary_data,
            ))
            before = assembler.snapshot(conversation_id, node_id)["items"]
            assert not any(item.get("message_id") == f"summary-{status.value}" for item in before)
            assert not any(item["type"] in {"user_message", "assistant_answer"} for item in before)
            if status == RunStatus.COMPLETED:
                # 操作回执即使仍在规范历史中，也不能被投影为独立聊天回答。
                await manager.append_event(run.run_id, _message(manager, "receipt", "assistant", "任意确认措辞"))
            await manager.finish_run(run.run_id, status, "供应商错误" if status == RunStatus.FAILED else None)
            after = assembler.snapshot(conversation_id, node_id)["items"]
            assert [item["message_id"] for item in after if item["type"] == "prune_summary"] == ["summary-completed"]
            assert not any(item["type"] in {"user_message", "assistant_answer"} for item in after)
            assert [item["type"] for item in after] == (["prune_summary"] if status == RunStatus.COMPLETED else ["prune_summary", "run_status"])

    asyncio.run(scenario())


def test_prune_summary_after_compact_marker_is_not_swallowed(tmp_path):
    persistence, _repository, conversation_id, node_id, manager = _runtime(tmp_path)

    async def scenario():
        compact = await manager.create_run(
            conversation_id=conversation_id, kind="direct_response", anchor_node_id=node_id, target_node_id=node_id,
            metadata={"permission_mode": "default", "task_context_mode": "attached"},
            initial_records=[
                _message(manager, "boundary", "system", "", audience="internal", subtype="compact_boundary", data={
                    "trigger": "manual", "pre_tokens": 1, "messages_to_keep": 0, "last_pre_compact_message_id": "old-input",
                }),
                _message(manager, "compact-summary", "user", "压缩历史", subtype="compact_summary", data={"boundary_message_id": "boundary"}),
                _message(manager, "compact-receipt", "assistant", "压缩完成", audience="internal"),
            ],
        )
        await manager.finish_run(compact.run_id, RunStatus.COMPLETED)
        prune = await manager.create_run(
            conversation_id=conversation_id, kind="direct_response", anchor_node_id=node_id, target_node_id=node_id,
            metadata={"permission_mode": "default", "task_context_mode": "attached"},
            initial_records=[_message(manager, "prune-summary", "user", "剪枝背景", subtype="prune_summary", data={
                "covered_node_ids": [], "covered_direct_child_ids": [], "compact_node_ids": [node_id],
                "truncated_node_ids": [], "coverage_notes": [],
            })],
        )
        await manager.finish_run(prune.run_id, RunStatus.COMPLETED)

    asyncio.run(scenario())
    items = TranscriptAssembler(persistence).snapshot(conversation_id, node_id)["items"]
    assert [item["type"] for item in items] == ["compact", "prune_summary"]
    assert [item["content"] for item in items] == ["压缩历史", "剪枝背景"]


def test_node_patch_indices_do_not_depend_on_ancestor_history(tmp_path):
    persistence, repository, conversation_id, root_id, manager = _runtime(tmp_path)
    child_id = repository.create_node(conversation_id, parent_id=root_id)

    async def scenario():
        parent_run = await manager.create_run(
            conversation_id=conversation_id, kind="chat", target_node_id=root_id, metadata=CHAT_METADATA,
            initial_records=[_message(manager, "parent-user", "user", "原问题"), _message(manager, "parent-answer", "assistant", "原回答")],
        )
        await manager.finish_run(parent_run.run_id, RunStatus.COMPLETED)
        child_run = await manager.create_run(
            conversation_id=conversation_id, kind="chat", target_node_id=child_id, metadata=CHAT_METADATA,
            initial_records=[_message(manager, "child-user", "user", "正在生成")],
        )
        assembler = TranscriptAssembler(persistence)
        session = assembler.patch_session(child_run.to_dict())
        patch = session.feed(await manager.append_event(child_run.run_id, {"event_type": "process_content_delta", "text": "输出"}))
        assert [operation["index"] for operation in patch["operations"] if operation["op"] == "upsert"] == [0, 1]

    asyncio.run(scenario())


def test_regular_messages_are_not_hidden_by_prune_summary_text(tmp_path):
    persistence, _repository, conversation_id, node_id, manager = _runtime(tmp_path)

    async def scenario():
        run = await manager.create_run(
            conversation_id=conversation_id, kind="chat", target_node_id=node_id, metadata=CHAT_METADATA,
            initial_records=[
                _message(manager, "ordinary-user", "user", "/prune-summary"),
                _message(manager, "ordinary-answer", "assistant", "剪枝摘要已生成。"),
            ],
        )
        await manager.finish_run(run.run_id, RunStatus.COMPLETED)

    asyncio.run(scenario())
    items = TranscriptAssembler(persistence).snapshot(conversation_id, node_id)["items"]
    assert [item["type"] for item in items] == ["user_message", "assistant_answer"]
    assert [item["content"] for item in items] == ["/prune-summary", "剪枝摘要已生成。"]


def test_plan_and_notification_patches_use_node_relative_indices():
    item = {"id": "task-notification:notice", "node_id": "child", "type": "task_notification"}
    assembler = SimpleNamespace(
        snapshot=lambda *_args: {"items": [
            {"id": "parent", "node_id": "parent"}, {"id": "child-user", "node_id": "child"}, item,
        ]},
        next_revision=lambda *_args: 1,
    )
    notification = _notification_patch(assembler, "conversation", {"id": "notice", "delivery_node_id": "child"})
    plan = _patch_for_tool_call(assembler, "conversation", "child", item["id"])
    for patch in (notification, plan):
        assert patch["operations"] == [{"op": "upsert", "index": 1, "item": item}]



@pytest.mark.parametrize("operation", ["replace", "create", "patch"])
def test_file_tool_persists_complete_diff_for_active_and_finished_runs(tmp_path, operation):
    from backend.api.routes.messages import build_run_event_data
    from backend.core.chat.chat_manager import ChatManager
    from backend.core.tools.code import ApplyPatchTool, CodeToolConfig, EditFileTool
    from backend.core.tools.security.capabilities import ToolCapability

    persistence, repository, conversation_id, node_id, run_manager = _runtime(tmp_path / "home")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    before = "".join(f"line {index}\n" for index in range(3000))
    target = workspace / "app.py"
    target.write_text(before, encoding="utf-8", newline="\n")
    other = workspace / "other.py"
    other.write_text("old\n", encoding="utf-8", newline="\n")
    config = CodeToolConfig.from_dict({"workspace_roots": [str(workspace)]})
    tool = ApplyPatchTool(config) if operation == "patch" else EditFileTool(config)
    if operation == "replace":
        arguments = {"operation": "replace", "path": "app.py", "replacements": [{"old": "line 1500\n", "new": "changed\n\n"}]}
        expected = {str(target): {"before": before, "after": before.replace("line 1500\n", "changed\n\n"), "existed": True}}
    elif operation == "create":
        arguments = {"operation": "create", "path": "created.py", "content": before + "last line\n"}
        expected = {str(workspace / "created.py"): {"before": "", "after": arguments["content"], "existed": False}}
    else:
        arguments = {"patch": "--- a/app.py\n+++ b/app.py\n@@ -1501 +1501 @@\n-line 1500\n+changed\n--- a/other.py\n+++ b/other.py\n@@ -1 +1 @@\n-old\n+new\n"}
        expected = {
            str(target): {"before": before, "after": before.replace("line 1500\n", "changed\n"), "existed": True},
            str(other): {"before": "old\n", "after": "new\n", "existed": True},
        }

    async def execute_tool(name, arguments, **kwargs):
        return await tool.execute(**arguments)

    chat = ChatManager.__new__(ChatManager)
    chat.chat_repository = repository
    chat.tool_orchestrator = None
    chat.tool_manager = SimpleNamespace(execute_tool=execute_tool, capabilities_for=lambda *args, **kwargs: {ToolCapability.MUTATES_WORKSPACE})
    encoded_arguments = json.dumps(arguments, ensure_ascii=False)
    result_id = None

    async def exercise():
        nonlocal result_id
        run = await run_manager.create_run(
            conversation_id=conversation_id, kind="chat", target_node_id=node_id,
            metadata=CHAT_METADATA, initial_records=[_message(run_manager, "user", "user", "修改文件")],
        )
        await run_manager.append_event(run.run_id, _message(run_manager, "assistant", "assistant", "", round_index=0, tool_calls=[{
            "ref": 0, "tool_call_id": "file-call", "name": tool.name,
            "arguments": run_manager.stored_text(encoded_arguments),
        }]))

        async def emit(event):
            chunk = {"event_type": event["event_type"], "payload": {key: value for key, value in event.items() if key != "event_type"}}
            await run_manager.append_event(run.run_id, build_run_event_data(chunk, run_manager))

        messages = await chat._execute_tool_calls(
            [{"id": "file-call", "function": {"name": tool.name, "arguments": encoded_arguments}}],
            node_id=node_id, conversation_id=conversation_id, emit_event=emit, tool_refs={"file-call": 0},
        )
        result_id = messages[0]["tool_result_id"]
        assert "before" not in json.loads(messages[0]["raw_content"])
        assert "after" not in json.loads(messages[0]["model_visible_content"])
        slice_result = SQLiteRunRepository(persistence).get_tool_result_slice(conversation_id, result_id, offset=0, limit=1)
        assert slice_result["diff_before"] == expected
        assert len(slice_result["content"]) == 1
        await run_manager.append_event(run.run_id, _message(run_manager, "answer", "assistant", "完成", round_index=1))
        await run_manager.finish_run(run.run_id, RunStatus.COMPLETED)

    asyncio.run(exercise())
    client = _client(persistence, run_manager)
    response = client.get(f"/tool-results/{result_id}", params={"conversation_id": conversation_id, "limit": 1})
    assert response.status_code == 200
    assert response.json()["diff_before"] == expected
    assert client.get(f"/tool-results/{result_id}", params={"conversation_id": "other"}).status_code == 404
    items = TranscriptAssembler(persistence).snapshot(conversation_id, node_id)["items"]
    block = next(block for item in items if item["type"] == "assistant_process" for block in item["blocks"] if block["type"] == "tool_call")
    assert block["args_preview"] == encoded_arguments
    assert client.post(f"/tool-results/{result_id}/revert", params={"conversation_id": conversation_id}).status_code == 404
