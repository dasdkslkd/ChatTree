import asyncio

import pytest

from backend.core.runs import (
    RunKind,
    RunManager,
    RunStatus,
    RunWriterConflictError,
    canonical_run_event,
)
from backend.core.runs.journal import RunJournal


def _workflow_metadata():
    return {"script": "export default () => null", "args": {}, "budget": {}}


def _subagent_metadata():
    return {
        "delegated_task": "test",
        "agent_name": "implementer",
        "context_mode": "fresh",
        "task_context_mode": "detached",
        "delivery_policy": "notify",
        "permission_mode": "default",
    }


def test_run_manager_allows_multiple_runs_and_replays_events(tmp_path):
    async def run():
        manager = RunManager(RunJournal(tmp_path))
        first = await manager.create_run(conversation_id="conv", kind=RunKind.CHAT, target_node_id="node-a")
        second = await manager.create_run(conversation_id="conv", kind=RunKind.CHAT, target_node_id="node-b")

        await manager.append_event(first.run_id, canonical_run_event("process_content_delta", {"text": "hello"}))
        await manager.append_event(first.run_id, canonical_run_event("process_content_delta", {"text": " world"}))

        active = manager.list_active("conv")
        assert {item["run_id"] for item in active} == {first.run_id, second.run_id}

        sub = manager.subscribe(first.run_id, 0)
        event = await asyncio.wait_for(anext(sub), timeout=1)
        assert event["text"] == "hello"
        await sub.aclose()

        await manager.finish_run(first.run_id, RunStatus.COMPLETED)
        assert {item["run_id"] for item in manager.list_active("conv")} == {second.run_id}
        assert manager.journal.read_events("conv", first.run_id) == []

    asyncio.run(run())


def test_run_manager_subscribe_does_not_recover_finished_run_history(tmp_path):
    async def run():
        manager = RunManager(RunJournal(tmp_path))
        record = await manager.create_run(
            conversation_id="conv",
            kind=RunKind.CHAT,
            target_node_id="node-a",
        )
        await manager.append_event(
            record.run_id,
            canonical_run_event("process_content_delta", {"text": "historical"}),
        )
        await manager.finish_run(record.run_id, RunStatus.COMPLETED)

        events = []
        async for event in manager.subscribe(record.run_id, 0):
            events.append(event)

        assert events == []

    asyncio.run(run())


def test_wait_for_terminal_result_reads_finished_timeline_snapshot(tmp_path):
    async def run():
        manager = RunManager(RunJournal(tmp_path))
        record = await manager.create_run(
            conversation_id="conv",
            kind=RunKind.WORKFLOW,
            target_node_id="node-a",
            metadata=_workflow_metadata(),
        )
        await manager.append_event(
            record.run_id,
            canonical_run_event("run_result", {
                "content": "done",
                "data": {"ok": True},
            }),
        )
        await manager.finish_run(record.run_id, RunStatus.COMPLETED)

        result = await manager.wait_for_terminal_result(
            record.run_id,
            timeout=1,
        )

        assert result["status"] == "completed"
        assert result["content"] == "done"
        assert result["result"] == {"ok": True}
        assert set(result) == {"status", "content", "result"}

    asyncio.run(run())


def test_run_manager_rejects_two_writers_for_same_target(tmp_path):
    async def run():
        manager = RunManager(RunJournal(tmp_path))
        await manager.create_run(conversation_id="conv", kind=RunKind.CHAT, target_node_id="node-a")
        with pytest.raises(RunWriterConflictError):
            await manager.create_run(conversation_id="conv", kind=RunKind.CHAT, target_node_id="node-a")

    asyncio.run(run())


def test_run_journal_stores_events_under_conversation_runs_dir(tmp_path):
    async def run():
        manager = RunManager(RunJournal(tmp_path))
        record = await manager.create_run(
            conversation_id="conv",
            kind=RunKind.WORKFLOW,
            metadata=_workflow_metadata(),
        )
        await manager.append_event(
            record.run_id,
            canonical_run_event("run_result", {"data": None}),
        )

        new_path = tmp_path / "conv" / "runs" / f"{record.run_id}.jsonl"
        old_path = tmp_path / "conv" / f"{record.run_id}.jsonl"
        assert new_path.exists()
        assert not old_path.exists()

        payloads = [event["payload"] for event in manager.journal.read_events("conv", record.run_id)]
        assert payloads[-1]["event_type"] == "run_result"

    asyncio.run(run())


def test_run_journal_rejects_conflicting_terminal_retry(tmp_path):
    journal = RunJournal(tmp_path)
    journal.create_journal("conv", "run-terminal", {
        "v": 2,
        "kind": "subagent",
        "created_at": 1.0,
        "summary": "test",
        "context": {
            "task": "test",
            "agent_name": "implementer",
            "context_mode": "fresh",
            "task_context_mode": "detached",
            "delivery_policy": "notify",
            "permission_mode": "default",
        },
    })
    terminal = {
        "event_index": 0,
        "event_type": "run_finished",
        "status": "completed",
        "finished_at": 1.0,
    }
    journal.append_terminal_event("conv", "run-terminal", terminal)
    journal.append_terminal_event(
        "conv",
        "run-terminal",
        dict(terminal),
    )

    conflicting = {
        **terminal,
        "status": "failed",
    }
    with pytest.raises(ValueError, match="conflicting terminal"):
        journal.append_terminal_event("conv", "run-terminal", conflicting)

    assert len(journal.read_events("conv", "run-terminal")) == 1


def test_run_manager_wait_for_terminal_result_returns_reduced_terminal_state(tmp_path):
    async def run():
        manager = RunManager(RunJournal(tmp_path))
        record = await manager.create_run(
            conversation_id="conv",
            kind=RunKind.SUBAGENT,
            metadata=_subagent_metadata(),
        )

        async def produce_result():
            await asyncio.sleep(0.01)
            await manager.append_event(
                record.run_id,
                canonical_run_event("process_content_delta", {"text": "OK"}),
            )
            await manager.finish_run(record.run_id, RunStatus.COMPLETED)

        task = asyncio.create_task(produce_result())
        result = await manager.wait_for_terminal_result(
            record.run_id,
            timeout=1,
        )
        await task

        assert result["status"] == RunStatus.COMPLETED.value
        assert result["content"] == "OK"
        assert set(result) == {"status", "content"}

    asyncio.run(run())


def test_run_manager_subscriber_registered_before_waiting_receives_terminal_event(tmp_path):
    async def run():
        manager = RunManager(RunJournal(tmp_path))
        record = await manager.create_run(conversation_id="conv", kind=RunKind.CHAT)
        from_event = manager.get_run(record.run_id)["event_count"]
        subscription = manager.subscribe(record.run_id, from_event)
        next_event = asyncio.create_task(anext(subscription))

        await asyncio.sleep(0)
        await manager.finish_run(record.run_id, RunStatus.COMPLETED)
        payload = await asyncio.wait_for(next_event, timeout=1)
        await subscription.aclose()

        assert payload["event_type"] == "run_finished"
        assert payload["status"] == RunStatus.COMPLETED.value

    asyncio.run(run())


def test_run_journal_ignores_legacy_data_runs_layout(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    legacy_root = tmp_path / "data" / "runs"
    path = legacy_root / "conv" / "run_legacy.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        '{"run_id":"run_legacy","event_index":0,"payload":{"type":"run_finished","status":"completed"}}\n',
        encoding="utf-8",
    )

    journal = RunJournal()

    events = journal.read_events("conv", "run_legacy")

    assert events == []
