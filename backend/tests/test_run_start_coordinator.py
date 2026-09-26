from __future__ import annotations

import asyncio

import pytest

from backend.core.runs import (
    ProducerRegistry,
    RunIdempotency,
    RunIdempotencyConflictError,
    RunJournal,
    RunKind,
    RunManager,
    RunStartCoordinator,
    RunStartReservationError,
    RunStartSchedulingError,
    RunStartSpec,
    RunStatus,
    SubagentConcurrencyLimitError,
    canonical_run_record,
)
from backend.core.runs.events import canonical_run_opened
from backend.core.runs.repository import MemoryRunRepository


def _spec(
    key: str = "message-key",
    fingerprint: str = "fingerprint-a",
    *,
    request_id: str = "request-tree",
) -> RunStartSpec:
    return RunStartSpec(
        conversation_id="conv-1",
        kind=RunKind.CHAT,
        anchor_node_id="node-1",
        summary="hello",
        idempotency=RunIdempotency(key, fingerprint),
        request_id=request_id,
        metadata={
            "provider_id": "provider",
            "model_id": "model",
            "permission_mode": "default",
            "task_context_mode": "attached",
        },
    )


def _runtime() -> tuple[RunManager, ProducerRegistry, RunStartCoordinator]:
    manager = RunManager(repository=MemoryRunRepository())
    registry = ProducerRegistry(manager)
    return manager, registry, RunStartCoordinator(manager, registry)


def test_provider_subagent_limit_is_atomic_and_released_on_finish():
    async def case():
        manager = RunManager(repository=MemoryRunRepository())
        manager.subagent_concurrency_limits = {"provider": 1, "other": 1}

        async def start(kind: RunKind, provider_id: str):
            return await manager.create_run(
                conversation_id="conv-1",
                kind=kind,
                summary="worker",
                metadata={
                    "agent_name": "worker",
                    "provider_id": provider_id,
                    "model_id": "model",
                    "permission_mode": "default",
                    "task_context_mode": "detached",
                },
            )

        attempts = await asyncio.gather(
            start(RunKind.SUBAGENT, "provider"),
            start(RunKind.WORKFLOW_STEP, "provider"),
            return_exceptions=True,
        )
        assert any(not isinstance(item, BaseException) for item in attempts), attempts
        accepted = next(item for item in attempts if not isinstance(item, BaseException))
        rejected = next(item for item in attempts if isinstance(item, BaseException))
        assert isinstance(rejected, SubagentConcurrencyLimitError)
        assert (rejected.provider_id, rejected.limit) == ("provider", 1)
        assert len(manager.list_active()) == 1

        other = await start(RunKind.SUBAGENT, "other")
        assert len(manager.list_active()) == 2
        await manager.finish_run(accepted.run_id, RunStatus.FAILED, "test")
        resumed = await start(RunKind.SUBAGENT, "provider")
        assert resumed.run_id != accepted.run_id
        await manager.finish_run(other.run_id, RunStatus.FAILED, "test")
        await manager.finish_run(resumed.run_id, RunStatus.FAILED, "test")
        await manager.close()

    asyncio.run(case())


async def _close(
    manager: RunManager,
    registry: ProducerRegistry,
    coordinator: RunStartCoordinator,
) -> None:
    await coordinator.close()
    await registry.close()
    await manager.close()


async def _complete(manager: RunManager, run_id: str) -> None:
    await manager.append_event(run_id, canonical_run_record(
        "message_committed",
        {
            "message_id": f"assistant-{run_id}",
            "role": "assistant",
            "content": manager.stored_text("done"),
            "audience": "both",
            "round_index": 0,
            "created_at": 1.0,
        },
    ))
    await manager.finish_run(run_id, RunStatus.COMPLETED)


