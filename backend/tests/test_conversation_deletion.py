from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api.router import api_v1_router
from backend.api.errors import ApiError
from backend.api.routes import conversations as conversations_route
from backend.api.routes.run_control import schedule_conversation_cleanup
from backend.api.routes.storage import storage_compact
from backend.core.chat.chat_manager import ChatManager
from backend.core.persistence.database import SQLitePersistence
from backend.core.persistence.repository import ChatRepository
from backend.core.persistence.run_repository import SQLiteRunRepository
from backend.core.runs import ProducerRegistry, RunJournal, RunManager, RunStatus, canonical_run_record
from backend.core.runs.idempotency import RunReferenceNotFoundError
from backend.core.server.admission import MutationAdmission
from backend.core.transcript import TranscriptAssembler
from backend.tests.test_mock_provider_http_v3 import http_v3_runtime


CONTEXT = {
    "provider_id": "provider", "model_id": "model",
    "permission_mode": "default", "task_context_mode": "attached",
}


def _runtime(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    chat = ChatRepository(persistence)
    runs = SQLiteRunRepository(persistence)
    manager = RunManager(repository=runs)
    return persistence, chat, manager


async def _completed(chat, manager, text="完成"):
    conversation_id = chat.create_conversation("删除测试", provider_id="provider", model_id="model")
    node_id = chat.create_node(conversation_id, None)
    run = await manager.create_run(
        conversation_id=conversation_id, kind="chat", target_node_id=node_id,
        metadata=CONTEXT,
        initial_records=[canonical_run_record("message_committed", {
            "message_id": "user", "role": "user", "content": manager.stored_text(text),
            "audience": "both", "created_at": 1.0,
        })],
    )
    await manager.append_event(run.run_id, canonical_run_record("message_committed", {
        "message_id": "answer", "role": "assistant", "content": manager.stored_text(text),
        "audience": "both", "created_at": 2.0,
    }))
    await manager.finish_run(run.run_id, RunStatus.COMPLETED)
    return conversation_id, node_id, run.run_id


def _app(persistence, chat, manager):
    app = FastAPI()
    app.include_router(api_v1_router)
    chat_manager = ChatManager.__new__(ChatManager)
    chat_manager.chat_repository = chat
    chat_manager.current_conversation = None
    chat_manager._conv_locks = {}
    app.state.chat_manager = chat_manager
    app.state.persistence = persistence
    app.state.run_manager = manager
    app.state.config_manager = SimpleNamespace(data={"projects": {}}, save=lambda: None)
    app.state.mutation_admission = MutationAdmission()
    app.state.producer_registry = ProducerRegistry.for_run_manager(manager)
    app.state.conversation_cleanup_task = None
    app.state.subagent_executor = None
    app.state.command_executor = None
    app.state.workflow_manager = None
    manager.add_finish_listener(lambda _run: schedule_conversation_cleanup(app))
    return app


def _purge(persistence, batch_size=16):
    batches = 0
    while persistence.purge_deleted_conversation_batch(batch_size=batch_size):
        batches += 1
        assert batches < 10000
    return batches


@pytest.mark.parametrize("record_count", [10, 10000])
def test_delete_does_not_load_or_delete_history(tmp_path, monkeypatch, record_count):
    persistence, chat, manager = _runtime(tmp_path)
    conversation_id, node_id, run_id = asyncio.run(_completed(chat, manager))
    with persistence.connect() as conn:
        conn.executemany(
            "INSERT INTO run_records VALUES (?, ?, 'command_output_committed', '{}')",
            [(run_id, 100 + index) for index in range(record_count)],
        )
    app = _app(persistence, chat, manager)
    scheduled = []
    monkeypatch.setattr(conversations_route, "schedule_conversation_cleanup", scheduled.append)
    original = persistence.connect
    statements = []

    @contextmanager
    def metadata_only():
        with original() as conn:
            def authorize(action, table, *_args):
                if action in {sqlite3.SQLITE_READ, sqlite3.SQLITE_DELETE} and table in {
                    "nodes", "runs", "run_records", "run_blob_refs", "blobs",
                }:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            conn.set_authorizer(authorize)
            conn.set_trace_callback(statements.append)
            yield conn

    monkeypatch.setattr(persistence, "connect", metadata_only)
    with TestClient(app) as client:
        url = f"/api/v1/conversations/{conversation_id}"
        assert client.delete(url).status_code == 200
        assert client.delete(url).status_code == 200
    assert scheduled == [app]
    assert sum(statement.startswith("UPDATE conversations SET deleted_at") for statement in statements) == 1
    monkeypatch.setattr(persistence, "connect", original)
    with original() as conn:
        assert conn.execute("SELECT COUNT(*) FROM run_records").fetchone()[0] == record_count + 4
    with pytest.raises(KeyError):
        chat.get_conversation(conversation_id)
    assert chat.list_conversations() == []
    with pytest.raises(KeyError):
        chat.create_node(conversation_id, node_id)
    with pytest.raises(KeyError):
        TranscriptAssembler(persistence).snapshot(conversation_id)


def test_branch_delete_is_repeatable_and_reclaims_only_removed_references(tmp_path, monkeypatch):
    persistence, chat, manager = _runtime(tmp_path)
    conversation_id, root, _ = asyncio.run(_completed(chat, manager))
    survivor = chat.create_node(conversation_id, root, focus=False)
    branch = chat.create_node(conversation_id, root)
    tip = chat.create_node(conversation_id, branch)

    async def finish(node_id, text):
        content = manager.blob_reference(text)
        run = await manager.create_run(
            conversation_id=conversation_id, kind="chat", target_node_id=node_id,
            metadata=CONTEXT,
            initial_records=[canonical_run_record("message_committed", {
                "message_id": f"user-{node_id}", "role": "user", "content": {"blob": content, "preview": text},
                "audience": "both", "created_at": 1.0,
            })],
        )
        await manager.append_event(run.run_id, canonical_run_record("message_committed", {
            "message_id": f"answer-{node_id}", "role": "assistant", "content": {"inline": "完成"},
            "audience": "both", "created_at": 2.0,
        }))
        await manager.finish_run(run.run_id, RunStatus.COMPLETED)
        return run.run_id, content["blob_id"]

    removed_run, removed_blob = asyncio.run(finish(tip, "只被删除分支引用"))
    _, shared_blob = asyncio.run(finish(branch, "多个分支共享"))
    surviving_run, _ = asyncio.run(finish(survivor, "多个分支共享"))
    unrelated_blob = manager.blob_reference("与本次删除无关")["blob_id"]
    app = _app(persistence, chat, manager)
    scheduled = []
    monkeypatch.setattr(conversations_route, "schedule_conversation_cleanup", scheduled.append)
    with TestClient(app) as client:
        url = f"/api/v1/conversations/{conversation_id}/nodes/{branch}"
        first = client.delete(url)
        assert first.status_code == 200, first.text
        assert first.json()["new_current_node_id"] == root
        assert {row["id"] for row in chat.list_nodes(conversation_id)} == {root, survivor}
        assert manager.get_run(removed_run) is None
        assert manager.get_run(surviving_run) is not None
        chat.update_conversation(conversation_id, current_node_id=survivor)
        repeated = client.delete(url)
        assert repeated.status_code == 200, repeated.text
        assert repeated.json()["new_current_node_id"] == survivor
        assert chat.get_conversation(conversation_id)["current_node_id"] == survivor
    assert scheduled == [app, app]

    def blob_path(blob_id):
        return persistence.blobs_dir / blob_id[:2] / f"{blob_id}.gz"

    assert blob_path(removed_blob).exists()
    _purge(persistence)
    assert not blob_path(removed_blob).exists()
    assert blob_path(shared_blob).exists()
    assert blob_path(unrelated_blob).exists()


def test_deleting_last_conversation_keeps_empty_project_visible(http_v3_runtime):
    runtime = http_v3_runtime
    project = runtime.home / "retained-project"
    project.mkdir()
    response = runtime.client.post(
        "/api/v1/conversations",
        json={"title": "Only conversation", "workspace": {"cwd": str(project), "label": "Retained Project"}},
    )
    assert response.status_code == 200
    conversation = response.json()
    response = runtime.client.delete(f"/api/v1/conversations/{conversation['id']}")
    assert response.status_code == 200
    assert runtime.chat_manager.list_conversations() == []
    projects = runtime.client.get("/api/v1/projects").json()["projects"]
    assert len(projects) == 1
    assert projects[0]["path"] == str(project.resolve())
    assert projects[0]["conversation_count"] == 0


def test_deleted_history_is_inaccessible_through_all_public_entries(tmp_path):
    persistence, chat, manager = _runtime(tmp_path)
    conversation_id, _node, run_id = asyncio.run(_completed(chat, manager))
    chat.delete_conversation(conversation_id)
    client = TestClient(_app(persistence, chat, manager))
    for path in (
        f"conversations/{conversation_id}/tree",
        f"conversations/{conversation_id}/transcript",
        f"conversations/{conversation_id}/runs",
        f"conversations/{conversation_id}/task-state",
        f"conversations/{conversation_id}/plans/current",
        f"conversations/{conversation_id}/imports",
        f"runs/{run_id}", f"runs/{run_id}/events",
        f"runs/{run_id}?conversation_id=unrelated",
        f"tool-results/result?conversation_id={conversation_id}",
    ):
        assert client.get(f"/api/v1/{path}").status_code == 404, path
    with pytest.raises(RunReferenceNotFoundError):
        asyncio.run(manager.create_run(conversation_id=conversation_id, kind="chat", metadata=CONTEXT))
    assert manager.journal.list_run_files() == []


def test_indexed_reclamation_preserves_shared_content_and_skips_record_payloads(tmp_path, monkeypatch):
    persistence, chat, manager = _runtime(tmp_path)
    first, _, first_run = asyncio.run(_completed(chat, manager, "共同正文" * 6000))
    second, _, second_run = asyncio.run(_completed(chat, manager, "共同正文" * 6000))
    with persistence.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM run_blob_refs").fetchone()[0] == 2
        blob_id = conn.execute("SELECT blob_id FROM run_blob_refs LIMIT 1").fetchone()[0]
    blob = persistence.blobs_dir / blob_id[:2] / f"{blob_id}.gz"
    original = persistence.connect

    @contextmanager
    def without_payload_reads():
        with original() as conn:
            def authorize(action, table, column, *_args):
                return sqlite3.SQLITE_DENY if (
                    action == sqlite3.SQLITE_READ and table == "run_records" and column == "payload_json"
                ) else sqlite3.SQLITE_OK
            conn.set_authorizer(authorize)
            yield conn

    monkeypatch.setattr(persistence, "connect", without_payload_reads)
    chat.delete_conversation(first)
    assert _purge(persistence, batch_size=3) > 1
    assert blob.exists()
    assert persistence.reclaim_blobs() == 0
    assert chat.get_conversation(second)["id"] == second
    chat.delete_conversation(second)
    _purge(persistence)
    assert not blob.exists()
    with original() as conn:
        assert conn.execute("SELECT COUNT(*) FROM run_blob_refs").fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_purge_is_bounded_and_resumes_after_restart(tmp_path):
    persistence, chat, manager = _runtime(tmp_path)
    conversation_id, _, run_id = asyncio.run(_completed(chat, manager))
    with persistence.connect() as conn:
        conn.executemany("INSERT INTO run_records VALUES (?, ?, 'command_output_committed', '{}')",
                         [(run_id, 100 + index) for index in range(100)])
    imports = persistence.home / "conversations" / conversation_id / "imports" / "nested"
    imports.mkdir(parents=True)
    (imports / "file.txt").write_text("导入内容", encoding="utf-8")
    chat.delete_conversation(conversation_id)
    assert persistence.purge_deleted_conversation_batch(batch_size=7)
    with persistence.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM run_records").fetchone()[0] == 97
    restarted = SQLitePersistence(tmp_path)
    restarted.initialize()
    assert _purge(restarted, 7) >= 14
    assert not imports.exists()
    with restarted.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 0


def test_deleted_active_journal_is_not_recovered_into_visible_history(tmp_path):
    persistence, chat, manager = _runtime(tmp_path)
    conversation_id = chat.create_conversation("已删除的活动运行")
    asyncio.run(manager.create_run(conversation_id=conversation_id, kind="chat", metadata=CONTEXT))
    chat.delete_conversation(conversation_id)
    journal = RunJournal(persistence.home / "conversations")
    assert RunManager.recover_incomplete_runs(SQLiteRunRepository(persistence), journal) == []
    assert journal.list_run_files() == []
    _purge(persistence)
    assert chat.list_conversations() == []


def test_cleanup_waits_for_other_active_run_and_reuses_finish_listener(tmp_path):
    async def run():
        persistence, chat, manager = _runtime(tmp_path)
        deleted, _, _ = await _completed(chat, manager, "共享正文" * 6000)
        other = chat.create_conversation("仍在运行")
        active = await manager.create_run(conversation_id=other, kind="chat", metadata=CONTEXT)
        app = _app(persistence, chat, manager)
        chat.delete_conversation(deleted)
        schedule_conversation_cleanup(app)
        await app.state.conversation_cleanup_task
        with persistence.connect() as conn:
            assert conn.execute("SELECT 1 FROM conversations WHERE id = ?", (deleted,)).fetchone()
        await manager.finish_run(active.run_id, RunStatus.CANCELLED)
        await app.state.conversation_cleanup_task
        with persistence.connect() as conn:
            assert conn.execute("SELECT 1 FROM conversations WHERE id = ?", (deleted,)).fetchone() is None
        assert chat.get_conversation(other)["id"] == other
    asyncio.run(run())


def test_cleanup_stops_registered_producer_before_physical_deletion(tmp_path):
    async def run():
        persistence, chat, manager = _runtime(tmp_path)
        conversation_id = chat.create_conversation("删除活动任务")
        active = await manager.create_run(conversation_id=conversation_id, kind="direct_response", metadata=CONTEXT)
        app = _app(persistence, chat, manager)
        entered = asyncio.Event()

        async def produce():
            entered.set()
            await asyncio.Event().wait()

        task = app.state.producer_registry.create(active.run_id, produce(), name="deletion-test-producer")
        await entered.wait()
        chat.delete_conversation(conversation_id)
        schedule_conversation_cleanup(app)
        for _ in range(100):
            await asyncio.sleep(0.01)
            current = app.state.conversation_cleanup_task
            if current.done() and not manager.list_active():
                break
        await asyncio.wait_for(app.state.conversation_cleanup_task, 3)
        assert task.cancelled()
        with persistence.connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 0
        assert manager.journal.list_run_files() == []
    asyncio.run(run())


def test_cleanup_stops_conversations_deleted_during_another_stop(tmp_path, monkeypatch):
    from backend.api.routes import run_control

    async def run():
        persistence, chat, manager = _runtime(tmp_path)
        app = _app(persistence, chat, manager)
        conversations = [chat.create_conversation("连续删除") for _ in range(2)]
        tasks = []
        for conversation_id in conversations:
            active = await manager.create_run(conversation_id=conversation_id, kind="direct_response", metadata=CONTEXT)
            tasks.append(app.state.producer_registry.create(
                active.run_id, asyncio.Event().wait(), name="concurrent-deletion",
            ))
        entered, release = asyncio.Event(), asyncio.Event()
        original = run_control.stop_run_tree

        async def delayed_stop(*args, **kwargs):
            if not entered.is_set():
                entered.set()
                await release.wait()
            stopped = await original(*args, **kwargs)
            await manager.finish_run(args[0], RunStatus.CANCELLED)
            return stopped

        monkeypatch.setattr(run_control, "stop_run_tree", delayed_stop)
        chat.delete_conversation(conversations[0])
        schedule_conversation_cleanup(app)
        await asyncio.wait_for(entered.wait(), 3)
        chat.delete_conversation(conversations[1])
        schedule_conversation_cleanup(app)
        release.set()
        try:
            for _ in range(100):
                await asyncio.sleep(0.01)
                if not manager.list_active() and app.state.conversation_cleanup_task.done():
                    break
            assert manager.list_active() == []
            assert all(task.cancelled() for task in tasks)
            assert app.state.conversation_cleanup_task.exception() is None
            with persistence.connect() as conn:
                assert conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 0
        finally:
            await app.state.producer_registry.close(timeout=1)
    asyncio.run(run())


def test_cleanup_waits_for_producer_tail_after_terminal_commit(tmp_path):
    async def run():
        persistence, chat, manager = _runtime(tmp_path)
        conversation_id = chat.create_conversation("终态后的生产者收尾")
        active = await manager.create_run(conversation_id=conversation_id, kind="direct_response", metadata=CONTEXT)
        app = _app(persistence, chat, manager)
        terminal, release = asyncio.Event(), asyncio.Event()

        async def produce():
            await manager.finish_run(active.run_id, RunStatus.CANCELLED)
            terminal.set()
            await release.wait()

        producer = app.state.producer_registry.create(active.run_id, produce(), name="producer-tail")
        await terminal.wait()
        chat.delete_conversation(conversation_id)
        schedule_conversation_cleanup(app)
        try:
            await asyncio.sleep(0.02)
            assert not app.state.conversation_cleanup_task.done()
            with persistence.connect() as conn:
                assert conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 1
        finally:
            release.set()
        await producer
        await asyncio.wait_for(app.state.conversation_cleanup_task, 3)
        with persistence.connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 0
    asyncio.run(run())


def test_cancelled_cleanup_keeps_admission_until_disk_batch_finishes(tmp_path, monkeypatch):
    async def run():
        persistence, chat, manager = _runtime(tmp_path)
        conversation_id = chat.create_conversation("取消清理")
        app = _app(persistence, chat, manager)
        chat.delete_conversation(conversation_id)
        entered, release = threading.Event(), threading.Event()
        original = persistence.purge_deleted_conversation_batch

        def held_batch(*, batch_size):
            entered.set()
            assert release.wait(3)
            return original(batch_size=batch_size)

        monkeypatch.setattr(persistence, "purge_deleted_conversation_batch", held_batch)
        schedule_conversation_cleanup(app)
        assert await asyncio.to_thread(entered.wait, 3)
        worker = app.state.conversation_cleanup_task
        worker.cancel()

        async def enter_admission():
            async with app.state.mutation_admission.admit():
                return True

        waiter = asyncio.create_task(enter_admission())
        try:
            await asyncio.sleep(0.02)
            assert not worker.done()
            assert not waiter.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await worker
        assert await waiter
    asyncio.run(run())


def test_deleted_conversation_rejects_pending_tool_approval(tmp_path):
    persistence, chat, manager = _runtime(tmp_path)
    conversation_id = chat.create_conversation("迟到的批准")
    app = _app(persistence, chat, manager)
    app.state.approval_manager = SimpleNamespace()
    chat.delete_conversation(conversation_id)
    response = TestClient(app).post("/api/v1/tool-approvals/tool-calls/tool/decide", json={
        "conversation_id": conversation_id, "node_id": "node", "decision": "approve",
    })
    assert response.status_code == 404


def test_explicit_upgrade_preserves_history_and_backfills_references(tmp_path):
    persistence, chat, manager = _runtime(tmp_path)
    conversation_id, _, run_id = asyncio.run(_completed(chat, manager, "升级保留正文" * 6000))
    with persistence.connect() as conn:
        expected = [tuple(row) for row in conn.execute("SELECT * FROM run_blob_refs")]
        conn.execute("DROP TABLE run_blob_refs")
        conn.execute("DROP INDEX idx_conversations_deleted")
        conn.execute("ALTER TABLE conversations DROP COLUMN deleted_at")
        conn.execute("PRAGMA user_version = 5")
    with pytest.raises(RuntimeError, match="不会自动迁移或删除"):
        persistence.initialize()
    backup = persistence.upgrade()
    persistence.initialize()
    with sqlite3.connect(backup) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
        assert conn.execute("SELECT COUNT(*) FROM run_records").fetchone()[0] == 4
    with persistence.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
        assert [tuple(row) for row in conn.execute("SELECT * FROM run_blob_refs")] == expected
        assert conn.execute("SELECT deleted_at FROM conversations WHERE id = ?", (conversation_id,)).fetchone()[0] is None
    assert manager.repository.get_run(run_id)["status"] == "completed"


def test_upgrade_failure_rolls_back_schema_and_keeps_backup(tmp_path):
    persistence, chat, manager = _runtime(tmp_path)
    _, _, run_id = asyncio.run(_completed(chat, manager))
    with persistence.connect() as conn:
        conn.execute("DROP TABLE run_blob_refs")
        conn.execute("DROP INDEX idx_conversations_deleted")
        conn.execute("ALTER TABLE conversations DROP COLUMN deleted_at")
        conn.execute("UPDATE run_records SET payload_json = 'invalid' WHERE run_id = ? AND record_index = 0", (run_id,))
        conn.execute("PRAGMA user_version = 5")
    with pytest.raises(json.JSONDecodeError):
        persistence.upgrade()
    with sqlite3.connect(persistence.db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
        assert "deleted_at" not in {row[1] for row in conn.execute("PRAGMA table_info(conversations)")}
        assert conn.execute("SELECT COUNT(*) FROM run_records").fetchone()[0] == 4
    assert len(list(persistence.backup_dir.glob("schema-5-*.sqlite"))) == 1


@pytest.mark.parametrize("busy", ["producer", "journal", "cleanup"])
def test_storage_compact_respects_cleanup_quiescence(tmp_path, busy):
    async def run():
        persistence, chat, manager = _runtime(tmp_path)
        app = _app(persistence, chat, manager)
        app.state.request_shutdown = lambda: None
        producer = SimpleNamespace(pending_producers=lambda: (object(),) if busy == "producer" else ())
        manager.journal = SimpleNamespace(list_run_files=lambda: ["pending.jsonl"] if busy == "journal" else [])
        if busy == "cleanup":
            app.state.conversation_cleanup_task = SimpleNamespace(done=lambda: False)
        with pytest.raises(ApiError) as error:
            await storage_compact(SimpleNamespace(app=app), None, persistence, manager, producer)
        assert error.value.status_code == 409
        assert app.state.mutation_admission.open
    asyncio.run(run())


def test_deleted_conversation_cannot_be_revived_by_stale_save(tmp_path):
    persistence, chat, _manager = _runtime(tmp_path)
    conversation_id = chat.create_conversation("原始标题")
    chat.delete_conversation(conversation_id)
    assert not chat.update_conversation(conversation_id, title="迟到的更新")
    with pytest.raises(KeyError):
        chat.ensure_conversation(conversation_id, title="迟到的保存")
    assert chat.list_conversations() == []
    with persistence.connect() as conn:
        assert conn.execute("SELECT title FROM conversations WHERE id = ?", (conversation_id,)).fetchone()[0] == "原始标题"
