import asyncio
import base64
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest

from backend.api.routes.messages import RunEventBatcher
from backend.core.chat.canonical_reader import messages_by_node, tool_history_by_node
from backend.core.chat.chat_manager import ChatManager
from backend.core.chat.tool_result_format import apply_round_tool_result_budget
from backend.core.config.types import Message
from backend.core.persistence.database import SQLitePersistence
from backend.core.persistence.repository import ChatRepository
from backend.core.persistence.run_repository import SQLiteRunRepository
from backend.core.runs import RunJournal, RunManager, RunStatus, canonical_run_record
from backend.core.tools.code import CodeToolConfig, ReadFileTool


def _runtime(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    chat = ChatRepository(persistence)
    conversation_id = chat.create_conversation(title="V3")
    node_id = chat.create_node(conversation_id, parent_id=None)
    journal = RunJournal(tmp_path / "conversations")
    manager = RunManager(
        repository=SQLiteRunRepository(persistence),
        journal=journal,
    )
    return persistence, chat, journal, manager, conversation_id, node_id


def _message(manager, *, message_id, role, content, audience="both", **extra):
    return canonical_run_record("message_committed", {
        "message_id": message_id,
        "role": role,
        "content": manager.stored_text(content),
        "audience": audience,
        "created_at": 1.0,
        **extra,
    })


@pytest.mark.parametrize("kind", ["chat", "subagent", "workflow_step", "command", "workflow", "direct_response"])
def test_child_discovery_accepts_current_run_kinds(kind):
    record = canonical_run_record("child_run_started", {
        "child_run_id": "child", "kind": kind, "summary": "续写或旁路任务", "created_at": 1.0,
    })
    assert record["kind"] == kind


def test_child_discovery_rejects_unknown_kind():
    with pytest.raises(ValueError, match="unsupported kind"):
        canonical_run_record("child_run_started", {
            "child_run_id": "child", "kind": "unknown", "summary": "", "created_at": 1.0,
        })


def test_compact_reparent_preserves_subtree_depth_and_focus(tmp_path):
    persistence, chat, _journal, _manager, conversation_id, root = _runtime(tmp_path)
    target = chat.create_node(conversation_id, root)
    descendant = chat.create_node(conversation_id, target)
    compact = chat.create_node(conversation_id, root, focus=False)
    chat.reparent_node(conversation_id, target, compact)
    nodes = {node["id"]: node for node in chat.list_nodes(conversation_id)}
    assert nodes[root]["children_ids"] == [compact]
    assert nodes[compact]["children_ids"] == [target]
    assert nodes[target]["children_ids"] == [descendant]
    assert [nodes[node]["depth"] for node in (root, compact, target, descendant)] == [0, 1, 2, 3]
    with persistence.connect() as connection:
        assert connection.execute(
            "SELECT current_node_id FROM conversations WHERE id = ?", (conversation_id,),
        ).fetchone()[0] == descendant


def _restart_recover(persistence):
    repository = SQLiteRunRepository(persistence)
    journal = RunJournal(persistence.home / "conversations")
    recovered = RunManager.recover_incomplete_runs(repository, journal)
    return repository, journal, recovered


async def _active_tool_run(manager, conversation_id, node_id):
    run = await manager.create_run(
        conversation_id=conversation_id,
        kind="chat",
        target_node_id=node_id,
        metadata={
            "provider_id": "provider",
            "model_id": "model",
            "permission_mode": "default",
            "task_context_mode": "attached",
        },
        initial_records=[
            _message(manager, message_id="user-tool", role="user", content="执行")
        ],
    )
    await manager.append_event(run.run_id, _message(
        manager,
        message_id="assistant-tool-recovery",
        role="assistant",
        content="",
        round_index=0,
        tool_calls=[{
            "ref": 0,
            "tool_call_id": "call-recovery",
            "name": "write_marker",
            "arguments": manager.stored_text('{"path":"marker.txt"}'),
        }],
    ))
    return run


@pytest.mark.parametrize("first_operation", ["read", "append"])
def test_journal_read_and_append_share_one_consistent_state(tmp_path, monkeypatch, first_operation):
    persistence, _chat, journal, manager, conversation_id, node_id = _runtime(tmp_path)
    run = asyncio.run(_active_tool_run(manager, conversation_id, node_id))
    path = journal.path_for(conversation_id, run.run_id)
    declaration = _message(
        manager, message_id="assistant-concurrent", role="assistant", content="", round_index=1,
        tool_calls=[{
            "ref": 1, "tool_call_id": "call-concurrent", "name": "read",
            "arguments": manager.stored_text('{"path":"marker.txt"}'),
        }],
    )
    entered, release, second_started = threading.Event(), threading.Event(), threading.Event()
    original_read = Path.read_bytes
    original_json = journal._json

    def held_read(current_path):
        raw = original_read(current_path)
        if current_path == path and first_operation == "read":
            entered.set()
            assert release.wait(5)
        return raw

    def held_json(row):
        if row[2].get("message_id") == "assistant-concurrent" and first_operation == "append":
            entered.set()
            assert release.wait(5)
        return original_json(row)

    def read():
        if first_operation != "read":
            second_started.set()
        return journal.read_records(conversation_id, run.run_id)

    def append():
        if first_operation != "append":
            second_started.set()
        return journal.append_record(conversation_id, run.run_id, declaration)

    monkeypatch.setattr(Path, "read_bytes", held_read)
    monkeypatch.setattr(journal, "_json", held_json)
    first, second = (read, append) if first_operation == "read" else (append, read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(first)
        try:
            assert entered.wait(5)
            second_future = pool.submit(second)
            assert second_started.wait(5)
            with pytest.raises(TimeoutError):
                second_future.result(timeout=0.1)
        finally:
            release.set()
        first_future.result(timeout=5)
        second_future.result(timeout=5)

    # 不先重新读取修正缓存，直接验证新声明仍可执行并正常收尾。
    journal.append_records(conversation_id, run.run_id, [
        canonical_run_record("tool_execution_started", {"ref": 1, "started_at": 2.0}),
        *[
            canonical_run_record("tool_result_committed", {
                "ref": ref, "result_id": f"result-{ref}", "status": "completed",
                "output": "已执行", "created_at": 3.0,
            })
            for ref in (0, 1)
        ],
        _message(manager, message_id="assistant-final", role="assistant", content="完成", round_index=2),
    ])
    active_records = journal.read_records(conversation_id, run.run_id)
    asyncio.run(manager.finish_run(run.run_id, RunStatus.COMPLETED))
    stored = SQLiteRunRepository(persistence).read_records(run.run_id)

    assert stored[:-1] == active_records
    assert [record["record_index"] for record in stored] == list(range(len(stored)))
    assert stored[-1]["record_type"] == "run_finished"
    assert not path.exists()
    assert not manager.list_active()


def test_active_journal_becomes_exact_completed_sql_history(tmp_path):
    asyncio.run(_active_journal_becomes_exact_completed_sql_history(tmp_path))


async def _active_journal_becomes_exact_completed_sql_history(tmp_path):
    persistence, chat, journal, manager, conversation_id, root_node_id = _runtime(tmp_path)
    node_id = str(uuid4())
    run = await manager.create_run(
        conversation_id=conversation_id,
        kind="chat",
        anchor_node_id=root_node_id,
        target_node_id=node_id,
        create_target_node=True,
        metadata={
            "provider_id": "provider",
            "model_id": "model",
            "permission_mode": "default",
            "task_context_mode": "attached",
        },
        initial_records=[
            _message(
                manager,
                message_id="user-1",
                role="user",
                content="问题",
            )
        ],
    )

    active_path = journal.path_for(conversation_id, run.run_id)
    assert active_path.exists()
    with persistence.connect() as connection:
        assert connection.execute(
            "SELECT parent_id FROM nodes WHERE id = ?", (node_id,)
        ).fetchone()[0] == root_node_id
        assert connection.execute(
            "SELECT run_id FROM node_runs WHERE node_id = ?", (node_id,)
        ).fetchone()[0] == run.run_id
        assert connection.execute(
            "SELECT COUNT(*) FROM run_records WHERE run_id = ?",
            (run.run_id,),
        ).fetchone()[0] == 0
    assert [message["content"] for message in messages_by_node(
        chat, conversation_id, [node_id]
    )[node_id]] == ["问题"]

    emitted = await manager.append_event(
        run.run_id,
        _message(
            manager,
            message_id="assistant-1",
            role="assistant",
            content="回答",
            round_index=0,
        ),
    )
    assert emitted["stream_revision"] == 0
    assert emitted["record_index"] == 2
    journal_rows = journal.read_rows(conversation_id, run.run_id)

    await manager.finish_run(run.run_id, RunStatus.COMPLETED)

    assert not active_path.exists()
    with persistence.connect() as connection:
        sql_rows = connection.execute(
            """
            SELECT record_index, record_type, payload_json
            FROM run_records
            WHERE run_id = ?
            ORDER BY record_index
            """,
            (run.run_id,),
        ).fetchall()
        assert connection.execute(
            "SELECT committed_at FROM runs WHERE id = ?", (run.run_id,)
        ).fetchone()[0] is not None
    assert [
        [row["record_index"], row["record_type"], json.loads(row["payload_json"])]
        for row in sql_rows[:-1]
    ] == journal_rows
    assert sql_rows[-1]["record_type"] == "run_finished"
    assert manager.read_events(run.run_id) == []
    assert run.run_id not in manager._events
    assert "_records" not in vars(manager)
    assert run.run_id not in manager._stop_events
    assert run.run_id not in manager._subscribers
    assert manager.read_records(run.run_id)[-1]["record_type"] == "run_finished"
    assert manager.get_run(run.run_id)["record_count"] == 4
    assert [message["content"] for message in messages_by_node(
        chat, conversation_id, [node_id]
    )[node_id]] == ["问题", "回答"]


def test_terminal_cache_waits_for_existing_subscriber_then_uses_sql_projection(tmp_path):
    asyncio.run(_terminal_cache_waits_for_existing_subscriber_then_uses_sql_projection(tmp_path))


async def _terminal_cache_waits_for_existing_subscriber_then_uses_sql_projection(tmp_path):
    persistence, _chat, _journal, manager, conversation_id, node_id = _runtime(tmp_path)
    run = await manager.create_run(
        conversation_id=conversation_id,
        kind="chat",
        target_node_id=node_id,
        metadata={
            "provider_id": "provider",
            "model_id": "model",
            "permission_mode": "default",
            "task_context_mode": "attached",
        },
        initial_records=[
            _message(manager, message_id="user-cache", role="user", content="问题")
        ],
    )
    await manager.append_event(
        run.run_id,
        {"event_type": "reasoning_delta", "text": "推理"},
    )
    await manager.append_event(
        run.run_id,
        _message(
            manager,
            message_id="assistant-cache",
            role="assistant",
            content="回答",
            reasoning=manager.stored_text("推理"),
            round_index=0,
        ),
    )

    subscription = manager.subscribe(run.run_id, 0)
    first = await anext(subscription)
    assert first["event_type"] == "reasoning_delta"

    await manager.finish_run(run.run_id, RunStatus.COMPLETED)
    assert run.run_id in manager._events
    assert "_records" not in vars(manager)
    assert run.run_id in manager._stop_events

    snapshot = manager.timeline_snapshot(run.run_id)
    blocks = [
        entry["block"]
        for entry in snapshot["state"]["entries"]
        if entry["type"] == "block"
    ]
    assert [(block["type"], block["content"]) for block in blocks] == [
        ("reasoning", "推理"),
    ]
    assert snapshot["state"]["answer"] == "回答"

    remaining = [event async for event in subscription]
    assert remaining[-1]["event_type"] == "run_finished"
    assert run.run_id not in manager._events
    assert "_records" not in vars(manager)
    assert run.run_id not in manager._stop_events
    assert run.run_id not in manager._subscribers
    assert SQLiteRunRepository(persistence).read_records(run.run_id, 0)[-1][
        "record_type"
    ] == "run_finished"


def test_subscribe_delivers_event_appended_while_previous_event_is_yielded(tmp_path):
    asyncio.run(_subscribe_delivers_event_appended_while_previous_event_is_yielded(tmp_path))


async def _subscribe_delivers_event_appended_while_previous_event_is_yielded(tmp_path):
    _persistence, _chat, _journal, manager, conversation_id, node_id = _runtime(tmp_path)
    run = await _active_tool_run(manager, conversation_id, node_id)
    subscription = manager.subscribe(run.run_id)
    records = [
        canonical_run_record("tool_approval", {
            "ref": 0,
            "phase": "requested",
            "approval_id": "approval-live",
            "risk_level": "high",
            "reason": "写入标记",
            "suggested_actions": ["批准一次"],
            "created_at": 2.0,
        }),
        canonical_run_record("tool_approval", {
            "ref": 0,
            "phase": "resolved",
            "approval_id": "approval-live",
            "decision": "approved",
            "scope": "once",
            "resolved_at": 3.0,
        }),
        canonical_run_record(
            "tool_execution_started", {"ref": 0, "started_at": 4.0}
        ),
    ]
    expected = [
        ("tool_approval", "requested"),
        ("tool_approval", "resolved"),
        ("tool_execution_started", None),
    ]

    try:
        assert (await anext(subscription))["event_type"] == "message_committed"
        for record, state in zip(records, expected):
            await manager.append_event(run.run_id, record)
            event = await asyncio.wait_for(anext(subscription), timeout=1)
            assert (event["event_type"], event.get("phase")) == state
    finally:
        await subscription.aclose()


def test_tool_raw_result_is_owned_by_conversation_and_loaded_lazily(tmp_path, monkeypatch):
    asyncio.run(_tool_raw_result_is_owned_by_conversation_and_loaded_lazily(tmp_path, monkeypatch))


async def _tool_raw_result_is_owned_by_conversation_and_loaded_lazily(tmp_path, monkeypatch):
    persistence, _chat, _journal, manager, conversation_id, node_id = _runtime(tmp_path)
    run = await manager.create_run(
        conversation_id=conversation_id,
        kind="chat",
        target_node_id=node_id,
        metadata={
            "provider_id": "provider",
            "model_id": "model",
            "permission_mode": "default",
            "task_context_mode": "attached",
        },
        initial_records=[
            _message(manager, message_id="user-1", role="user", content="读取")
        ],
    )
    await manager.append_event(run.run_id, _message(
        manager,
        message_id="assistant-tool",
        role="assistant",
        content="",
        round_index=0,
        tool_calls=[{
            "ref": 0,
            "tool_call_id": "call-1",
            "name": "read_file",
            "arguments": manager.stored_text('{"path":"a.txt"}'),
        }],
    ))
    await manager.append_event(run.run_id, canonical_run_record(
        "tool_execution_started",
        {"ref": 0, "started_at": 2.0},
    ))
    raw = "完整原始结果" * 100
    await manager.append_event(run.run_id, canonical_run_record(
        "tool_result_committed",
        {
            "ref": 0,
            "result_id": "result-1",
            "status": "completed",
            "output": "截断结果",
            "raw_ref": manager.blob_reference(raw),
            "created_at": 3.0,
        },
    ))
    repository = SQLiteRunRepository(persistence)
    assert repository.get_tool_result_slice(
        conversation_id, "result-1", offset=0, limit=12
    )["content"] == raw[:12]
    await manager.append_event(run.run_id, _message(
        manager,
        message_id="assistant-final",
        role="assistant",
        content="完成",
        round_index=1,
    ))
    await manager.finish_run(run.run_id, RunStatus.COMPLETED)

    assert repository.get_tool_result_slice(
        conversation_id, "result-1", offset=0, limit=12
    ) == {
        "tool_result_id": "result-1",
        "content": raw[:12],
        "offset": 0,
        "total_chars": len(raw),
        "next_offset": 12,
    }
    assert repository.get_tool_result_slice(
        "another-conversation", "result-1", offset=0, limit=12
    ) is None

    tool = ReadFileTool(CodeToolConfig.from_dict({
        "workspace_roots": [str(tmp_path)], "max_read_chars": 2,
    }))
    slice_result = await tool.execute(
        tool_result_id="result-1",
        offset=1,
        limit=3,
        _runtime_context={
            "persistence": persistence,
            "conversation_id": conversation_id,
        },
    )
    payload = json.loads(slice_result)
    assert payload["content"] == raw[1:4]
    assert payload["next_offset"] == 4
    assert payload["read_more"] == {
        "tool_result_id": "result-1",
        "offset": 4,
        "limit": 3,
    }
    from backend.core.chat import tool_result_format

    monkeypatch.setattr(tool_result_format, "tool_result_preview_chars", lambda: 30)
    monkeypatch.setattr(tool_result_format, "round_tool_result_budget_chars", lambda: 35)
    arguments = {"tool_result_id": "result-1", "offset": 1, "limit": 3}
    visible = ChatManager.__new__(ChatManager)._model_visible_tool_message(
        Message({"content": slice_result, "tool_call_id": "slice-call"}),
        name="read", conversation_id=conversation_id, node_id=node_id,
        tool_call_id="slice-call", arguments=arguments,
    )
    call = {"id": "slice-call", "function": {
        "name": "read", "arguments": json.dumps(arguments),
    }}
    assert apply_round_tool_result_budget([visible], [call])[0]["content"] == slice_result

    error = json.loads(await tool.execute(tool_result_id="result-1"))
    assert error["error"]["type"] == "tool_result_unavailable"


def test_read_explicit_lengths_survive_default_and_model_result_limits(tmp_path, monkeypatch):
    from backend.core.chat import tool_result_format

    monkeypatch.setattr(tool_result_format, "tool_result_preview_chars", lambda: 30)
    monkeypatch.setattr(tool_result_format, "round_tool_result_budget_chars", lambda: 35)
    (tmp_path / "long.txt").write_text("甲" * 80 + "\n尾\n", encoding="utf-8")
    tool = ReadFileTool(CodeToolConfig.from_dict({
        "workspace_roots": [str(tmp_path)], "max_read_chars": 20,
    }))
    manager = ChatManager.__new__(ChatManager)

    for arguments, expected in (
        ({"path": "long.txt", "line_count": 1}, "甲" * 80 + "\n"),
        ({"path": "long.txt", "max_chars_per_file": 60}, "甲" * 60),
        ({"targets": [{"path": "long.txt", "max_chars": 60}]}, "甲" * 60),
    ):
        raw = asyncio.run(tool.execute(**arguments, format="raw"))
        payload = json.loads(raw)
        file_result = payload["files"][0] if "files" in payload else payload
        assert file_result["content"] == expected
        visible = manager._model_visible_tool_message(
            Message({"content": raw, "tool_call_id": "read-call"}),
            name="read", conversation_id=None, node_id="node",
            tool_call_id="read-call", arguments=arguments,
        )
        assert visible["content"] == raw
        call = {"id": "read-call", "function": {
            "name": "read", "arguments": json.dumps(arguments),
        }}
        assert apply_round_tool_result_budget([visible], [call])[0]["content"] == raw

    default_raw = asyncio.run(tool.execute(path="long.txt", format="raw"))
    assert json.loads(default_raw)["content"] == "甲" * 20
    default_visible = manager._model_visible_tool_message(
        Message({"content": default_raw, "tool_call_id": "default-call"}),
        name="read", conversation_id=None, node_id="node",
        tool_call_id="default-call", arguments={"path": "long.txt"},
    )
    assert default_visible["content"] != default_raw
    assert "Explicit read lengths" in tool.description
    assert "returned in full" in tool.parameters_schema()["properties"]["limit"]["description"]


@pytest.mark.parametrize("legacy_output", [False, True])
def test_embedded_binary_references_survive_active_completed_and_raw_reads(tmp_path, legacy_output):
    async def scenario():
        persistence, chat, _journal, manager, conversation_id, node_id = _runtime(tmp_path)
        run = await _active_tool_run(manager, conversation_id, node_id)
        uri = "data:image/png;base64," + base64.b64encode(bytes(range(256)) * 128).decode("ascii")
        raw = json.dumps({"content": f'<img src="{uri}">\n保留代码'}, ensure_ascii=False)
        chat_manager = ChatManager.__new__(ChatManager)
        message = chat_manager._model_visible_tool_message(
            Message({"content": raw}), name="read", conversation_id=conversation_id,
            node_id=node_id, tool_call_id="call-recovery", arguments={"path": "page.html", "line_count": 2},
        )
        result_id = message["tool_result_id"]
        await manager.append_event(run.run_id, canonical_run_record("tool_execution_started", {"ref": 0, "started_at": 2.0}))
        await manager.append_event(run.run_id, canonical_run_record("tool_result_committed", {
            "ref": 0, "result_id": result_id, "status": "completed", "created_at": 3.0,
            "output": raw if legacy_output else message["content"],
            **({} if legacy_output else {"raw_ref": manager.blob_reference(raw)}),
        }))
        repository = SQLiteRunRepository(persistence)
        tool = ReadFileTool(CodeToolConfig.from_dict({"workspace_roots": [str(tmp_path)]}))
        for completed in (False, True):
            if completed:
                await manager.append_event(run.run_id, _message(
                    manager, message_id="assistant-final", role="assistant", content="完成", round_index=1,
                ))
                await manager.finish_run(run.run_id, RunStatus.COMPLETED)
                chat = ChatRepository(persistence)
                repository = SQLiteRunRepository(persistence)
            replay = tool_history_by_node(chat, conversation_id, [node_id])[node_id][0][1]
            assert replay["model_visible_content"] == message["content"]
            assert replay["content"] == (raw if legacy_output else message["content"])
            ref = re.search(r"offset=(\d+) length=(\d+)", replay["model_visible_content"])
            offset, length = int(ref[1]), int(ref[2])
            assert repository.get_tool_result_slice(conversation_id, result_id, offset=offset, limit=length)["content"] == uri
            assert repository.get_tool_result_slice("another-conversation", result_id, offset=offset, limit=length) is None
            restored = json.loads(await tool.execute(
                tool_result_id=result_id, offset=offset, limit=length,
                _runtime_context={"persistence": persistence, "conversation_id": conversation_id},
            ))
            assert restored["content"] == uri
            assert restored["next_offset"] == offset + length

    asyncio.run(scenario())


def test_schema_contains_only_v3_conversation_history_tables(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    with persistence.connect() as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    assert {"runs", "node_runs", "run_records", "nodes"} <= tables
    assert not {
        "messages",
        "tool_calls",
        "tool_results",
        "model_state_items",
        "run_events",
        "run_timeline_snapshots",
    } & tables


def test_startup_recovery_recreates_orphan_skeleton_and_interrupts_run(tmp_path):
    asyncio.run(_startup_recovery_recreates_orphan_skeleton_and_interrupts_run(tmp_path))


async def _startup_recovery_recreates_orphan_skeleton_and_interrupts_run(tmp_path):
    persistence, _chat, journal, manager, conversation_id, root_node_id = _runtime(tmp_path)
    target_node_id = str(uuid4())
    original_create = manager.repository.create_or_get_run
    failed = False

    def fail_once(*args, **kwargs):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("骨架创建失败")
        return original_create(*args, **kwargs)

    manager.repository.create_or_get_run = fail_once
    with pytest.raises(OSError, match="骨架创建失败"):
        await manager.create_run(
            conversation_id=conversation_id,
            kind="chat",
            anchor_node_id=root_node_id,
            target_node_id=target_node_id,
            create_target_node=True,
            metadata={
                "provider_id": "provider",
                "model_id": "model",
                "permission_mode": "default",
                "task_context_mode": "attached",
            },
            initial_records=[
                _message(manager, message_id="user-recovery", role="user", content="保留我")
            ],
        )

    [path] = journal.list_run_files()
    _stored_conversation_id, run_id = journal.ids_from_path(path)
    repository, restarted_journal, recovered = _restart_recover(persistence)

    assert recovered == [run_id]
    assert not restarted_journal.path_for(conversation_id, run_id).exists()
    run = repository.get_run(run_id)
    assert run["status"] == "interrupted"
    assert run["target_node_id"] == target_node_id
    with persistence.connect() as connection:
        assert connection.execute(
            "SELECT parent_id FROM nodes WHERE id = ?", (target_node_id,)
        ).fetchone()[0] == root_node_id
        assert connection.execute(
            "SELECT run_id FROM node_runs WHERE node_id = ?", (target_node_id,)
        ).fetchone()[0] == run_id


def test_startup_recovery_rejects_active_skeleton_without_journal(tmp_path):
    persistence, _chat, journal, manager, conversation_id, node_id = _runtime(tmp_path)
    run = asyncio.run(manager.create_run(
        conversation_id=conversation_id,
        kind="chat",
        target_node_id=node_id,
        metadata={
            "provider_id": "provider",
            "model_id": "model",
            "permission_mode": "default",
            "task_context_mode": "attached",
        },
        initial_records=[
            _message(manager, message_id="user-missing", role="user", content="不能伪造")
        ],
    ))
    journal.delete_journal(conversation_id, run.run_id)

    with pytest.raises(RuntimeError, match="缺少权威 journal"):
        _restart_recover(persistence)

    repository = SQLiteRunRepository(persistence)
    assert repository.get_run(run.run_id)["committed_at"] is None
    assert repository.read_records(run.run_id, 0) == []


def test_startup_recovery_keeps_user_message_without_model_frame(tmp_path):
    persistence, _chat, _journal, manager, conversation_id, node_id = _runtime(tmp_path)
    run = asyncio.run(manager.create_run(
        conversation_id=conversation_id,
        kind="chat",
        target_node_id=node_id,
        metadata={
            "provider_id": "provider",
            "model_id": "model",
            "permission_mode": "default",
            "task_context_mode": "attached",
        },
        initial_records=[
            _message(manager, message_id="user-before-frame", role="user", content="保留用户消息")
        ],
    ))

    repository, _journal, recovered = _restart_recover(persistence)
    records = repository.read_records(run.run_id, 0)

    assert recovered == [run.run_id]
    assert [record["role"] for record in records if record["record_type"] == "message_committed"] == ["user"]
    assert records[-1]["status"] == "interrupted"


def test_startup_recovery_cancels_declared_tool_before_execution(tmp_path):
    persistence, _chat, _journal, manager, conversation_id, node_id = _runtime(tmp_path)
    run = asyncio.run(_active_tool_run(manager, conversation_id, node_id))

    repository, _journal, recovered = _restart_recover(persistence)
    records = repository.read_records(run.run_id, 0)
    results = [record for record in records if record["record_type"] == "tool_result_committed"]

    assert recovered == [run.run_id]
    assert len(results) == 1
    assert results[0]["status"] == "cancelled"
    assert results[0]["output"] == "运行在工具执行前中断。"
    assert records[-1]["status"] == "interrupted"


def test_startup_recovery_does_not_execute_approved_tool_without_started_record(tmp_path):
    persistence, _chat, _journal, manager, conversation_id, node_id = _runtime(tmp_path)
    run = asyncio.run(_active_tool_run(manager, conversation_id, node_id))
    asyncio.run(manager.append_event(run.run_id, canonical_run_record(
        "tool_approval",
        {
            "ref": 0,
            "phase": "requested",
            "approval_id": "approval-recovery",
            "risk_level": "high",
            "reason": "写入标记",
            "suggested_actions": ["批准一次"],
            "created_at": 2.0,
        },
    )))
    asyncio.run(manager.append_event(run.run_id, canonical_run_record(
        "tool_approval",
        {
            "ref": 0,
            "phase": "resolved",
            "approval_id": "approval-recovery",
            "decision": "approved",
            "scope": "once",
            "resolved_at": 3.0,
        },
    )))

    repository, _journal, recovered = _restart_recover(persistence)
    records = repository.read_records(run.run_id, 0)
    results = [record for record in records if record["record_type"] == "tool_result_committed"]

    assert recovered == [run.run_id]
    assert len(results) == 1
    assert results[0]["status"] == "cancelled"
    assert records[-1]["status"] == "interrupted"


def test_transient_deltas_never_touch_active_journal(tmp_path):
    asyncio.run(_transient_deltas_never_touch_active_journal(tmp_path))


async def _transient_deltas_never_touch_active_journal(tmp_path):
    _persistence, _chat, journal, manager, conversation_id, node_id = _runtime(tmp_path)
    run = await manager.create_run(
        conversation_id=conversation_id,
        kind="chat",
        target_node_id=node_id,
        metadata={
            "provider_id": "provider",
            "model_id": "model",
            "permission_mode": "default",
            "task_context_mode": "attached",
        },
        initial_records=[
            _message(manager, message_id="user-delta", role="user", content="问题")
        ],
    )
    path = journal.path_for(conversation_id, run.run_id)
    before = path.read_bytes()

    for _ in range(100):
        await manager.append_event(
            run.run_id,
            {"event_type": "process_content_delta", "text": "片段"},
        )

    assert path.read_bytes() == before
    assert manager.get_run(run.run_id)["stream_revision"] == 100
    assert len(journal.read_rows(conversation_id, run.run_id)) == 2


def test_immediate_message_commit_waits_for_inflight_delayed_batch(tmp_path, monkeypatch):
    asyncio.run(_immediate_message_commit_waits_for_inflight_delayed_batch(tmp_path, monkeypatch))


async def _immediate_message_commit_waits_for_inflight_delayed_batch(tmp_path, monkeypatch):
    persistence, chat, _journal, manager, conversation_id, node_id = _runtime(tmp_path)
    run = await manager.create_run(
        conversation_id=conversation_id,
        kind="chat",
        target_node_id=node_id,
        metadata={
            "provider_id": "provider",
            "model_id": "model",
            "permission_mode": "default",
            "task_context_mode": "attached",
        },
        initial_records=[
            _message(manager, message_id="user-batch", role="user", content="问题")
        ],
    )
    started = asyncio.Event()
    release = asyncio.Event()
    append_events = manager.append_events

    async def blocked_append_events(run_id, payloads):
        started.set()
        await release.wait()
        return await append_events(run_id, payloads)

    monkeypatch.setattr(manager, "append_events", blocked_append_events)
    batcher = RunEventBatcher(manager, run.run_id)
    delayed = {"event_type": "process_content_delta", "text": "回答"}
    committed = _message(
        manager, message_id="assistant-batch", role="assistant", content="回答", round_index=0,
    )
    committed["event_type"] = committed.pop("record_type")

    await batcher.append(delayed)
    await asyncio.wait_for(started.wait(), timeout=1)
    immediate = asyncio.create_task(batcher.append(committed))
    await asyncio.sleep(0)
    assert not immediate.done()
    assert manager.read_events(run.run_id) == []

    release.set()
    await asyncio.wait_for(immediate, timeout=1)
    events = manager.read_events(run.run_id)
    assert [event["event_type"] for event in events] == [
        "process_content_delta", "message_committed",
    ]
    assert [event["stream_revision"] for event in events] == [0, 1]
    assert events[0]["text"] == "回答"
    await manager.finish_run(run.run_id, RunStatus.COMPLETED)
    assert SQLiteRunRepository(persistence).read_records(run.run_id)[-1]["record_type"] == "run_finished"
    assert [
        (message["role"], message["content"])
        for message in messages_by_node(chat, conversation_id, [node_id])[node_id]
    ] == [("user", "问题"), ("assistant", "回答")]


def test_terminal_sql_failure_keeps_sealed_journal_for_restart_commit(tmp_path):
    asyncio.run(_terminal_sql_failure_keeps_sealed_journal_for_restart_commit(tmp_path))


async def _terminal_sql_failure_keeps_sealed_journal_for_restart_commit(tmp_path):
    persistence, _chat, journal, manager, conversation_id, node_id = _runtime(tmp_path)
    run = await manager.create_run(
        conversation_id=conversation_id,
        kind="chat",
        target_node_id=node_id,
        metadata={
            "provider_id": "provider",
            "model_id": "model",
            "permission_mode": "default",
            "task_context_mode": "attached",
        },
        initial_records=[
            _message(manager, message_id="user-retry", role="user", content="问题")
        ],
    )
    await manager.append_event(run.run_id, _message(
        manager,
        message_id="assistant-retry",
        role="assistant",
        content="回答",
        round_index=0,
    ))
    repository = manager.repository
    original_commit = repository.commit_records
    failed = False

    def fail_once(run_id, rows):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("SQL 提交失败")
        return original_commit(run_id, rows)

    repository.commit_records = fail_once
    with pytest.raises(OSError, match="SQL 提交失败"):
        await manager.finish_run(run.run_id, RunStatus.COMPLETED)

    path = journal.path_for(conversation_id, run.run_id)
    sealed_rows = journal.read_rows(conversation_id, run.run_id)
    assert path.exists()
    assert sealed_rows[-1][1] == "run_finished"
    with persistence.connect() as connection:
        assert connection.execute(
            "SELECT committed_at FROM runs WHERE id = ?", (run.run_id,)
        ).fetchone()[0] is None
        assert connection.execute(
            "SELECT COUNT(*) FROM run_records WHERE run_id = ?", (run.run_id,)
        ).fetchone()[0] == 0

    restarted_repository, restarted_journal, recovered = _restart_recover(persistence)

    assert recovered == []
    assert not path.exists()
    assert restarted_repository.get_run(run.run_id)["status"] == "completed"
    assert restarted_repository.read_records(run.run_id, 0) == [
        {"record_index": index, "record_type": record_type, **payload}
        for index, record_type, payload in sealed_rows
    ]
    assert not restarted_journal.path_for(conversation_id, run.run_id).exists()


@pytest.mark.parametrize("terminal_status", [RunStatus.FAILED, RunStatus.CANCELLED])
def test_retry_journal_recovers_after_crash_before_sql_reactivation(tmp_path, terminal_status):
    async def scenario():
        persistence, _chat, journal, manager, conversation_id, node_id = _runtime(tmp_path)
        run = await manager.create_run(
            conversation_id=conversation_id, kind="chat", target_node_id=node_id,
            metadata={
                "provider_id": "provider", "model_id": "model",
                "permission_mode": "default", "task_context_mode": "attached",
            },
            initial_records=[_message(manager, message_id="retry-user", role="user", content="问题")],
        )
        await manager.append_event(run.run_id, canonical_run_record(
            "usage_committed", {"usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}, "created_at": 1.0},
        ))
        await manager.finish_run(run.run_id, terminal_status, "上游中断" if terminal_status == RunStatus.FAILED else None)
        records = manager.repository.read_records(run.run_id)
        journal.create_journal(conversation_id, run.run_id, [
            {key: value for key, value in record.items() if key != "record_index"}
            for record in records[:-1]
        ])
        repository, _journal, recovered = _restart_recover(persistence)
        assert recovered == [run.run_id]
        assert repository.get_run(run.run_id)["status"] == "interrupted"
        assert [record["record_type"] for record in repository.read_records(run.run_id)].count("run_finished") == 1
        with persistence.connect() as connection:
            usage = connection.execute("SELECT calls, total_tokens FROM usage_stats WHERE model_id = 'model'").fetchone()
        assert tuple(usage) == (1, 12)

    asyncio.run(scenario())


def test_started_tool_without_result_recovers_as_unknown_side_effect(tmp_path):
    persistence, _chat, _journal, manager, conversation_id, node_id = _runtime(tmp_path)
    run = asyncio.run(_active_tool_run(manager, conversation_id, node_id))
    asyncio.run(manager.append_event(run.run_id, canonical_run_record(
        "tool_execution_started", {"ref": 0, "started_at": 2.0}
    )))
    marker = tmp_path / "tool-side-effect.txt"
    marker.write_text("一次", encoding="utf-8")

    repository, _journal, recovered = _restart_recover(persistence)
    records = repository.read_records(run.run_id, 0)
    result = next(
        record for record in records if record["record_type"] == "tool_result_committed"
    )

    assert recovered == [run.run_id]
    assert result["status"] == "failed"
    assert result["error"] == "工具副作用状态未知"
    assert marker.read_text(encoding="utf-8") == "一次"
    assert records[-1]["status"] == "interrupted"
    with persistence.connect() as connection:
        assert connection.execute(
            "SELECT committed_at FROM runs WHERE id = ?", (run.run_id,)
        ).fetchone()[0] is not None


def test_completed_tool_result_is_retained_without_reexecution_on_recovery(tmp_path):
    persistence, _chat, _journal, manager, conversation_id, node_id = _runtime(tmp_path)
    run = asyncio.run(_active_tool_run(manager, conversation_id, node_id))
    asyncio.run(manager.append_event(run.run_id, canonical_run_record(
        "tool_execution_started", {"ref": 0, "started_at": 2.0}
    )))
    marker = tmp_path / "completed-tool-side-effect.txt"
    marker.write_text("一次", encoding="utf-8")
    asyncio.run(manager.append_event(run.run_id, canonical_run_record(
        "tool_result_committed",
        {
            "ref": 0,
            "result_id": "result-recovery",
            "status": "completed",
            "output": "已执行",
            "created_at": 3.0,
        },
    )))

    repository, _journal, recovered = _restart_recover(persistence)
    records = repository.read_records(run.run_id, 0)
    results = [record for record in records if record["record_type"] == "tool_result_committed"]

    assert recovered == [run.run_id]
    assert len(results) == 1
    assert results[0]["result_id"] == "result-recovery"
    assert results[0]["status"] == "completed"
    assert marker.read_text(encoding="utf-8") == "一次"
    assert records[-1]["status"] == "interrupted"


def test_restart_verifies_committed_records_before_deleting_leftover_journal(tmp_path):
    asyncio.run(_restart_verifies_committed_records_before_deleting_leftover_journal(tmp_path))


async def _restart_verifies_committed_records_before_deleting_leftover_journal(tmp_path):
    persistence, _chat, journal, manager, conversation_id, node_id = _runtime(tmp_path)
    run = await manager.create_run(
        conversation_id=conversation_id,
        kind="chat",
        target_node_id=node_id,
        metadata={
            "provider_id": "provider",
            "model_id": "model",
            "permission_mode": "default",
            "task_context_mode": "attached",
        },
        initial_records=[
            _message(manager, message_id="user-leftover", role="user", content="问题")
        ],
    )
    await manager.append_event(run.run_id, _message(
        manager,
        message_id="assistant-leftover",
        role="assistant",
        content="回答",
        round_index=0,
    ))
    original_delete = journal.delete_journal
    failed = False

    def fail_once(*args, **kwargs):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("日志删除失败")
        return original_delete(*args, **kwargs)

    journal.delete_journal = fail_once
    await manager.finish_run(run.run_id, RunStatus.COMPLETED)
    path = journal.path_for(conversation_id, run.run_id)
    records_before_restart = manager.repository.read_records(run.run_id, 0)

    assert path.exists()
    repository, restarted_journal, recovered = _restart_recover(persistence)
    records_after_restart = repository.read_records(run.run_id, 0)

    assert recovered == []
    assert not restarted_journal.path_for(conversation_id, run.run_id).exists()
    assert records_after_restart == records_before_restart
    assert [record["record_index"] for record in records_after_restart] == list(
        range(len(records_after_restart))
    )
    assert sum(record["record_type"] == "run_finished" for record in records_after_restart) == 1
    assert records_after_restart[-1]["status"] == "completed"


def test_blob_recovery_cleans_temp_and_orphan_but_keeps_active_journal_reference(tmp_path):
    persistence, _chat, _journal, manager, conversation_id, node_id = _runtime(tmp_path)
    run = asyncio.run(_active_tool_run(manager, conversation_id, node_id))
    asyncio.run(manager.append_event(run.run_id, canonical_run_record(
        "tool_execution_started", {"ref": 0, "started_at": 2.0}
    )))
    referenced = manager.blob_reference("活动日志引用正文")
    asyncio.run(manager.append_event(run.run_id, canonical_run_record(
        "tool_result_committed",
        {
            "ref": 0,
            "result_id": "result-blob-recovery",
            "status": "completed",
            "output": "正文已截断",
            "raw_ref": referenced,
            "created_at": 3.0,
        },
    )))
    orphan = manager.blob_reference("无引用正文")
    referenced_path = persistence.blobs_dir / referenced["blob_id"][:2] / f"{referenced['blob_id']}.gz"
    orphan_path = persistence.blobs_dir / orphan["blob_id"][:2] / f"{orphan['blob_id']}.gz"
    abandoned_temp = persistence.tmp_dir / "abandoned.tmp"
    abandoned_temp.write_bytes(b"incomplete")

    assert referenced_path.exists()
    assert orphan_path.exists()
    assert abandoned_temp.exists()

    restarted_persistence = SQLitePersistence(tmp_path)
    restarted_persistence.initialize()
    assert not abandoned_temp.exists()
    assert orphan_path.exists()

    restarted_persistence.reclaim_blobs()

    assert referenced_path.exists()
    assert not orphan_path.exists()


def test_torn_final_row_is_discarded_even_when_json_is_valid(tmp_path):
    _persistence, _chat, journal, manager, conversation_id, node_id = _runtime(tmp_path)
    run = asyncio.run(manager.create_run(
        conversation_id=conversation_id,
        kind="chat",
        target_node_id=node_id,
        metadata={
            "provider_id": "provider",
            "model_id": "model",
            "permission_mode": "default",
            "task_context_mode": "attached",
        },
        initial_records=[
            _message(manager, message_id="user-torn", role="user", content="问题")
        ],
    ))
    path = journal.path_for(conversation_id, run.run_id)
    with path.open("ab") as handle:
        handle.write(b'[2,"message_committed",{}]')

    assert len(journal.read_rows(conversation_id, run.run_id)) == 2
    assert path.read_bytes().endswith(b"\n")


@pytest.mark.parametrize(
    ("conversation_id", "run_id"),
    [
        ("../outside", "run"),
        ("conversation", "../outside"),
        ("conversation\\outside", "run"),
        ("conversation", "run/outside"),
    ],
)
def test_journal_identifiers_cannot_escape_root(tmp_path, conversation_id, run_id):
    journal = RunJournal(tmp_path / "conversations")

    with pytest.raises(ValueError, match="path separators"):
        journal.path_for(conversation_id, run_id)


def test_prune_summary_is_a_durable_terminal_result_without_assistant(tmp_path):
    persistence, chat, journal, manager, conversation_id, node_id = _runtime(tmp_path)
    summary_text = "完整剪枝摘要" * 20_000
    summary_data = {
        "covered_node_ids": [], "covered_direct_child_ids": [], "compact_node_ids": [],
        "truncated_node_ids": [], "coverage_notes": [],
    }

    async def scenario():
        run = await manager.create_run(
            conversation_id=conversation_id, kind="direct_response",
            anchor_node_id=node_id, target_node_id=node_id,
            metadata={"permission_mode": "default", "task_context_mode": "attached"},
            initial_records=[_message(manager, message_id="prune-input", role="user", content="/prune-summary", audience="internal")],
        )
        with pytest.raises(ValueError, match="final assistant"):
            await manager.finish_run(run.run_id, RunStatus.COMPLETED)
        with pytest.raises(ValueError, match="non-empty"):
            _message(manager, message_id="empty", role="user", content="", subtype="prune_summary", data=summary_data)
        await manager.append_event(run.run_id, _message(
            manager, message_id="summary", role="user", content=summary_text,
            subtype="prune_summary", data=summary_data,
        ))
        with pytest.raises(ValueError, match="single summary"):
            await manager.append_event(run.run_id, _message(
                manager, message_id="second-summary", role="user", content="第二份",
                subtype="prune_summary", data=summary_data,
            ))
        assert messages_by_node(chat, conversation_id, [node_id]).get(node_id, []) == []
        await manager.finish_run(run.run_id, RunStatus.COMPLETED)
        result = await manager.wait_for_terminal_result(run.run_id)
        assert result["content"] == summary_text
        assert not journal.path_for(conversation_id, run.run_id).exists()
        return run.run_id

    run_id = asyncio.run(scenario())
    repository = SQLiteRunRepository(persistence)
    records = repository.read_records(run_id)
    assert [record.get("role") for record in records if record["record_type"] == "message_committed"] == ["user", "user"]
    assert messages_by_node(ChatRepository(persistence), conversation_id, [node_id])[node_id][0]["content"] == summary_text
    from backend.core.transcript import TranscriptAssembler
    snapshot = TranscriptAssembler(persistence).run_snapshot(repository.get_run(run_id), records)
    assert [(item["type"], item["content"]) for item in snapshot["items"]] == [("prune_summary", summary_text)]


def test_prune_summary_cannot_replace_a_chat_answer(tmp_path):
    _persistence, _chat, _journal, manager, conversation_id, node_id = _runtime(tmp_path)

    async def scenario():
        run = await _active_tool_run(manager, conversation_id, node_id)
        with pytest.raises(ValueError, match="direct_response"):
            await manager.append_event(run.run_id, _message(
                manager, message_id="summary", role="user", content="摘要",
                subtype="prune_summary", data={
                    "covered_node_ids": [], "covered_direct_child_ids": [], "compact_node_ids": [],
                    "truncated_node_ids": [], "coverage_notes": [],
                },
            ))

    asyncio.run(scenario())