def test_concurrent_same_key_runs_one_bootstrap_and_returns_canonical_run():
    async def scenario() -> None:
        manager, registry, coordinator = _runtime()
        bootstrap_entered = asyncio.Event()
        release_bootstrap = asyncio.Event()
        release_producer = asyncio.Event()
        bootstrap_calls = 0

        async def bootstrap(record):
            nonlocal bootstrap_calls
            bootstrap_calls += 1
            bootstrap_entered.set()
            await release_bootstrap.wait()

            async def producer() -> None:
                await release_producer.wait()
                await _complete(manager, record.run_id)

            return asyncio.create_task(producer())

        first = asyncio.create_task(coordinator.start(_spec(), bootstrap))
        await bootstrap_entered.wait()
        second = asyncio.create_task(
            coordinator.start(_spec(request_id="retry-tree"), bootstrap)
        )
        await asyncio.sleep(0)
        assert not second.done()

        release_bootstrap.set()
        first_result, second_result = await asyncio.gather(first, second)

        assert first_result.run.run_id == second_result.run.run_id
        assert sorted([first_result.created, second_result.created]) == [False, True]
        assert bootstrap_calls == 1
        assert registry.task_for(first_result.run.run_id) is not None

        release_producer.set()
        await registry.task_for(first_result.run.run_id)
        assert manager.get_run(first_result.run.run_id)["status"] == "completed"
        await _close(manager, registry, coordinator)

    asyncio.run(scenario())


def test_created_start_returns_run_mutations_committed_by_bootstrap():
    async def scenario() -> None:
        manager, registry, coordinator = _runtime()
        release_producer = asyncio.Event()

        async def bootstrap(record):
            await manager.bind_anchor_node(record.run_id, "node-fork")

            async def producer() -> None:
                await release_producer.wait()
                await _complete(manager, record.run_id)

            return asyncio.create_task(producer())

        result = await coordinator.start(_spec(), bootstrap)

        assert result.created is True
        assert result.run.anchor_node_id == "node-fork"

        release_producer.set()
        await registry.task_for(result.run.run_id)
        await _close(manager, registry, coordinator)

    asyncio.run(scenario())


def test_same_key_different_fingerprint_returns_conflict_with_winner_run():
    async def scenario() -> None:
        manager, registry, coordinator = _runtime()
        bootstrap_entered = asyncio.Event()
        release_bootstrap = asyncio.Event()
        release_producer = asyncio.Event()

        async def bootstrap(record):
            bootstrap_entered.set()
            await release_bootstrap.wait()

            async def producer() -> None:
                await release_producer.wait()
                await _complete(manager, record.run_id)

            return asyncio.create_task(producer())

        winner = asyncio.create_task(coordinator.start(_spec(), bootstrap))
        await bootstrap_entered.wait()
        conflicting = asyncio.create_task(
            coordinator.start(_spec(fingerprint="fingerprint-b"), bootstrap)
        )
        release_bootstrap.set()
        winner_result = await winner

        with pytest.raises(RunIdempotencyConflictError) as exc_info:
            await conflicting
        assert exc_info.value.existing_run_id == winner_result.run.run_id

        release_producer.set()
        await registry.task_for(winner_result.run.run_id)
        await _close(manager, registry, coordinator)

    asyncio.run(scenario())


def test_http_request_cancellation_does_not_cancel_accepted_bootstrap():
    async def scenario() -> None:
        manager, registry, coordinator = _runtime()
        bootstrap_entered = asyncio.Event()
        release_bootstrap = asyncio.Event()
        release_producer = asyncio.Event()
        bootstrap_calls = 0

        async def bootstrap(record):
            nonlocal bootstrap_calls
            bootstrap_calls += 1
            bootstrap_entered.set()
            await release_bootstrap.wait()

            async def producer() -> None:
                await release_producer.wait()
                await _complete(manager, record.run_id)

            return asyncio.create_task(producer())

        request = asyncio.create_task(coordinator.start(_spec(), bootstrap))
        await bootstrap_entered.wait()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request

        release_bootstrap.set()
        replay = await coordinator.replay_existing(_spec().idempotency)
        assert replay is not None
        assert replay.created is False
        assert bootstrap_calls == 1
        assert registry.task_for(replay.run.run_id) is not None

        release_producer.set()
        await registry.task_for(replay.run.run_id)
        await _close(manager, registry, coordinator)

    asyncio.run(scenario())


