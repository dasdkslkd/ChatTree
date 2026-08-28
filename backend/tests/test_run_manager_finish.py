from __future__ import annotations

import asyncio

import pytest

from backend.core.runs import RunKind, RunManager, RunStatus
from backend.core.runs.repository import MemoryRunRepository
from backend.core.tasks import TaskLifecycleStatus, TaskOutcome


def _command_metadata():
    return {
        "command": "echo test",
        "cwd": ".",
        "shell": "powershell",
    }


def test_all_run_kinds_finish_with_one_terminal_event_and_no_result_copy():
    contexts = {
        RunKind.CHAT: {},
        RunKind.SIDE_QUESTION: {},
        RunKind.DIRECT_RESPONSE: {},
        RunKind.SUBAGENT: {
            "delegated_task": "test",
            "agent_name": "implementer",
            "context_mode": "fresh",
            "task_context_mode": "detached",
            "delivery_policy": "notify",
            "permission_mode": "default",
        },
        RunKind.WORKFLOW_STEP: {
            "delegated_task": "test",
            "agent_name": "workflow-worker",
            "context_mode": "fresh",
            "task_context_mode": "detached",
            "delivery_policy": "silent",
            "permission_mode": "default",
        },
        RunKind.COMMAND: _command_metadata(),
        RunKind.WORKFLOW: {
            "script": "export default () => null",
            "args": {},
            "budget": {},
        },
    }

    async def scenario():
        repository = MemoryRunRepository()
        manager = RunManager(repository=repository)
        for kind, metadata in contexts.items():
            run = await manager.create_run(
                conversation_id=f"conv-{kind.value}",
                kind=kind,
                metadata=metadata,
            )
            if kind == RunKind.COMMAND:
                await manager.append_event(run.run_id, {
                    "event_type": "command_started",
                    "pid": 1234,
                })
                await manager.append_event(run.run_id, {
                    "event_type": "run_result",
                    "data": {"exit_code": 0, "duration_seconds": 0.1},
                })
            elif kind == RunKind.WORKFLOW:
                await manager.append_event(run.run_id, {
                    "event_type": "run_result",
                    "data": {"ok": True},
                })
            await manager.finish_run(run.run_id, RunStatus.COMPLETED)
            events = repository.read_events(run.run_id, 0)
            assert len(events) == 1
            assert events[0]["payload"]["event_type"] == "run_finished"
            assert "terminal_result" not in events[0]["payload"]

    asyncio.run(scenario())


def test_run_manager_rejects_legacy_lifecycle_envelopes():
    async def scenario():
        manager = RunManager()
        run = await manager.create_run(conversation_id="conv", kind=RunKind.CHAT)
        with pytest.raises(ValueError, match="requires event_type"):
            await manager.append_event(run.run_id, {"type": "run_stop_requested"})

    asyncio.run(scenario())


def test_run_creation_validates_v2_context_before_repository_write():
    async def scenario():
        repository = MemoryRunRepository()
        manager = RunManager(repository=repository)

        with pytest.raises(ValueError, match="shell"):
            await manager.create_run(
                conversation_id="conv",
                kind=RunKind.COMMAND,
                metadata={"command": "echo test", "cwd": "."},
            )

        assert repository.list_runs() == []
        assert manager.list_runs() == []

    asyncio.run(scenario())


class FlakyFinishRepository:
    manages_task_bindings = False

    def __init__(self, run: dict) -> None:
        self.run = dict(run)
        self.calls = 0

    def finish_run(
        self,
        run_id: str,
        status: str,
        error=None,
        *,
        timeline_snapshot=None,
        terminal_event=None,
        finished_at=None,
    ):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("database write failed")
        revision = int(timeline_snapshot["revision"])
        self.run.update({
            "run_id": run_id,
            "status": status,
            "event_count": revision,
            "finished_at": 20.0,
            "updated_at": 20.0,
            "metadata": {},
        })
        return dict(self.run)

    def read_events(self, run_id: str, from_event: int):
        terminal_index = int(self.run.get("event_count") or 0) - 1
        if self.calls < 2 or from_event > terminal_index:
            return []
        return [{
            "event_index": terminal_index,
            "payload": {
                "event_type": "run_finished",
                "event_index": terminal_index,
                "status": "completed",
                "finished_at": 20.0,
            },
            "created_at": 20.0,
        }]


def test_finish_run_can_retry_after_repository_failure():
    async def scenario():
        manager = RunManager()
        run = await manager.create_run(
            conversation_id="conv-1",
            kind=RunKind.COMMAND,
            metadata=_command_metadata(),
        )
        await manager.append_event(run.run_id, {
            "event_type": "command_started",
            "pid": 1234,
        })
        await manager.append_event(run.run_id, {
            "event_type": "run_result",
            "data": {"exit_code": 0, "duration_seconds": 0.1},
        })
        repository = FlakyFinishRepository(manager.get_run(run.run_id))
        manager.repository = repository

        with pytest.raises(RuntimeError, match="database write failed"):
            await manager.finish_run(run.run_id, RunStatus.COMPLETED)

        assert manager.get_run(run.run_id)["status"] == RunStatus.RUNNING.value
        finished = await manager.finish_run(run.run_id, RunStatus.COMPLETED)
        assert repository.calls == 2
        assert finished.status == RunStatus.COMPLETED

    asyncio.run(scenario())


