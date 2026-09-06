"""测试通过规范记录准备历史，通过真实流式生产者生成新轮次。"""
from time import time
from uuid import uuid4

from backend.api.routes.messages import RunEventBatcher, build_run_event_data, _slash_command_metadata
from backend.core.persistence import SQLiteRunRepository
from backend.core.runs import RunKind, RunManager, RunStatus, canonical_run_record


def message_record(role, content, **fields):
    return canonical_run_record("message_committed", {
        "message_id": str(uuid4()),
        "role": role,
        "content": {"inline": content},
        "audience": "both",
        "created_at": time(),
        **fields,
    })


async def commit_records(repository, conversation_id, node_id, records, *,
                         context=None, status=RunStatus.COMPLETED):
    manager = RunManager(repository=SQLiteRunRepository(repository.persistence))
    try:
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind=RunKind.CHAT,
            target_node_id=node_id,
            metadata=context or {
                "provider_id": "fake", "model_id": "fake-model",
                "permission_mode": "default", "task_context_mode": "attached",
            },
            initial_records=records,
        )
        await manager.finish_run(run.run_id, status)
        return run.run_id
    finally:
        await manager.close()


async def stream_run(manager, conversation_id, content, **kwargs):
    """显式补齐调用内部流式方法所需的运行边界，不替换被测方法。"""
    run_manager = manager.run_manager
    conversation = manager.get_conversation(conversation_id)
    parent_node_id = kwargs["parent_node_id"]
    append = kwargs.get("append_to_existing_node", False)
    target_node_id = parent_node_id if append else str(uuid4())
    model_id = kwargs.get("model_id") or conversation.current_model
    provider_id = kwargs.get("provider_id") or manager._provider_for_model(model_id)
    mode = await manager.resolve_message_tool_permission_mode(
        conversation_id, parent_node_id, kwargs.get("tool_permission_mode"),
    )
    slash = manager._dispatch_slash_content(content)
    fields = {name: kwargs[name] for name in ("import_files", "image_refs") if kwargs.get(name)}
    fields["active_skill_names"] = (
        manager.resolve_message_skill_names(conversation_id, parent_node_id, content)
        if slash.run_kind == "chat" and not kwargs.get("hidden_user_message")
        else []
    )
    if not slash.is_passthrough:
        fields["slash_command"] = _slash_command_metadata(slash)
    run = await run_manager.create_run(
        conversation_id=conversation_id,
        kind=RunKind(str(slash.run_kind or "chat")),
        anchor_node_id=parent_node_id,
        target_node_id=target_node_id,
        create_target_node=not append,
        focus_target_node=kwargs.get("focus_new_node", True),
        metadata={
            "provider_id": provider_id, "model_id": model_id,
            "permission_mode": mode,
            "task_context_mode": kwargs.get("task_context_mode") or "attached",
        },
        initial_records=[] if kwargs.get("suppress_user_message") else [message_record(
            "user", content,
            audience="model" if kwargs.get("hidden_user_message") else "both",
            **fields,
        )],
    )
    status, error = RunStatus.COMPLETED, None
    batcher = RunEventBatcher(run_manager, run.run_id)
    async for chunk in manager.send_message_stream(
        conversation_id, content, **kwargs,
        run_id=run.run_id, reserved_node_id=target_node_id,
    ):
        chunk_status = chunk.get("status")
        event = build_run_event_data(chunk, run_manager)
        if event is not None and chunk_status not in {"complete", "error", "stopped"}:
            await batcher.append(event)
        if chunk_status == "error":
            status, error = RunStatus.FAILED, chunk["error"]
        elif chunk_status == "stopped":
            status = RunStatus.CANCELLED
        yield chunk
    await batcher.flush()
    await run_manager.finish_run(run.run_id, status, error)