def test_bootstrap_failure_terminalizes_same_run_and_never_retries_side_effect():
    async def scenario() -> None:
        manager, registry, coordinator = _runtime()
        calls = 0

        async def bootstrap(_record):
            nonlocal calls
            calls += 1
            raise RuntimeError("schedule failed")

        with pytest.raises(RunStartSchedulingError) as exc_info:
            await coordinator.start(_spec(), bootstrap)

        run_id = exc_info.value.run_id
        assert manager.get_run(run_id)["status"] == "interrupted"
        replay = await coordinator.start(
            _spec(request_id="retry-tree"),
            bootstrap,
        )
        assert replay.created is False
        assert replay.run.run_id == run_id
        assert replay.run.status is RunStatus.INTERRUPTED
        assert calls == 1
        assert registry.task_for(run_id) is None
        await _close(manager, registry, coordinator)

    asyncio.run(scenario())


def test_replay_retries_terminalization_that_failed_after_bootstrap():
    class FailFirstFinishRepository(MemoryRunRepository):
        def __init__(self) -> None:
            super().__init__()
            self.fail_run_id: str | None = None
            self.failed = False

        def commit_records(self, run_id, rows):
            if run_id == self.fail_run_id and not self.failed:
                self.failed = True
                raise OSError("terminal persistence unavailable")
            return super().commit_records(run_id, rows)

    async def scenario() -> None:
        repository = FailFirstFinishRepository()
        manager = RunManager(repository=repository)
        registry = ProducerRegistry(manager)
        coordinator = RunStartCoordinator(manager, registry)
        calls = 0

        async def bootstrap(record):
            nonlocal calls
            calls += 1
            repository.fail_run_id = record.run_id
            raise RuntimeError("schedule failed")

        with pytest.raises(RunStartSchedulingError) as exc_info:
            await coordinator.start(_spec(), bootstrap)

        replay = await coordinator.start(
            _spec(request_id="retry-tree"),
            bootstrap,
        )
        assert replay.run.run_id == exc_info.value.run_id
        assert replay.run.status is RunStatus.INTERRUPTED
        assert replay.created is False
        assert calls == 1
        assert await coordinator.close() == ()
        assert await registry.close() == ()
        await manager.close()

    asyncio.run(scenario())


def test_close_reports_bootstrap_terminalization_failure_after_request_is_gone():
    class FailingFinishRepository(MemoryRunRepository):
        def __init__(self) -> None:
            super().__init__()
            self.fail_run_id: str | None = None

        def commit_records(self, run_id, rows):
            if run_id == self.fail_run_id:
                raise OSError("terminal persistence unavailable")
            return super().commit_records(run_id, rows)

    async def scenario() -> None:
        repository = FailingFinishRepository()
        manager = RunManager(repository=repository)
        registry = ProducerRegistry(manager)
        coordinator = RunStartCoordinator(manager, registry)
        calls = 0

        async def bootstrap(record):
            nonlocal calls
            calls += 1
            repository.fail_run_id = record.run_id
            raise RuntimeError("schedule failed")

        with pytest.raises(RunStartSchedulingError) as exc_info:
            await coordinator.start(_spec(), bootstrap)
        await asyncio.sleep(0)
        run_id = exc_info.value.run_id
        assert coordinator._request_tasks == {}

        with pytest.raises(RunStartSchedulingError):
            await coordinator.start(_spec(request_id="retry-tree"), bootstrap)
        assert calls == 1
        assert await coordinator.close(timeout=0.2) == (run_id,)
        assert repository.get_run(run_id)["committed_at"] is None
        repository.fail_run_id = None
        terminal = manager.journal.read_rows("conv-1", run_id)[-1][2]
        await manager.finish_run(
            run_id,
            terminal["status"],
            terminal.get("error"),
        )
        assert await registry.close() == ()
        await manager.close()

    asyncio.run(scenario())


def test_reservation_failure_has_no_canonical_run_or_bootstrap(monkeypatch):
    async def scenario() -> None:
        manager, registry, coordinator = _runtime()
        bootstrap_calls = 0

        async def fail_reservation(**_kwargs):
            raise OSError("database unavailable")

        async def bootstrap(_record):
            nonlocal bootstrap_calls
            bootstrap_calls += 1
            raise AssertionError("bootstrap must not run")

        monkeypatch.setattr(manager, "reserve_or_get_run", fail_reservation)
        with pytest.raises(RunStartReservationError):
            await coordinator.start(_spec(), bootstrap)

        assert bootstrap_calls == 0
        assert manager.list_runs() == []
        await _close(manager, registry, coordinator)

    asyncio.run(scenario())


