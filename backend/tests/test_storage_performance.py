import asyncio
from contextlib import contextmanager

import pytest
import backend.core.runs.journal as journal_module
from backend.core.chat.chat_manager import ChatManager, _estimate_stream_tokens
from backend.core.persistence.blob_store import BlobStore
from backend.core.persistence.database import SQLitePersistence
from backend.core.persistence.repository import ChatRepository
from backend.core.persistence.run_repository import SQLiteRunRepository
from backend.core.runs import RunJournal, RunManager, RunStatus, canonical_run_record
from backend.core.runs.timeline import RunTimelineReducer
from backend.core.transcript import TranscriptAssembler


CHAT_CONTEXT = {
    "provider_id": "provider",
    "model_id": "model",
    "permission_mode": "default",
    "task_context_mode": "attached",
}


def _message(manager, message_id, role, content, **extra):
    return canonical_run_record("message_committed", {
        "message_id": message_id,
        "role": role,
        "content": manager.stored_text(content),
        "audience": "both",
        "created_at": float(extra.pop("created_at", 1.0)),
        **extra,
    })


def _runtime(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    repository = ChatRepository(persistence)
    conversation_id = repository.create_conversation(title="性能测试")
    root_node_id = repository.create_node(conversation_id, parent_id=None)
    journal = RunJournal(tmp_path / "conversations")
    manager = RunManager(
        repository=SQLiteRunRepository(persistence),
        journal=journal,
    )
    return persistence, repository, journal, manager, conversation_id, root_node_id


def _write_transactions(statements):
    return [
        statement
        for statement in statements
        if statement.lstrip().upper().startswith("BEGIN IMMEDIATE")
    ]


def _select_count(statements):
    return sum(
        statement.lstrip().upper().startswith(("SELECT", "WITH"))
        for statement in statements
    )


@pytest.mark.parametrize("text", ["", " \n\t", "abcde", "中文😀\n```python\nx = 1\n```\n" * 100])
@pytest.mark.parametrize("chunk_size", [1, 3, 8, 64])
def test_live_token_estimate_is_independent_of_chunk_boundaries(text, chunk_size):
    counts = {"characters": 0, "cjk": 0, "non_space": 0}
    actual = 0
    for start in range(0, len(text), chunk_size):
        actual = _estimate_stream_tokens(text[start:start + chunk_size], counts)
    cjk = sum("\u3400" <= char <= "\u9fff" for char in text)
    non_space = sum(not char.isspace() for char in text)
    expected = max(1, cjk + (non_space - cjk + 2) // 3) if text else 0
    assert actual == expected
    assert counts == {"characters": len(text), "cjk": cjk, "non_space": non_space}


def test_journal_batch_rolls_back_only_new_validation_state(tmp_path):
    _persistence, _repository, journal, manager, conversation_id, node_id = _runtime(tmp_path)
    run = asyncio.run(manager.create_run(
        conversation_id=conversation_id, kind="chat", target_node_id=node_id,
        metadata=CHAT_CONTEXT,
    ))
    journal.append_records(conversation_id, run.run_id, (
        _message(manager, f"history-{index}", "assistant", "完成") for index in range(3000)
    ))
    path = journal.path_for(conversation_id, run.run_id)
    before = path.read_bytes()
    sequence = journal._state_by_path[path]
    next_index = sequence.next_index
    with pytest.raises(ValueError, match="message_id may appear only once"):
        journal.append_records(conversation_id, run.run_id, [
            _message(manager, "new-message", "assistant", "新增"),
            _message(manager, "history-0", "assistant", "重复"),
        ])
    assert path.read_bytes() == before
    assert sequence.next_index == next_index
    accepted = journal.append_record(
        conversation_id, run.run_id, _message(manager, "new-message", "assistant", "新增"),
    )
    assert accepted["record_index"] == next_index
    assert not any(isinstance(value, (set, list, dict)) and len(value) > 1 for value in vars(sequence).values())


def test_thousand_text_deltas_do_not_touch_journal_fsync_or_sql(
    tmp_path, monkeypatch
):
    async def run():
        persistence, _repository, journal, manager, conversation_id, node_id = (
            _runtime(tmp_path)
        )
        active = await manager.create_run(
            conversation_id=conversation_id,
            kind="chat",
            target_node_id=node_id,
            metadata=CHAT_CONTEXT,
            initial_records=[_message(manager, "user-delta", "user", "问题")],
        )
        path = journal.path_for(conversation_id, active.run_id)
        before = path.read_bytes()
        append_calls = 0
        fsync_calls = 0
        sql_statements = []
        original_append = journal.append_records
        original_fsync = journal_module.os.fsync
        original_connect = persistence.connect

        def traced_append(*args, **kwargs):
            nonlocal append_calls
            append_calls += 1
            return original_append(*args, **kwargs)

        def traced_fsync(*args, **kwargs):
            nonlocal fsync_calls
            fsync_calls += 1
            return original_fsync(*args, **kwargs)

        @contextmanager
        def traced_connect():
            with original_connect() as connection:
                connection.set_trace_callback(sql_statements.append)
                yield connection

        monkeypatch.setattr(journal, "append_records", traced_append)
        monkeypatch.setattr(journal_module.os, "fsync", traced_fsync)
        monkeypatch.setattr(persistence, "connect", traced_connect)

        for index in range(1500):
            await manager.append_event(active.run_id, {
                "event_type": (
                    "reasoning_delta" if index % 2 else "process_content_delta"
                ),
                "text": "片段",
            })

        assert path.read_bytes() == before
        assert len(journal.read_rows(conversation_id, active.run_id)) == 2
        assert manager.get_run(active.run_id)["stream_revision"] == 1500
        assert append_calls == 0
        assert fsync_calls == 0
        assert _write_transactions(sql_statements) == []

    asyncio.run(run())


def test_chat_sql_writes_are_only_skeleton_and_terminal_commit(tmp_path):
    async def run():
        persistence, _repository, _journal, manager, conversation_id, node_id = (
            _runtime(tmp_path)
        )
        statements = []
        original_connect = persistence.connect

        @contextmanager
        def traced_connect():
            with original_connect() as connection:
                connection.set_trace_callback(statements.append)
                yield connection

        persistence.connect = traced_connect
        active = await manager.create_run(
            conversation_id=conversation_id,
            kind="chat",
            target_node_id=node_id,
            metadata=CHAT_CONTEXT,
            initial_records=[_message(manager, "user-sql", "user", "执行")],
        )
        assert len(_write_transactions(statements)) == 1

        await manager.append_event(active.run_id, _message(
            manager,
            "assistant-tool",
            "assistant",
            "",
            round_index=0,
            tool_calls=[{
                "ref": 0,
                "tool_call_id": "call-sql",
                "name": "read_file",
                "arguments": manager.stored_text('{"path":"README.md"}'),
            }],
        ))
        await manager.append_event(active.run_id, canonical_run_record(
            "tool_execution_started",
            {"ref": 0, "started_at": 2.0},
        ))
        await manager.append_event(active.run_id, canonical_run_record(
            "tool_result_committed",
            {
                "ref": 0,
                "result_id": "result-sql",
                "status": "completed",
                "output": "读取完成",
                "created_at": 3.0,
            },
        ))
        await manager.append_event(active.run_id, _message(
            manager,
            "assistant-final",
            "assistant",
            "完成",
            created_at=4.0,
            round_index=1,
        ))

        with persistence.connect() as connection:
            active_rows = connection.execute(
                "SELECT COUNT(*) FROM run_records WHERE run_id = ?",
                (active.run_id,),
            ).fetchone()[0]
        assert active_rows == 0
        assert len(_write_transactions(statements)) == 1

        await manager.finish_run(active.run_id, RunStatus.COMPLETED)

        assert len(_write_transactions(statements)) == 2
        with persistence.connect() as connection:
            record_types = [
                row[0]
                for row in connection.execute(
                    """
                    SELECT record_type
                    FROM run_records
                    WHERE run_id = ?
                    ORDER BY record_index
                    """,
                    (active.run_id,),
                ).fetchall()
            ]
        assert record_types == [
            "run_opened",
            "message_committed",
            "message_committed",
            "tool_execution_started",
            "tool_result_committed",
            "message_committed",
            "run_finished",
        ]

    asyncio.run(run())


def test_active_text_patch_reuses_static_projection_without_persistent_reads(
    tmp_path, monkeypatch
):
    persistence, _repository, _journal, manager, conversation_id, node_id = (
        _runtime(tmp_path)
    )
    active = asyncio.run(manager.create_run(
        conversation_id=conversation_id,
        kind="chat",
        target_node_id=node_id,
        metadata=CHAT_CONTEXT,
        initial_records=[_message(manager, "user-patch", "user", "问题")],
    ))
    statements = []
    original_connect = persistence.connect

    @contextmanager
    def traced_connect():
        with original_connect() as connection:
            connection.set_trace_callback(statements.append)
            yield connection

    monkeypatch.setattr(persistence, "connect", traced_connect)
    session = TranscriptAssembler(persistence).patch_session(active.to_dict())
    first = session.feed({
        "stream_revision": 0,
        "event_type": "process_content_delta",
        "text": "第一段",
    })
    assert first is not None
    assert statements

    statements.clear()
    snapshot = session.reducer.snapshot

    def fail_on_full_projection(*_args, **_kwargs):
        raise AssertionError("连续文字追加不应读取完整时间线或重新投影历史")

    monkeypatch.setattr(session.reducer, "snapshot", fail_on_full_projection)
    monkeypatch.setattr(session.assembler, "live_node_items", fail_on_full_projection)
    second = session.feed({
        "stream_revision": 1,
        "event_type": "process_content_delta",
        "text": "第二段",
    })

    assert second is not None
    assert statements == []
    first_process = next(op["item"] for op in first["operations"] if op.get("item", {}).get("type") == "assistant_process")
    assert first_process["blocks"][0]["content"] == "第一段"
    assert second["operations"] == [{
        "op": "append_text", "id": first_process["id"],
        "block_id": first_process["blocks"][0]["id"], "text": "第二段",
    }]
    usage = session.feed({"event_type": "usage_updated", "total_tokens": 20, "stream_revision": 2})
    assert usage["operations"] == [{
        "op": "upsert", "index": 2,
        "item": {"type": "run_status", "id": f"run-status:{session.run_id}",
                 "conversation_id": conversation_id, "node_id": node_id,
                 "run_id": session.run_id, "status": "running", "usage": {"total_tokens": 20}},
    }]
    assert statements == []
    assert snapshot()["entries"][-1]["block"]["content"] == "第一段第二段"


@pytest.mark.parametrize("scope", ["node", "run"])
@pytest.mark.parametrize("kind,channel", [("command", "stdout"), ("command", "stderr"), ("workflow", None)])
def test_log_patches_append_without_rebuilding_full_projection(tmp_path, monkeypatch, scope, kind, channel):
    persistence, _repository, _journal, manager, conversation_id, node_id = _runtime(tmp_path)
    metadata = (
        {"command": "echo", "cwd": str(tmp_path), "shell": "test"}
        if kind == "command" else {"script": "export default () => {}"}
    )
    run = asyncio.run(manager.create_run(
        conversation_id=conversation_id, kind=kind, anchor_node_id=node_id, metadata=metadata,
    ))
    assembler = TranscriptAssembler(persistence)
    session = (assembler.patch_session if scope == "node" else assembler.run_patch_session)(run.to_dict())
    chunks = ["第一段\r\n", "第二段🙂\t"]

    def event(index):
        payload = (
            {"channel": channel, "content": {"inline": chunks[index]}, "created_at": 1.0 + index}
            if kind == "command" else {"message": chunks[index], "data": {"index": index}, "created_at": 1.0 + index}
        )
        record = canonical_run_record("command_output_committed" if kind == "command" else "workflow_log", payload)
        return {"event_type": record.pop("record_type"), "stream_revision": index, **record}

    first = session.feed(event(0))
    process = next(op["item"] for op in first["operations"]
                   if op.get("item", {}).get("type") == "assistant_process")
    snapshot = session.reducer.snapshot

    def fail_on_full_projection(*_args, **_kwargs):
        raise AssertionError("日志追加不应读取累计全文或重新投影历史")

    monkeypatch.setattr(session.reducer, "snapshot", fail_on_full_projection)
    second = session.feed(event(1))
    assert second["operations"] == [{
        "op": "append_text", "id": process["id"],
        "block_id": process["blocks"][0]["id"], "text": chunks[1],
    }]
    state = snapshot()
    assert state["entries"][-1]["block"]["content"] == "".join(chunks)
    if kind == "command":
        assert state["command_output"] == {
            "stdout": "".join(chunks) if channel == "stdout" else "",
            "stderr": "".join(chunks) if channel == "stderr" else "",
        }
    else:
        assert state["workflow_logs"] == [
            {"message": text, "data": {"index": index}} for index, text in enumerate(chunks)
        ]


def test_command_output_preserves_channels_and_appends_after_restore():
    reducer = RunTimelineReducer("run-command-output", run_kind="command")
    stdout = "标准输出\r\n" + "甲🙂" * 40
    stderr = "错误输出\t" + "乙\n" * 40
    for _ in range(2000):
        for channel, text in (("stdout", stdout), ("stderr", stderr)):
            reducer.apply(canonical_run_record("command_output_committed", {
                "channel": channel, "content": {"inline": text}, "created_at": 1.0,
            }))
    exported = reducer.export(4000)
    assert exported["state"]["command_output"] == {
        "stdout": stdout * 2000, "stderr": stderr * 2000,
    }
    restored = RunTimelineReducer.restore(exported)
    for target in (reducer, restored):
        target.apply(canonical_run_record("command_output_committed", {
            "channel": "stderr", "content": {"inline": "恢复后追加\r\n"}, "created_at": 2.0,
        }))
        target.apply(canonical_run_record("run_finished", {
            "status": "completed", "finished_at": 3.0,
        }))
    assert restored.export(4002) == reducer.export(4002)
    state = restored.snapshot()
    assert state["command_output"] == {
        "stdout": stdout * 2000, "stderr": stderr * 2000 + "恢复后追加\r\n",
    }
    assert state["answer"] == ((stdout + stderr) * 2000 + "恢复后追加\r\n").strip()
    assert exported["state"]["command_output"]["stderr"] == stderr * 2000
    state["command_output"]["stdout"] = "外部修改"
    assert restored.snapshot()["command_output"]["stdout"] == stdout * 2000


def test_exported_timeline_remains_independent_of_later_updates_and_consumers():
    reducer = RunTimelineReducer("run-export", run_kind="chat")
    reducer.apply(canonical_run_record("message_committed", {
        "message_id": "assistant-tool", "role": "assistant",
        "content": {"inline": "准备读取"}, "audience": "both", "created_at": 1.0,
        "tool_calls": [{"ref": 0, "tool_call_id": "call-export", "name": "read",
                        "arguments": {"inline": '{"path":"hello.txt"}'}}],
    }))
    reducer.apply({"event_type": "tool_progress", "ref": 0, "phase": "reading",
                   "data": {"paths": ["hello.txt"]}})
    exported = reducer.export(2)
    restored = RunTimelineReducer.restore(exported)
    reducer.apply(canonical_run_record("tool_result_committed", {
        "ref": 0, "result_id": "result-export", "status": "completed",
        "output": "读取完成", "created_at": 2.0,
    }))
    assert exported["state"]["tool_calls"][0]["status"] == "running"
    assert exported["state"]["result_overrides_by_call_id"] == {}
    assert reducer.snapshot()["tool_calls"][0]["status"] == "complete"
    exported["state"]["tool_calls"][0]["progress"]["data"]["paths"].append("changed.txt")
    exported["state"]["entries"][0]["block"]["content"] = "修改副本"
    for state in [reducer.snapshot(), restored.snapshot()]:
        assert state["tool_calls"][0]["progress"]["data"]["paths"] == ["hello.txt"]
        assert state["entries"][0]["block"]["content"] == "准备读取"


def test_transcript_query_count_is_fixed_and_raw_blob_is_lazy(tmp_path, monkeypatch):
    persistence, repository, _journal, manager, conversation_id, root_node_id = (
        _runtime(tmp_path)
    )

    async def populate():
        parent_id = root_node_id
        node_ids = []
        for index in range(120):
            node_id = repository.create_node(
                conversation_id, parent_id=parent_id, child_order=0
            )
            active = await manager.create_run(
                conversation_id=conversation_id,
                kind="chat",
                target_node_id=node_id,
                metadata=CHAT_CONTEXT,
                initial_records=[_message(
                    manager,
                    f"assistant-tool-{index}",
                    "assistant",
                    "",
                    created_at=index + 1,
                    round_index=0,
                    tool_calls=[{
                        "ref": 0,
                        "tool_call_id": f"call-{index}",
                        "name": "large_tool",
                        "arguments": manager.stored_text(f'{{"index":{index}}}'),
                    }],
                )],
            )
            await manager.append_event(active.run_id, canonical_run_record(
                "tool_execution_started",
                {"ref": 0, "started_at": float(index + 1)},
            ))
            await manager.append_event(active.run_id, canonical_run_record(
                "tool_result_committed",
                {
                    "ref": 0,
                    "result_id": f"result-{index}",
                    "status": "completed",
                    "output": f"large result {index}",
                    "raw_ref": manager.blob_reference(
                        f"large result {index}\n" + ("x" * 20000)
                    ),
                    "created_at": float(index + 1),
                },
            ))
            await manager.append_event(active.run_id, _message(
                manager,
                f"assistant-final-{index}",
                "assistant",
                "完成",
                created_at=index + 1,
                round_index=1,
            ))
            await manager.finish_run(active.run_id, RunStatus.COMPLETED)
            node_ids.append(node_id)
            parent_id = node_id
        return node_ids

    node_ids = asyncio.run(populate())

    def fail_on_blob_read(*_args, **_kwargs):
        raise AssertionError("默认加载读取了工具原始 blob")

    monkeypatch.setattr(BlobStore, "get_text", fail_on_blob_read)
    monkeypatch.setattr(BlobStore, "get_text_by_id", fail_on_blob_read)
    statements = []
    original_connect = persistence.connect

    @contextmanager
    def traced_connect():
        with original_connect() as connection:
            connection.set_trace_callback(statements.append)
            yield connection

    monkeypatch.setattr(persistence, "connect", traced_connect)
    assembler = TranscriptAssembler(persistence)

    shallow_items = assembler.snapshot(conversation_id, node_ids[4])["items"]
    shallow_queries = _select_count(statements)
    statements.clear()
    deep_items = assembler.snapshot(conversation_id, node_ids[-1])["items"]
    deep_queries = _select_count(statements)

    assert deep_queries == shallow_queries
    assert len([item for item in shallow_items if item["type"] == "assistant_process"]) == 5
    assert len([item for item in deep_items if item["type"] == "assistant_process"]) == 120
    assert all(
        len(block["result_preview"]) <= 4096
        for item in deep_items
        if item["type"] == "assistant_process"
        for block in item["blocks"]
        if block["type"] == "tool_call"
    )

    class Storage:
        storage_dir = str(tmp_path / "conversations")

    class Prompts:
        @staticmethod
        def load(_prompt_id):
            return None

    chat_manager = ChatManager(
        model_manager=None,
        storage=Storage(),
        prompts=Prompts(),
        chat_repository=repository,
        run_manager=manager,
    )
    conversation = chat_manager.get_conversation(conversation_id)
    model_messages = chat_manager._prepare_messages_for_api_with_conversation(
        conversation
    )
    tool_messages = [message for message in model_messages if message["role"] == "tool"]

    assert len(tool_messages) == 120
    assert tool_messages[-1]["content"] == "large result 119"


def test_startup_discovers_first_rows_before_replaying_only_active_journals(
    tmp_path, monkeypatch
):
    persistence, repository, journal, manager, conversation_id, root_node_id = (
        _runtime(tmp_path)
    )

    async def populate():
        parent_id = root_node_id
        for index in range(20):
            node_id = repository.create_node(conversation_id, parent_id=parent_id)
            completed = await manager.create_run(
                conversation_id=conversation_id,
                kind="chat",
                target_node_id=node_id,
                metadata=CHAT_CONTEXT,
                initial_records=[
                    _message(manager, f"history-user-{index}", "user", "已完成历史"),
                    _message(
                        manager,
                        f"history-assistant-{index}",
                        "assistant",
                        "完成",
                        created_at=2.0,
                        round_index=0,
                    ),
                ],
            )
            await manager.finish_run(completed.run_id, RunStatus.COMPLETED)
            parent_id = node_id
        active_ids = []
        for index in range(2):
            node_id = repository.create_node(
                conversation_id, parent_id=parent_id
            )
            active = await manager.create_run(
                conversation_id=conversation_id,
                kind="chat",
                target_node_id=node_id,
                metadata=CHAT_CONTEXT,
                initial_records=[_message(
                    manager, f"active-{index}", "user", "未完成运行"
                )],
            )
            active_ids.append(active.run_id)
            parent_id = node_id
        return active_ids

    active_ids = asyncio.run(populate())
    assert len(journal.list_run_files()) == 2

    restarted_journal = RunJournal(persistence.home / "conversations")
    calls = []
    original_read_opened = restarted_journal.read_opened
    original_read_rows = restarted_journal.read_rows

    def traced_read_opened(conversation, run_id):
        calls.append(("opened", run_id))
        return original_read_opened(conversation, run_id)

    def traced_read_rows(conversation, run_id):
        calls.append(("rows", run_id))
        return original_read_rows(conversation, run_id)

    monkeypatch.setattr(restarted_journal, "read_opened", traced_read_opened)
    monkeypatch.setattr(restarted_journal, "read_rows", traced_read_rows)

    recovered = RunManager.recover_incomplete_runs(
        SQLiteRunRepository(persistence), restarted_journal
    )

    first_replay = next(index for index, call in enumerate(calls) if call[0] == "rows")
    assert calls[:first_replay] == [("opened", run_id) for run_id in sorted(active_ids)]
    assert {run_id for phase, run_id in calls if phase == "rows"} == set(active_ids)
    assert set(recovered) == set(active_ids)
