from __future__ import annotations

import asyncio
import uuid

import pytest

from backend.core.persistence import ChatRepository, SQLitePersistence, SQLiteRunRepository
from backend.core.persistence.content import INLINE_TEXT_LIMIT
from backend.core.persistence.task_repository import SQLiteTaskRepository
from backend.core.runs import RunKind, RunManager, RunStatus
from backend.core.tasks import (
    ActiveTaskConflictError,
    ActiveTaskService,
    ActiveTaskVersionConflictError,
    TaskContextDisabledError,
    TaskStepStatus,
)


def run(coro):
    return asyncio.run(coro)


def command_metadata():
    return {"command": "echo task", "cwd": ".", "shell": "powershell"}


def subagent_metadata():
    return {
        "delegated_task": "task step",
        "agent_name": "implementer",
        "provider_id": "provider",
        "model_id": "model",
        "context_mode": "fresh",
        "task_context_mode": "attached",
        "delivery_policy": "notify",
        "permission_mode": "default",
    }


def workflow_metadata():
    return {
        "script": "export default () => null",
        "args": {},
        "budget": {},
        "permission_mode": "default",
    }


def sqlite_services(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    chat = ChatRepository(persistence)
    conversation_id = chat.create_conversation(title="Tasks")
    root_id = f"root-{uuid.uuid4().hex}"
    chat.create_node(conversation_id, None, node_id=root_id)
    task_repository = SQLiteTaskRepository(persistence)
    run_repository = SQLiteRunRepository(persistence, task_repository=task_repository)
    task_service = ActiveTaskService(repository=task_repository)
    run_manager = RunManager(repository=run_repository)
    run_manager.task_service = task_service
    task_service.run_manager = run_manager
    return conversation_id, root_id, task_service, run_manager


def test_supervised_tasks_reject_new_bindings_and_old_command_completion_leaves_progress_unchanged(tmp_path):
    async def scenario():
        conversation_id, root_id, service, manager = sqlite_services(tmp_path)
        task = await service.create_task(conversation_id=conversation_id, title="已有绑定的任务", steps=[{"title": "等待监督验收"}])
        binding = await service.prepare_run_binding(conversation_id=conversation_id, step=1, context_mode="attached",
                                                    expected_generation=task.generation_id, expected_revision=task.revision)
        command = await manager.create_run(kind=RunKind.COMMAND, conversation_id=conversation_id, anchor_node_id=root_id,
                                           metadata=command_metadata(), task_binding=binding)
        # 模拟规则更新前已经存在的绑定；切换后只能释放绑定，不能用命令完成代替监督验收。
        with service.repository.persistence.connect() as conn:
            conn.execute("UPDATE conversations SET settings_json = json_set(settings_json, '$.supervised', json('true')) WHERE id = ?", (conversation_id,))
        await manager.append_event(command.run_id, {"event_type": "command_started", "pid": 1234, "started_at": 1.0})
        await manager.append_event(command.run_id, {"event_type": "run_result", "created_at": 2.0,
                                                     "data": {"exit_code": 0, "duration_seconds": 0.1}})
        await manager.finish_run(command.run_id, RunStatus.COMPLETED)
        current = await service.get_active_task(conversation_id)
        assert current.revision == task.revision and current.steps == task.steps and current.current_step == 1
        assert current.active_run_id is None
        assert "task_outcome" not in manager.get_run(command.run_id)["metadata"]
        with pytest.raises(RuntimeError, match="任务状态只能由监督者更新"):
            await manager.create_run(kind=RunKind.COMMAND, conversation_id=conversation_id, anchor_node_id=root_id,
                                     metadata=command_metadata(), task_binding=binding)
        assert len(manager.list_runs(conversation_id)) == 1
    run(scenario())


@pytest.mark.parametrize("persistent", [False, True])
def test_replan_preserves_task_identity_and_evidence_and_rejects_stale_or_bound_changes(tmp_path, persistent):
    async def scenario():
        if persistent:
            conversation_id, root_id, service, manager = sqlite_services(tmp_path)
        else:
            conversation_id, root_id, service, manager = "conversation", "root", ActiveTaskService(), None
        first = await service.create_task(conversation_id=conversation_id, title="分阶段交付", steps=[
            {"title": "定位", "stage": "研究"},
            {"title": "实现", "stage": "实施"},
            {"title": "验证", "stage": "验收"},
        ])
        result = await service.set_step_result(conversation_id=conversation_id, step=1, status="completed", evidence_summary="复现已确认")
        current = result.task
        revised = await service.create_task(
            conversation_id=conversation_id, title="纠偏后的任务", replace_existing=True,
            expected_generation=current.generation_id, expected_revision=current.revision,
            steps=[{"title": "重新定位", "stage": "补充研究", "detail": "原证据不足，回到定位"},
                   {"title": "实现", "stage": "实施"}],
        )
        assert revised.generation_id == first.generation_id and revised.revision == current.revision + 1
        assert revised.current_step == 1
        with pytest.raises(ActiveTaskVersionConflictError):
            await service.create_task(conversation_id=conversation_id, title="过期变更", steps=[{"title": "不应生效"}],
                                      replace_existing=True, expected_generation=current.generation_id, expected_revision=current.revision)
        binding = await service.prepare_run_binding(conversation_id=conversation_id, step=1, context_mode="attached",
                                                    expected_generation=revised.generation_id, expected_revision=revised.revision)
        if persistent:
            bound = await manager.create_run(kind=RunKind.COMMAND, conversation_id=conversation_id, anchor_node_id=root_id,
                                             metadata=command_metadata(), task_binding=binding)
            bound_id = bound.run_id
        else:
            bound_id = "bound-command"
            await service.bind_in_memory_run(bound_id, binding)
        with pytest.raises(ActiveTaskConflictError):
            await service.create_task(conversation_id=conversation_id, title="不应重排", steps=[{"title": "不应覆盖"}],
                                      replace_existing=True, expected_generation=revised.generation_id, expected_revision=revised.revision)
        assert (await service.get_active_task(conversation_id)).title == revised.title
        if persistent:
            await manager.finish_run(bound_id, RunStatus.CANCELLED)
        else:
            await service.handle_run_finished({"run_id": bound_id, "conversation_id": conversation_id, "status": "cancelled"})
        resumed = await service.get_active_task(conversation_id)
        replan = await service.create_task(
            conversation_id=conversation_id, title="继续交付", replace_existing=True,
            expected_generation=resumed.generation_id, expected_revision=resumed.revision,
            steps=[{"title": "定位", "stage": "研究", "status": "completed", "evidence": "补充证据已验证"},
                   {"title": "实现", "stage": "实施"}],
        )
        assert replan.current_step == 2 and replan.steps[0].evidence_summary == "补充证据已验证"
        if persistent:
            reloaded = ActiveTaskService(repository=SQLiteTaskRepository(service.repository.persistence))
            assert (await reloaded.get_active_task(conversation_id)).public_dict() == replan.public_dict()
        final = await service.set_step_result(conversation_id=conversation_id, step=2, status="completed", evidence_summary="实现和验证已完成")
        assert final.completed and final.task_snapshot.steps[1].stage == "实施"
        if persistent:
            with service.repository.persistence.connect() as conn:
                assert conn.execute("SELECT COUNT(*) FROM active_task_step_stages").fetchone()[0] == 0
    run(scenario())


@pytest.mark.parametrize("steps", [
    [{"title": "过深", "steps": [{"title": "子步骤"}]}],
    [{"title": "不允许中间层", "stage": "实施", "substage": "子阶段"}],
])
def test_task_plan_rejects_any_third_level(steps):
    with pytest.raises(ValueError):
        run(ActiveTaskService().create_task(conversation_id="conv", title="阶段计划", steps=steps))


class CancelGenerationRepository:
    def __init__(self) -> None:
        self.expected_generation = None

    def get_active_task(self, conversation_id):
        return {
            "conversation_id": conversation_id,
            "generation_id": "generation-old",
            "revision": 0,
            "title": "Old task",
            "detail": "",
            "steps": [{
                "position": 1,
                "title": "Step",
                "detail": "",
                "status": "pending",
                "evidence_summary": "",
            }],
            "active_run_id": None,
            "active_step": None,
            "execution_state": "idle",
            "created_at": 1,
            "updated_at": 1,
        }

    def cancel_task(self, conversation_id, *, expected_generation, expected_revision):
        self.expected_generation = expected_generation
        return True


async def _conversation_has_one_active_task_and_public_shape_hides_internal_tokens_case():
    service = ActiveTaskService()
    created = await service.create_task(
        conversation_id="conv-1",
        title="Implement feature",
        detail="Keep one shared task",
        steps=[{"title": "Inspect"}, {"title": "Implement"}],
        tool_call_id="call-1",
    )

    current = await service.get_active_task("conv-1")
    replay = await service.create_task(
        conversation_id="conv-1",
        title="Implement feature",
        detail="Keep one shared task",
        steps=[{"title": "Inspect"}, {"title": "Implement"}],
        tool_call_id="call-1",
    )
    with pytest.raises(ActiveTaskConflictError):
        await service.create_task(
            conversation_id="conv-1",
            title="Rejected duplicate",
            steps=[{"title": "Other"}],
            tool_call_id="call-2",
        )

    assert current == created
    assert replay == created
    assert [step.position for step in created.steps] == [1, 2]
    assert created.public_dict() == {
        "title": "Implement feature",
        "detail": "Keep one shared task",
        "status": "pending",
        "execution_state": "idle",
        "active_run_id": None,
        "active_step": None,
        "current_step": 1,
        "steps": [
            {
                "position": 1,
                "title": "Inspect",
                "detail": "",
                "status": "pending",
                "evidence_summary": "",
            },
            {
                "position": 2,
                "title": "Implement",
                "detail": "",
                "status": "pending",
                "evidence_summary": "",
            },
        ],
    }


async def _manual_step_completion_deletes_task_only_after_last_step_case():
    service = ActiveTaskService()
    task = await service.create_task(
        conversation_id="conv-1",
        title="Two steps",
        steps=[{"title": "One"}, {"title": "Two"}],
    )

    first = await service.set_step_result(
        conversation_id="conv-1",
        step=1,
        status=TaskStepStatus.COMPLETED,
        evidence_summary="One done",
        expected_generation=task.generation_id,
    )
    final = await service.set_step_result(
        conversation_id="conv-1",
        step=2,
        status=TaskStepStatus.COMPLETED,
        evidence_summary="Two done",
        expected_generation=task.generation_id,
    )

    assert first.completed is False
    assert first.task is not None
    assert first.task.steps[0].status == TaskStepStatus.COMPLETED
    assert final.completed is True
    assert final.task is None
    assert [step.status for step in final.task_snapshot.steps] == [
        TaskStepStatus.COMPLETED,
        TaskStepStatus.COMPLETED,
    ]
    assert await service.get_active_task("conv-1") is None


async def _cancel_deletes_active_task_and_supersedes_binding_case(tmp_path):
    conversation_id, root_id, service, run_manager = sqlite_services(tmp_path)
    task = await service.create_task(
        conversation_id=conversation_id,
        title="Cancelable",
        steps=[{"title": "Wait"}],
    )
    binding = await service.prepare_run_binding(
        conversation_id=conversation_id,
        step=1,
        context_mode="attached",
        expected_generation=task.generation_id,
        expected_revision=task.revision,
    )
    bound_run = await run_manager.create_run(
        conversation_id=conversation_id,
        kind=RunKind.COMMAND,
        anchor_node_id=root_id,
        summary="long command",
        metadata=command_metadata(),
        task_binding=binding,
    )
    await run_manager.append_event(bound_run.run_id, {
        "event_type": "command_started",
        "pid": 1234,
        "started_at": 1.0,
    })

    cancelled = await service.cancel_task(
        conversation_id=conversation_id,
        reason="No longer needed",
        expected_generation=task.generation_id,
    )
    assert run_manager.get_run(bound_run.run_id)["status"] == RunStatus.STOPPING.value
    replacement = await service.create_task(
        conversation_id=conversation_id,
        title="Replacement",
        steps=[{"title": "Keep replacement"}],
    )
    await run_manager.append_event(bound_run.run_id, {
        "event_type": "run_result",
        "created_at": 2.0,
        "data": {"exit_code": 0, "duration_seconds": 0.1},
    })
    await run_manager.finish_run(bound_run.run_id, RunStatus.COMPLETED)

    assert cancelled is True
    current = await service.get_active_task(conversation_id)
    assert current is not None
    assert current.generation_id == replacement.generation_id
    assert current.steps[0].status == TaskStepStatus.PENDING


async def _detached_context_cannot_bind_a_step_case():
    service = ActiveTaskService()
    task = await service.create_task(
        conversation_id="conv-1",
        title="Attached only",
        steps=[{"title": "Execute"}],
    )

    with pytest.raises(TaskContextDisabledError):
        await service.prepare_run_binding(
            conversation_id="conv-1",
            step=1,
            context_mode="detached",
            expected_generation=task.generation_id,
            expected_revision=task.revision,
        )


async def _in_memory_task_snapshot_reflects_stopping_run_case():
    run_manager = RunManager()
    service = ActiveTaskService(run_manager=run_manager)
    run_manager.task_service = service
    task = await service.create_task(
        conversation_id="conv-1",
        title="Stopping",
        steps=[{"title": "Wait"}],
    )
    binding = await service.prepare_run_binding(
        conversation_id="conv-1",
        step=1,
        context_mode="attached",
        expected_generation=task.generation_id,
        expected_revision=task.revision,
    )
    child = await run_manager.create_run(
        conversation_id="conv-1",
        kind=RunKind.COMMAND,
        metadata=command_metadata(),
        task_binding=binding,
    )

    await run_manager.request_stop(child.run_id)

    current = await service.get_active_task("conv-1")
    snapshot = service.get_active_task_snapshot("conv-1")
    assert current is not None and current.execution_state == "stopping"
    assert snapshot is not None and snapshot.execution_state == "stopping"


async def _stale_generation_cannot_mutate_replacement_task_case():
    service = ActiveTaskService()
    first = await service.create_task(
        conversation_id="conv-1",
        title="First",
        steps=[{"title": "Finish"}],
    )
    await service.cancel_task(
        conversation_id="conv-1",
        reason="Replace it",
        expected_generation=first.generation_id,
    )
    second = await service.create_task(
        conversation_id="conv-1",
        title="Second",
        steps=[{"title": "Keep"}],
    )

    with pytest.raises(ActiveTaskVersionConflictError) as conflict:
        await service.set_step_result(
            conversation_id="conv-1",
            step=1,
            status=TaskStepStatus.COMPLETED,
            evidence_summary="stale",
            expected_generation=first.generation_id,
        )

    assert conflict.value.current_generation_id == second.generation_id
    assert conflict.value.current_revision == second.revision
    assert await service.get_active_task("conv-1") == second


async def _cancel_uses_the_generation_it_read_case():
    repository = CancelGenerationRepository()
    service = ActiveTaskService(repository=repository)

    await service.cancel_task(conversation_id="conv-1", reason="Cancel safely")

    assert repository.expected_generation == "generation-old"


async def _run_binding_rejects_unseen_or_stale_task_versions_case():
    service = ActiveTaskService()
    task = await service.create_task(
        conversation_id="conv-1",
        title="Versioned",
        steps=[{"title": "Run"}],
    )

    with pytest.raises(ActiveTaskConflictError):
        await service.prepare_run_binding(
            conversation_id="conv-1",
            step=1,
            context_mode="attached",
            expected_generation=None,
            expected_revision=None,
        )

    updated = await service.set_step_result(
        conversation_id="conv-1",
        step=1,
        status=TaskStepStatus.BLOCKED,
        evidence_summary="Needs retry",
        expected_generation=task.generation_id,
        expected_revision=task.revision,
    )
    assert updated.task is not None
    with pytest.raises(ActiveTaskVersionConflictError) as conflict:
        await service.prepare_run_binding(
            conversation_id="conv-1",
            step=1,
            context_mode="attached",
            expected_generation=task.generation_id,
            expected_revision=task.revision,
        )

    assert conflict.value.current_generation_id == updated.task.generation_id
    assert conflict.value.current_revision == updated.task.revision


async def _bound_run_completion_is_atomic_and_final_step_deletes_task_case(tmp_path):
    conversation_id, root_id, service, run_manager = sqlite_services(tmp_path)
    task = await service.create_task(
        conversation_id=conversation_id,
        title="Bound task",
        steps=[{"title": "First"}, {"title": "Second"}],
    )
    first_binding = await service.prepare_run_binding(
        conversation_id=conversation_id,
        step=1,
        context_mode="attached",
        expected_generation=task.generation_id,
        expected_revision=task.revision,
    )
    first_run = await run_manager.create_run(
        conversation_id=conversation_id,
        kind=RunKind.SUBAGENT,
        anchor_node_id=root_id,
        summary="first",
        metadata=subagent_metadata(),
        task_binding=first_binding,
    )

    running = await service.get_active_task(conversation_id)
    assert running is not None
    assert running.execution_state == "running"
    assert running.active_run_id == first_run.run_id
    assert running.active_step == 1

    await run_manager.append_event(first_run.run_id, {
        "event_type": "message_committed",
        "message_id": "assistant-first",
        "role": "assistant",
        "content": run_manager.stored_text("完成第一步"),
        "audience": "both",
        "created_at": 2.0,
        "round_index": 0,
    })
    await run_manager.finish_run(first_run.run_id, RunStatus.COMPLETED)
    first_record = run_manager.get_run(first_run.run_id)
    assert first_record["metadata"]["task_outcome"] == {
        "kind": "run_finished",
        "task_status": "active",
        "step": 1,
        "step_status": "completed",
        "run_status": "completed",
        "task_snapshot": {
            "title": "Bound task",
            "steps": [
                {
                    "position": 1,
                    "title": "First",
                    "status": "completed",
                },
                {
                    "position": 2,
                    "title": "Second",
                    "status": "pending",
                },
            ],
        },
    }
    after_first = await service.get_active_task(conversation_id)
    assert after_first is not None
    assert after_first.steps[0].status == TaskStepStatus.COMPLETED
    assert after_first.execution_state == "idle"

    second_binding = await service.prepare_run_binding(
        conversation_id=conversation_id,
        step=2,
        context_mode="attached",
        expected_generation=task.generation_id,
        expected_revision=after_first.revision,
    )
    second_run = await run_manager.create_run(
        conversation_id=conversation_id,
        kind=RunKind.WORKFLOW,
        anchor_node_id=root_id,
        summary="second",
        metadata=workflow_metadata(),
        task_binding=second_binding,
    )
    await run_manager.append_event(second_run.run_id, {
        "event_type": "run_result",
        "created_at": 2.0,
        "data": {"ok": True},
    })
    await run_manager.finish_run(second_run.run_id, RunStatus.COMPLETED)

    assert await service.get_active_task(conversation_id) is None
    second_record = run_manager.get_run(second_run.run_id)
    assert second_record["metadata"]["task_outcome"] == {
        "kind": "run_finished",
        "task_status": "completed",
        "step": 2,
        "step_status": "completed",
        "run_status": "completed",
        "task_snapshot": {
            "title": "Bound task",
            "steps": [
                {
                    "position": 1,
                    "title": "First",
                    "status": "completed",
                },
                {
                    "position": 2,
                    "title": "Second",
                    "status": "completed",
                },
            ],
        },
    }


async def _cancelled_run_releases_binding_without_changing_step_case(tmp_path):
    conversation_id, root_id, service, run_manager = sqlite_services(tmp_path)
    task = await service.create_task(
        conversation_id=conversation_id,
        title="Retryable",
        steps=[{"title": "Long step"}],
    )
    binding = await service.prepare_run_binding(
        conversation_id=conversation_id,
        step=1,
        context_mode="attached",
        expected_generation=task.generation_id,
        expected_revision=task.revision,
    )
    child = await run_manager.create_run(
        conversation_id=conversation_id,
        kind=RunKind.COMMAND,
        anchor_node_id=root_id,
        summary="cancel me",
        metadata=command_metadata(),
        task_binding=binding,
    )
    await run_manager.request_stop(child.run_id)
    stopping = await service.get_active_task(conversation_id)
    assert stopping is not None
    assert stopping.execution_state == "stopping"
    await run_manager.finish_run(child.run_id, RunStatus.CANCELLED)

    current = await service.get_active_task(conversation_id)
    assert current is not None
    assert current.steps[0].status == TaskStepStatus.PENDING
    assert current.execution_state == "idle"
    record = run_manager.get_run(child.run_id)
    assert record["metadata"]["task_outcome"]["step_status"] == "released"
    assert record["metadata"]["task_outcome"]["task_status"] == "active"


async def _failed_run_blocks_step_and_allows_retry_case(tmp_path):
    conversation_id, root_id, service, run_manager = sqlite_services(tmp_path)
    task = await service.create_task(
        conversation_id=conversation_id,
        title="Retry failure",
        steps=[{"title": "Build"}],
    )
    first_binding = await service.prepare_run_binding(
        conversation_id=conversation_id,
        step=1,
        context_mode="attached",
        expected_generation=task.generation_id,
        expected_revision=task.revision,
    )
    failed = await run_manager.create_run(
        conversation_id=conversation_id,
        kind=RunKind.COMMAND,
        anchor_node_id=root_id,
        summary="build",
        metadata=command_metadata(),
        task_binding=first_binding,
    )
    await run_manager.finish_run(failed.run_id, RunStatus.FAILED, "compile failed")

    blocked = await service.get_active_task(conversation_id)
    assert blocked is not None
    assert blocked.status == "blocked"
    assert blocked.steps[0].status == TaskStepStatus.BLOCKED
    record = run_manager.get_run(failed.run_id)
    assert record["metadata"]["task_outcome"]["step_status"] == "blocked"
    assert record["metadata"]["task_outcome"]["task_status"] == "active"

    retry = await service.prepare_run_binding(
        conversation_id=conversation_id,
        step=1,
        context_mode="attached",
        expected_generation=task.generation_id,
        expected_revision=blocked.revision,
    )
    assert retry["step_position"] == 1


async def _startup_interruption_persists_released_task_outcome_case(tmp_path):
    conversation_id, root_id, service, run_manager = sqlite_services(tmp_path)
    task = await service.create_task(
        conversation_id=conversation_id,
        title="Restartable",
        steps=[{"title": "Resume later"}],
    )
    binding = await service.prepare_run_binding(
        conversation_id=conversation_id,
        step=1,
        context_mode="attached",
        expected_generation=task.generation_id,
        expected_revision=task.revision,
    )
    child = await run_manager.create_run(
        conversation_id=conversation_id,
        kind=RunKind.COMMAND,
        anchor_node_id=root_id,
        summary="interrupted command",
        metadata=command_metadata(),
        task_binding=binding,
    )

    interrupted = RunManager.recover_incomplete_runs(
        run_manager.repository,
        run_manager.journal,
    )

    assert child.run_id in interrupted
    record = run_manager.repository.get_run(child.run_id)
    assert record["status"] == "interrupted"
    assert "task_outcome" not in record["metadata"]
    current = await service.get_active_task(conversation_id)
    assert current is not None
    assert current.steps[0].status == TaskStepStatus.PENDING
    assert current.execution_state == "idle"


async def _long_task_content_round_trips_without_locking_case(tmp_path):
    conversation_id, root_id, service, run_manager = sqlite_services(tmp_path)
    long_detail = "d" * (INLINE_TEXT_LIMIT + 1)
    task = await service.create_task(
        conversation_id=conversation_id,
        title="Long content",
        detail=long_detail,
        steps=[{"title": "Long step", "detail": long_detail}],
    )

    assert task.detail == long_detail
    assert task.steps[0].detail == long_detail

    binding = await service.prepare_run_binding(
        conversation_id=conversation_id,
        step=1,
        context_mode="attached",
        expected_generation=task.generation_id,
        expected_revision=task.revision,
    )
    child = await run_manager.create_run(
        conversation_id=conversation_id,
        kind=RunKind.COMMAND,
        anchor_node_id=root_id,
        summary="complete long task",
        metadata=command_metadata(),
        task_binding=binding,
    )
    await run_manager.append_event(child.run_id, {
        "event_type": "command_started",
        "pid": 1234,
        "started_at": 1.0,
    })
    await run_manager.append_event(child.run_id, {
        "event_type": "run_result",
        "created_at": 2.0,
        "data": {"exit_code": 0, "duration_seconds": 0.1},
    })
    await run_manager.finish_run(child.run_id, RunStatus.COMPLETED)

    outcome = run_manager.get_run(child.run_id)["metadata"]["task_outcome"]
    assert outcome["task_snapshot"] == {
        "title": "Long content",
        "steps": [{
            "position": 1,
            "title": "Long step",
            "status": "completed",
        }],
    }


def test_active_task_service_contracts():
    run(_conversation_has_one_active_task_and_public_shape_hides_internal_tokens_case())
    run(_manual_step_completion_deletes_task_only_after_last_step_case())
    run(_detached_context_cannot_bind_a_step_case())
    run(_in_memory_task_snapshot_reflects_stopping_run_case())
    run(_stale_generation_cannot_mutate_replacement_task_case())
    run(_cancel_uses_the_generation_it_read_case())
    run(_run_binding_rejects_unseen_or_stale_task_versions_case())


def test_active_task_sqlite_lifecycle(tmp_path):
    run(_cancel_deletes_active_task_and_supersedes_binding_case(tmp_path / "cancel"))
    run(_bound_run_completion_is_atomic_and_final_step_deletes_task_case(tmp_path / "complete"))
    run(_cancelled_run_releases_binding_without_changing_step_case(tmp_path / "stop"))
    run(_failed_run_blocks_step_and_allows_retry_case(tmp_path / "failed"))
    run(_startup_interruption_persists_released_task_outcome_case(tmp_path / "startup"))
    run(_long_task_content_round_trips_without_locking_case(tmp_path / "long-content"))