def test_close_cancels_bootstrap_and_terminalizes_reserved_run():
    async def scenario() -> None:
        manager, registry, coordinator = _runtime()
        bootstrap_entered = asyncio.Event()
        never_release = asyncio.Event()

        async def bootstrap(_record):
            bootstrap_entered.set()
            await never_release.wait()
            raise AssertionError("unreachable")

        start = asyncio.create_task(coordinator.start(_spec(), bootstrap))
        await bootstrap_entered.wait()
        unresolved = await coordinator.close(timeout=1)
        await asyncio.gather(start, return_exceptions=True)

        runs = manager.list_runs()
        assert unresolved == ()
        assert len(runs) == 1
        assert runs[0]["status"] == "interrupted"
        assert registry.task_for(runs[0]["run_id"]) is None
        await registry.close()
        await manager.close()

    asyncio.run(scenario())


def test_reservation_creates_header_before_bootstrap():
    async def scenario() -> None:
        manager, registry, coordinator = _runtime()
        release = asyncio.Event()

        async def bootstrap(record):
            path = manager.journal.path_for(record.conversation_id, record.run_id)
            assert path.exists()
            assert manager.read_events(record.run_id, 0) == []

            async def producer():
                await release.wait()
                await _complete(manager, record.run_id)

            return asyncio.create_task(producer())

        result = await coordinator.start(_spec(), bootstrap)
        assert result.created is True
        release.set()
        await registry.task_for(result.run.run_id)
        await _close(manager, registry, coordinator)

    asyncio.run(scenario())


def test_repository_loser_load_failure_does_not_interrupt_running_winner(tmp_path):
    class RacingRepository(MemoryRunRepository):
        def __init__(self):
            super().__init__()
            self.hide_lookup_once = True

        def get_run_by_idempotency_key(self, idempotency_key):
            if self.hide_lookup_once:
                self.hide_lookup_once = False
                return None
            return super().get_run_by_idempotency_key(idempotency_key)

    async def scenario() -> None:
        repository = RacingRepository()
        journal = RunJournal(tmp_path / "conversations")
        manager = RunManager(repository=repository, journal=journal)
        run_id = "winner"
        opened = canonical_run_opened({
            "kind": RunKind.CHAT.value,
            "created_at": 1.0,
            "summary": "hello",
            "anchor_node_id": "node-1",
            "idempotency_key": "message-key",
            "request_fingerprint": "fingerprint-a",
            "metadata": _spec().metadata,
        })
        journal.create_journal("conv-1", run_id, [opened])
        opened_payload = {key: value for key, value in opened.items() if key != "record_type"}
        winner, created = repository.create_or_get_run(
            "conv-1",
            run_id=run_id,
            journal_key=journal.journal_key("conv-1", run_id),
            opened=opened_payload,
        )
        assert created is True
        original_read = journal.read_records
        fail_read_once = True

        def read_records(conversation_id, current_run_id):
            nonlocal fail_read_once
            if fail_read_once:
                fail_read_once = False
                raise OSError("transient replay failure")
            return original_read(conversation_id, current_run_id)

        journal.read_records = read_records
        registry = ProducerRegistry.for_run_manager(manager)
        coordinator = RunStartCoordinator(manager, registry)
        bootstrap_calls = 0

        async def bootstrap(_record):
            nonlocal bootstrap_calls
            bootstrap_calls += 1
            raise AssertionError("repository loser must not bootstrap")

        with pytest.raises(RunStartReservationError):
            await coordinator.start(_spec(), bootstrap)

        assert bootstrap_calls == 0
        assert repository.get_run(run_id)["committed_at"] is None
        assert manager.get_run(run_id)["status"] == "running"
        await manager.finish_run(run_id, RunStatus.INTERRUPTED)
        assert await coordinator.close() == ()
        assert await registry.close() == ()
        await manager.close()

    asyncio.run(scenario())