def test_in_memory_finish_does_not_publish_terminal_before_task_outcome():
    class BlockingTaskService:
        def __init__(self):
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def handle_run_finished(self, run):
            self.entered.set()
            await self.release.wait()
            return TaskOutcome(
                kind="run_finished",
                task_status=TaskLifecycleStatus.COMPLETED,
                step=1,
                step_status="completed",
                run_status="completed",
            )

    async def scenario():
        manager = RunManager()
        task_service = BlockingTaskService()
        manager.task_service = task_service
        run = await manager.create_run(
            conversation_id="conv-1",
            kind=RunKind.COMMAND,
            metadata=_command_metadata(),
        )
        await manager.append_event(run.run_id, {
            "event_type": "command_started",
            "pid": 1234,
        })
        await manager.append_event(run.run_id, {
            "event_type": "run_result",
            "data": {"exit_code": 0, "duration_seconds": 0.1},
        })

        finishing = asyncio.create_task(manager.finish_run(run.run_id, RunStatus.COMPLETED))
        await task_service.entered.wait()

        in_flight = manager.get_run(run.run_id)
        assert in_flight["status"] == RunStatus.RUNNING.value
        assert "task_outcome" not in in_flight["metadata"]

        task_service.release.set()
        await finishing
        finished = manager.get_run(run.run_id)
        assert finished["status"] == RunStatus.COMPLETED.value
        assert finished["metadata"]["task_outcome"]["task_status"] == "completed"

    asyncio.run(scenario())


def test_create_run_cancellation_after_commit_interrupts_same_run():
    async def scenario():
        manager = RunManager()
        creation_committed = asyncio.Event()
        never_release = asyncio.Event()

        class BlockingTaskService:
            async def bind_in_memory_run(self, run_id, binding):
                creation_committed.set()
                await never_release.wait()

            async def handle_run_finished(self, run):
                return None

        manager.task_service = BlockingTaskService()
        creating = asyncio.create_task(
            manager.create_run(
                conversation_id="conv-1",
                kind=RunKind.CHAT,
                task_binding={"step": 1},
            )
        )
        await asyncio.wait_for(creation_committed.wait(), timeout=1)
        committed = manager.list_runs()
        assert len(committed) == 1

        creating.cancel()
        with pytest.raises(asyncio.CancelledError):
            await creating

        run = manager.get_run(committed[0]["run_id"])
        assert run["status"] == "interrupted"
        assert manager.read_events(run["run_id"], 0)[-1]["status"] == "interrupted"
        await manager.close()

    asyncio.run(scenario())


def test_create_run_uses_atomic_created_row_without_post_commit_lookup():
    class NoPostCommitLookupRepository(MemoryRunRepository):
        def __init__(self) -> None:
            super().__init__()
            self.get_run_calls = 0

        def get_run(self, run_id):
            self.get_run_calls += 1
            raise OSError(f"unexpected second lookup for {run_id}")

    async def scenario() -> None:
        repository = NoPostCommitLookupRepository()
        manager = RunManager(repository=repository)

        run = await manager.create_run(
            conversation_id="conv-1",
            kind=RunKind.CHAT,
        )

        assert run.status is RunStatus.RUNNING
        assert repository.get_run_calls == 0
        persisted = MemoryRunRepository.get_run(repository, run.run_id)
        assert persisted is not None
        assert persisted["status"] == "running"
        repository.get_run = lambda run_id: MemoryRunRepository.get_run(
            repository,
            run_id,
        )
        await manager.finish_run(run.run_id, RunStatus.INTERRUPTED)
        await manager.close()

    asyncio.run(scenario())


def test_create_run_hydration_failure_terminalizes_committed_row():
    class FailingHydrationManager(RunManager):
        def _hydrate_record(self, run):
            raise ValueError(f"cannot hydrate {run['run_id']}")

    async def scenario() -> None:
        repository = MemoryRunRepository()
        manager = FailingHydrationManager(repository=repository)

        with pytest.raises(ValueError, match="cannot hydrate"):
            await manager.create_run(
                conversation_id="conv-1",
                kind=RunKind.CHAT,
            )

        persisted = repository.list_runs()
        assert len(persisted) == 1
        assert persisted[0]["status"] == "interrupted"
        events = repository.read_events(persisted[0]["run_id"], 0)
        assert events[-1]["payload"]["status"] == "interrupted"
        await manager.close()

    asyncio.run(scenario())


def test_finish_replaces_live_events_with_terminal_snapshot():
    async def scenario() -> None:
        repository = MemoryRunRepository()
        manager = RunManager(repository=repository)
        run = await manager.create_run(
            conversation_id="conv-1",
            kind=RunKind.CHAT,
        )
        await manager.append_event(
            run.run_id,
            {"event_type": "process_content_delta", "text": "materialized"},
        )

        finished = await manager.finish_run(
            run.run_id,
            RunStatus.COMPLETED,
        )

        assert finished.status is RunStatus.COMPLETED
        assert repository.get_timeline_snapshot(run.run_id)["state"]["answer"] == (
            "materialized"
        )
        events = repository.read_events(run.run_id, 0)
        assert len(events) == 1
        assert events[0]["payload"]["event_type"] == "run_finished"
        await manager.close()

    asyncio.run(scenario())
