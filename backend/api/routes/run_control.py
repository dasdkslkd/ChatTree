from __future__ import annotations

import logging
import asyncio
from typing import Any, Optional

from backend.core.runs import ProducerRegistry, RunKind, RunManager, RunStatus


logger = logging.getLogger(__name__)


def schedule_conversation_cleanup(app) -> None:
    """复用生产者注册表管理一个清理任务；未完成的删除由数据库标记续接。"""
    current = app.state.conversation_cleanup_task
    if current is None or current.done():
        app.state.conversation_cleanup_task = app.state.producer_registry.create_background(
            _cleanup_deleted_conversations(app), name="conversation-cleanup",
        )


async def _cleanup_deleted_conversations(app) -> None:
    persistence = app.state.persistence
    run_manager = app.state.run_manager
    while app.state.mutation_admission.open:
        # 停止过程会让出事件循环；重新检查期间新增的删除，不能只用启动时的快照。
        to_stop = [
            run for run in run_manager.list_active()
            if run["status"] != RunStatus.STOPPING.value
            and run_manager.repository.is_conversation_deleted(str(run["conversation_id"]))
        ]
        if to_stop:
            for run in to_stop:
                await stop_run_tree(
                    str(run["run_id"]), run_manager=run_manager,
                    chat_manager=app.state.chat_manager,
                    subagent_executor=app.state.subagent_executor,
                    command_executor=app.state.command_executor,
                    workflow_manager=app.state.workflow_manager,
                )
            continue
        async with app.state.mutation_admission.admit():
            # 活动日志的引用尚未入库；保留这些文件，等运行结束或重启恢复后再清理。
            if run_manager.list_active() or run_manager.journal.list_run_files():
                return
            pending = app.state.producer_registry.pending_producers()
            if not pending:
                # 每批释放写入准入锁，让用户请求不必等一大批历史清完。
                batch = asyncio.create_task(asyncio.to_thread(
                    persistence.purge_deleted_conversation_batch, batch_size=1024,
                ))
                try:
                    more = await asyncio.shield(batch)
                except asyncio.CancelledError:
                    # 关闭时必须等当前磁盘操作结束，再释放准入锁和用户目录锁。
                    await batch
                    raise
                if not more:
                    return
        if pending:
            await asyncio.wait(pending)
        else:
            await asyncio.sleep(0)


async def stop_run_tree(
    run_id: str,
    *,
    run_manager: RunManager,
    chat_manager: Any = None,
    subagent_executor: Any = None,
    command_executor: Any = None,
    workflow_manager: Any = None,
    _seen: Optional[set[str]] = None,
) -> list[str]:
    seen = _seen if _seen is not None else set()
    if run_id in seen:
        return []
    seen.add(run_id)

    run = run_manager.get_run(run_id)
    if not run:
        return []

    stopped: list[str] = []
    failures: list[BaseException] = []
    execution = getattr(chat_manager, "conversation_execution", None)
    if execution is not None and run["kind"] == RunKind.CHAT.value:
        for next_run_id in await execution.pause_for_stop(run):
            stopped.extend(await stop_run_tree(
                next_run_id, run_manager=run_manager, chat_manager=chat_manager,
                subagent_executor=subagent_executor, command_executor=command_executor,
                workflow_manager=workflow_manager, _seen=seen,
            ))
    try:
        if await run_manager.request_stop(run_id):
            stopped.append(run_id)
    except BaseException as exc:
        failures.append(exc)

    kind = run.get("kind")
    try:
        if kind == RunKind.CHAT.value and run.get("target_node_id") and chat_manager is not None:
            await chat_manager.stop_stream(str(run["target_node_id"]))
        elif kind == RunKind.SIDE_QUESTION.value and chat_manager is not None:
            await chat_manager.stop_stream(run_id)
        elif kind == RunKind.DIRECT_RESPONSE.value:
            ProducerRegistry.for_run_manager(run_manager).cancel(run_id)
        elif kind in {RunKind.SUBAGENT.value, RunKind.WORKFLOW_STEP.value}:
            if subagent_executor is not None and hasattr(subagent_executor, "stop"):
                await subagent_executor.stop(run_id)
        elif kind == RunKind.COMMAND.value:
            if command_executor is not None and hasattr(command_executor, "stop"):
                await command_executor.stop(run_id)
        elif kind == RunKind.WORKFLOW.value:
            if workflow_manager is not None and hasattr(workflow_manager, "stop"):
                await workflow_manager.stop(run_id)
    except BaseException as exc:
        failures.append(exc)

    try:
        children = run_manager.list_active_cancellation_children(
            cancellation_parent_run_id=run_id,
            conversation_id=str(run.get("conversation_id") or ""),
        )
        supervision = getattr(execution, "supervision", None)
        if kind == RunKind.CHAT.value and supervision and supervision.role(str(run["conversation_id"])) == "executor":
            children = list({child["run_id"]: child for child in [
                *children,
                *(item for item in run_manager.list_active(str(run["conversation_id"]))
                  if item["kind"] == RunKind.COMMAND.value),
            ]}.values())
    except BaseException as exc:
        failures.append(exc)
        children = run_manager.list_cached_active_cancellation_children(
            cancellation_parent_run_id=run_id,
            conversation_id=str(run.get("conversation_id") or ""),
        )

    for child in children:
        try:
            stopped.extend(await stop_run_tree(
                str(child["run_id"]),
                run_manager=run_manager,
                chat_manager=chat_manager,
                subagent_executor=subagent_executor,
                command_executor=command_executor,
                workflow_manager=workflow_manager,
                _seen=seen,
            ))
        except BaseException as exc:
            failures.append(exc)

    if failures:
        for secondary in failures[1:]:
            logger.error(
                "additional run stop failure for run %s",
                run_id,
                exc_info=(type(secondary), secondary, secondary.__traceback__),
            )
        raise failures[0]

    return stopped
