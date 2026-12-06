# backend/api/routes/messages.py
from typing import Annotated, Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
import asyncio
from contextlib import aclosing
import json
import logging
import re
from time import time
from uuid import uuid4
from ...core.agents import SubagentExecutor
from ...core.chat.chat_manager import ChatManager
from ..dependencies import (
    get_chat_manager,
    get_command_executor,
    get_run_manager,
)
from ..run_start import (
    RunStartResponse,
    require_idempotency_key,
    run_start_api_error,
    run_start_openapi_responses,
    run_start_response,
)
from ...core.config.config import cfg
from ...core.config.types import StreamChunk
from ...core.model.providers.retry import RetryBudget, classify_retry_error
from ...core.perf import get_profiler
from ...core.runs import (
    ProducerRegistry,
    RETRYABLE_RUN_STATUSES,
    RunIdempotency,
    RunIdempotencyConflictError,
    RunKind,
    RunManager,
    RunRecord,
    RunStartResult,
    RunReferenceConversationMismatchError,
    RunReferenceNotFoundError,
    RunRequestFingerprintError,
    RunStartCoordinator,
    RunStartReservationError,
    RunStartSchedulingError,
    RunStartSpec,
    RunStartValidationError,
    SubagentConcurrencyLimitError,
    RunStatus,
    fingerprint_run_request,
    STREAM_TEXT_EVENT_TYPES,
    TEXT_EVENT_TYPES,
    TOOL_EVENT_TYPES,
    canonical_run_event,
    canonical_run_record,
    canonical_stream_text_event,
    canonical_usage_event,
)
from ...core.slash import SlashCommandDispatcher, SlashDispatchKind, SlashCommandRegistry
from ...core.slash.direct_response import build_direct_response_text
from ...core.workflows import WorkflowManager
from .run_control import stop_run_tree

router = APIRouter()
logger = logging.getLogger(__name__)
_ANCHOR_STOP_RUN_KINDS = (
    RunKind.SIDE_QUESTION,
    RunKind.DIRECT_RESPONSE,
    RunKind.SUBAGENT,
    RunKind.WORKFLOW,
    RunKind.WORKFLOW_STEP,
)
_RUN_EVENT_BATCH_MAX_DELAY_SECONDS = 0.05
_RUN_EVENT_BATCH_MAX_SIZE = 24
_CHAT_TERMINAL_CHUNK_STATUSES = {"complete", "error", "stopped"}


def _enum_value(value: Any) -> Any:
    return getattr(value, "value", value)


def _should_flush_run_event_immediately(payload: Dict[str, Any]) -> bool:
    event_type = str(payload.get("event_type") or "")
    if event_type.startswith("tool_") or event_type.startswith("child_"):
        return True
    return event_type not in TEXT_EVENT_TYPES


class RunEventBatcher:
    def __init__(self, run_manager: RunManager, run_id: str):
        self.run_manager = run_manager
        self.run_id = run_id
        self.pending: list[Dict[str, Any]] = []
        self.last_flush = asyncio.get_running_loop().time()
        self._flush_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    async def append(self, payload: Dict[str, Any]) -> None:
        if _should_flush_run_event_immediately(payload):
            await self.flush()
            await self.run_manager.append_event(self.run_id, payload)
            self.last_flush = asyncio.get_running_loop().time()
            return
        async with self._lock:
            self.pending.append(payload)
            if self._flush_task is None or self._flush_task.done():
                self._flush_task = asyncio.create_task(self._flush_after_delay())
        now = asyncio.get_running_loop().time()
        if (
            len(self.pending) >= _RUN_EVENT_BATCH_MAX_SIZE
            or now - self.last_flush >= _RUN_EVENT_BATCH_MAX_DELAY_SECONDS
        ):
            await self.flush(now)

    async def flush(self, now: float | None = None) -> None:
        async with self._lock:
            if not self.pending:
                self.last_flush = now if now is not None else asyncio.get_running_loop().time()
                return
            batch = self.pending
            self.pending = []
            await self.run_manager.append_events(self.run_id, batch)
            self.last_flush = now if now is not None else asyncio.get_running_loop().time()

    async def _flush_after_delay(self) -> None:
        try:
            await asyncio.sleep(_RUN_EVENT_BATCH_MAX_DELAY_SECONDS)
            await self.flush()
        except asyncio.CancelledError:
            return

class SendMessageRequest(BaseModel):
    content: str
    parent_node_id: str
    model_id: Optional[str] = None
    provider_id: Optional[str] = None
    focus_new_node: bool = True
    reasoning_effort: Optional[str] = None
    thinking_enabled: Optional[bool] = None
    import_files: Optional[List[Dict[str, Any]]] = None
    image_refs: Optional[List[Dict[str, Any]]] = None
    tool_permission_mode: Optional[str] = None
    task_context_mode: Optional[str] = None


def build_run_event_data(
    chunk: StreamChunk,
    run_manager: RunManager,
) -> Dict[str, Any] | None:
    """将内部模型/控制流事件投影为一个 run 事件。"""
    event_type = str(chunk.get("event_type") or "")
    if event_type in STREAM_TEXT_EVENT_TYPES:
        return canonical_stream_text_event(
            event_type,
            str(chunk.get("text") or ""),
        )
    if event_type == "usage_updated":
        usage_info = chunk.get("usage_info")
        if not isinstance(usage_info, dict):
            raise ValueError("usage_updated stream event requires usage_info")
        return canonical_usage_event(usage_info, chunk.get("generation_rate"))
    if event_type == "usage_committed":
        payload = chunk["payload"]
        usage = canonical_usage_event(payload["usage"])
        return canonical_run_event("usage_committed", {
            "usage": {key: value for key, value in usage.items() if key != "event_type"},
            "created_at": payload["created_at"],
        })
    if event_type == "message_committed":
        payload = chunk.get("payload")
        if not isinstance(payload, dict):
            raise ValueError("message_committed stream event requires payload")
        data = dict(payload)
        data["content"] = run_manager.stored_text(str(data.get("content") or ""))
        if data.get("reasoning") is not None:
            data["reasoning"] = run_manager.stored_text(str(data["reasoning"]))
        if isinstance(data.get("usage"), dict):
            usage = canonical_usage_event(data["usage"])
            data["usage"] = {
                key: value
                for key, value in usage.items()
                if key != "event_type"
            }
        calls = []
        for call in data.get("tool_calls") or []:
            calls.append({
                "ref": int(call["ref"]),
                "tool_call_id": str(call["tool_call_id"]),
                "name": str(call["name"]),
                "arguments": run_manager.stored_text(str(call.get("arguments") or "{}")),
            })
        if calls:
            data["tool_calls"] = calls
        else:
            data.pop("tool_calls", None)
        return canonical_run_event("message_committed", data)
    if event_type == "tool_result_committed":
        payload = chunk.get("payload")
        if not isinstance(payload, dict):
            raise ValueError("tool_result_committed stream event requires payload")
        data = dict(payload)
        raw_output = data.pop("raw_output", None)
        artifact_outputs = data.pop("artifact_outputs", None)
        if raw_output is not None and str(raw_output) != str(data.get("output") or ""):
            data["raw_ref"] = run_manager.blob_reference(str(raw_output))
        if artifact_outputs:
            data["artifacts"] = [
                run_manager.blob_reference(str(value))
                for value in artifact_outputs
            ]
        return canonical_run_event(event_type, data)
    if event_type in TOOL_EVENT_TYPES or event_type in {"provider_status", "permission_mode_changed"}:
        payload = chunk.get("payload")
        if not isinstance(payload, dict):
            raise ValueError(f"{event_type} stream event requires payload")
        return canonical_run_event(event_type, payload)
    if (
        str(_enum_value(chunk.get("status")) or "") == "start"
        and chunk.get("assistant_message_id")
    ):
        return canonical_run_event("assistant_message_bound", {
            "assistant_message_id": str(chunk["assistant_message_id"]),
        })
    return None


def _direct_response_runtime_context(
    *,
    conversation_id: str,
    request: SendMessageRequest,
    chat_manager: ChatManager,
    run_manager: RunManager,
) -> Dict[str, Any]:
    context: Dict[str, Any] = {
        "conversation_id": conversation_id,
        "anchor_node_id": request.parent_node_id,
        "tool_permission_mode": request.tool_permission_mode,
        "active_runs": run_manager.list_active(conversation_id),
    }
    try:
        conversation = chat_manager.get_conversation(conversation_id)
    except Exception:
        conversation = None
    if conversation is not None:
        metadata = conversation.metadata or {}
        model_id = request.model_id or metadata.get("model_id") or conversation.current_model
        provider_id = request.provider_id or metadata.get("provider_id") or conversation.current_provider
        prompt = metadata.get("selected_system_prompt") or {}
        workspace = metadata.get("workspace") or {}
        context.update({
            "provider_model": "/".join([str(provider_id or ""), str(model_id or "")]).strip("/"),
            "workspace_cwd": workspace.get("cwd") if isinstance(workspace, dict) else None,
            "prompt_mode": prompt.get("mode") if isinstance(prompt, dict) and prompt else "none",
        })
    registry = getattr(chat_manager, "capability_registry", None)
    if registry is not None:
        context["capability_counts"] = {
            "skills": len(registry.skills()),
            "agents": len(registry.agents()),
            "plugins": len(registry.plugins()),
        }
    return context


def _parse_prune_summary_args(args: str, default_node_id: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    target_node_id = default_node_id
    remaining: List[str] = []
    for token in (args or "").split():
        match = re.match(r"^node:(.+)$", token.strip())
        if match:
            target_node_id = match.group(1).strip()
            continue
        remaining.append(token)
    custom_instructions = " ".join(remaining).strip() or None
    return target_node_id, custom_instructions


def _slash_command_metadata(slash_result: Any) -> Dict[str, Any]:
    return {
        "name": slash_result.canonical_name,
        "args": slash_result.args,
        "tool_policy": slash_result.tool_policy.value,
        "persistence_policy": slash_result.persistence_policy.value,
        "run_kind": str(slash_result.run_kind or "chat"),
    }


async def _create_visible_slash_anchor_node(
    *,
    conversation_id: str,
    request: SendMessageRequest,
    chat_manager: ChatManager,
    slash_result: Any,
) -> str:
    create_anchor = getattr(chat_manager, "create_visible_user_anchor_node", None)
    if create_anchor is None:
        raise RuntimeError("ChatManager 不支持 detached slash 锚点节点")
    return await create_anchor(
        conversation_id=conversation_id,
        content=request.content,
        parent_node_id=request.parent_node_id,
        model_id=request.model_id,
        tool_permission_mode=request.tool_permission_mode,
        task_context_mode=request.task_context_mode,
        slash_metadata=_slash_command_metadata(slash_result),
    )

def _message_run_metadata(
    request: SendMessageRequest,
    chat_manager: ChatManager,
    conversation_id: str,
    *,
    tool_permission_mode: str,
) -> Dict[str, Any]:
    conversation = chat_manager.get_conversation(conversation_id)
    if conversation is None:
        raise RunStartValidationError("对话不存在")
    return {
        "model_id": request.model_id or conversation.current_model,
        "provider_id": request.provider_id or conversation.current_provider,
        "reasoning_effort": request.reasoning_effort,
        "thinking_enabled": request.thinking_enabled,
        "tool_permission_mode": tool_permission_mode,
        "task_context_mode": request.task_context_mode or "attached",
    }


async def _consume_chat_stream(
    *,
    run: RunRecord,
    conversation_id: str,
    chat_manager: ChatManager,
    run_manager: RunManager,
    stream_kwargs: Dict[str, Any],
) -> tuple[RunStatus, Optional[str], Optional[str], Optional[str], int]:
    """消费 send_message_stream 并把 chunk 写入 run 事件流。
    返回 (终态, 错误信息, 可重试错误类别, 已绑定节点, 已重试次数)。"""
    final_status = RunStatus.COMPLETED
    final_error: str | None = None
    retry_category = None
    bound_node_id: str | None = None
    retry_count = int(stream_kwargs.get("initial_retry_count", 0))
    event_batcher = RunEventBatcher(run_manager, run.run_id)
    try:
        async with aclosing(chat_manager.send_message_stream(**stream_kwargs)) as stream:
            async for chunk in stream:
                chunk_status = str(_enum_value(chunk.get("status")) or "")
                node_id = chunk.get("node_id")
                if run.kind == RunKind.CHAT and node_id and node_id != bound_node_id:
                    bound_node_id = str(node_id)
                    await run_manager.bind_target_node(run.run_id, bound_node_id)
                    if await run_manager.is_stop_requested(run.run_id):
                        await chat_manager.stop_stream(bound_node_id)
                chunk_data = build_run_event_data(chunk, run_manager)
                if chunk.get("event_type") == "provider_status":
                    retry_count = chunk["payload"]["retry_count"]
                if (
                    chunk_data is not None
                    and chunk_status not in _CHAT_TERMINAL_CHUNK_STATUSES
                ):
                    await event_batcher.append(chunk_data)
                if chunk_status == "error":
                    final_status = RunStatus.FAILED
                    final_error = chunk.get("error") or "unknown error"
                    metadata = chunk.get("metadata") or {}
                    retry_category = metadata.get("error_category", "unknown") if metadata.get("retryable") else None
                elif chunk_status == "stopped":
                    final_status = RunStatus.CANCELLED
    except asyncio.CancelledError:
        final_status = RunStatus.CANCELLED
        await event_batcher.flush()
    except Exception as exc:
        logger.exception(
            "Chat stream consumer failed for conversation %s run=%s",
            conversation_id, run.run_id,
        )
        final_status = RunStatus.FAILED
        final_error = str(exc) or exc.__class__.__name__
        decision = classify_retry_error(exc)
        retry_category = decision.category if decision.retryable else None
        await event_batcher.flush()
    finally:
        await event_batcher.flush()
    return final_status, final_error, retry_category, bound_node_id, retry_count


async def _produce_chat_run(
    *,
    run: RunRecord,
    conversation_id: str,
    request: SendMessageRequest,
    chat_manager: ChatManager,
    run_manager: RunManager,
    retry_existing_node: bool = False,
    initial_retry_count: int = 0,
) -> None:
    profiler = get_profiler()
    tool_permission_mode = str(run.metadata["permission_mode"])
    retry_budget = RetryBudget(cfg.data.get("model_retries", {}).get("continuation", {}), default_limit=1)
    with profiler.span(
        "message.run.produce",
        conversation_id=conversation_id,
        run_id=run.run_id,
        kind=run.kind.value,
        provider_id=request.provider_id,
        model_id=request.model_id,
    ):
        final_status, final_error, retry_category, bound_node_id, retry_count = await _consume_chat_stream(
            run=run,
            conversation_id=conversation_id,
            chat_manager=chat_manager,
            run_manager=run_manager,
            stream_kwargs={
                "conversation_id": conversation_id,
                "content": request.content,
                "model_id": request.model_id,
                "provider_id": request.provider_id,
                "parent_node_id": run.target_node_id if retry_existing_node else request.parent_node_id,
                "focus_new_node": False if retry_existing_node else request.focus_new_node,
                "reasoning_effort": request.reasoning_effort,
                "thinking_enabled": request.thinking_enabled,
                "import_files": request.import_files,
                "image_refs": request.image_refs,
                "tool_permission_mode": tool_permission_mode,
                "task_context_mode": request.task_context_mode,
                "run_id": run.run_id,
                "reserved_node_id": None if retry_existing_node else run.target_node_id,
                "suppress_user_message": retry_existing_node or run.metadata.get("trigger") == "goal",
                "append_to_existing_node": retry_existing_node,
                "initial_retry_count": initial_retry_count,
            },
        )
    while final_status == RunStatus.FAILED and bound_node_id and retry_category:
        if not retry_budget.try_retry(retry_category):
            break
        if await run_manager.is_stop_requested(run.run_id):
            final_status, final_error = RunStatus.CANCELLED, None
            break
        logger.info("Retrying failed run %s from committed history: %s", run.run_id, final_error)
        await run_manager.append_event(run.run_id, canonical_run_event("provider_status", {
            "phase": "retrying", "started_at": time(),
            "retry_count": retry_count + 1, "error_code": None,
        }))
        final_status, final_error, retry_category, _, retry_count = await _consume_chat_stream(
            run=run,
            conversation_id=conversation_id,
            chat_manager=chat_manager,
            run_manager=run_manager,
            stream_kwargs={
                "conversation_id": conversation_id,
                "content": request.content,
                "model_id": request.model_id,
                "provider_id": request.provider_id,
                "parent_node_id": bound_node_id,
                "focus_new_node": False,
                "reasoning_effort": request.reasoning_effort,
                "thinking_enabled": request.thinking_enabled,
                "tool_permission_mode": tool_permission_mode,
                "task_context_mode": request.task_context_mode,
                "suppress_user_message": True,
                "append_to_existing_node": True,
                "initial_retry_count": retry_count + 1,
                "run_id": run.run_id,
            },
        )
    await run_manager.finish_run(run.run_id, final_status, final_error)


@router.post("/runs/{run_id}/retry", response_model=RunStartResponse)
async def retry_message_run(
    run_id: str,
    run_manager: RunManager = Depends(get_run_manager),
    chat_manager: ChatManager = Depends(get_chat_manager),
):
    previous = run_manager.get_run(run_id)
    if previous is None:
        raise HTTPException(status_code=404, detail="运行不存在")
    if previous["kind"] != RunKind.CHAT.value or previous["status"] not in RETRYABLE_RUN_STATUSES:
        raise HTTPException(status_code=409, detail="只能重试失败、已取消或已中断的对话运行")
    records = run_manager.read_records(run_id)
    initial = next(record for record in records if record["record_type"] == "message_committed")
    metadata = previous["metadata"]
    request = SendMessageRequest(
        content=run_manager.resolved_text(initial["content"]) if initial["role"] == "user" else "",
        parent_node_id=previous["target_node_id"],
        model_id=metadata["model_id"],
        provider_id=metadata["provider_id"],
        reasoning_effort=metadata.get("reasoning_effort"),
        thinking_enabled=metadata.get("thinking_enabled"),
        tool_permission_mode=metadata["permission_mode"],
        task_context_mode=metadata["task_context_mode"],
        focus_new_node=False,
    )
    retry_count = max((record["retry_count"] for record in records if record["record_type"] == "provider_status"), default=0) + 1
    try:
        run = await run_manager.reactivate_run(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    try:
        ProducerRegistry.for_run_manager(run_manager).create(
            run_id,
            _produce_chat_run(
                run=run, conversation_id=run.conversation_id, request=request,
                chat_manager=chat_manager, run_manager=run_manager,
                retry_existing_node=True, initial_retry_count=retry_count,
            ),
            name=f"message-producer:{run_id}",
        )
    except BaseException:
        await run_manager.finish_run(run_id, RunStatus.INTERRUPTED, "producer scheduling failed")
        raise
    return run_start_response(RunStartResult(run, True))


async def _produce_direct_response(
    *,
    run: RunRecord,
    conversation_id: str,
    request: SendMessageRequest,
    slash_result: Any,
    chat_manager: ChatManager,
    run_manager: RunManager,
) -> None:
    try:
        content = build_direct_response_text(
            slash_result,
            SlashCommandRegistry.builtins().public_definitions(),
            _direct_response_runtime_context(
                conversation_id=conversation_id,
                request=request,
                chat_manager=chat_manager,
                run_manager=run_manager,
            ),
        )
        await run_manager.append_events(
            run.run_id,
            [
                canonical_run_event("message_committed", {
                    "message_id": f"{run.run_id}:assistant",
                    "role": "assistant",
                    "content": run_manager.stored_text(content),
                    "audience": "both",
                    "created_at": time(),
                    "round_index": 0,
                }),
                canonical_run_event("process_content_delta", {"text": content}),
            ],
        )
        await run_manager.finish_run(run.run_id, RunStatus.COMPLETED)
    except asyncio.CancelledError:
        await run_manager.finish_run(run.run_id, RunStatus.CANCELLED)
    except Exception as exc:
        error = str(exc) or exc.__class__.__name__
        await run_manager.finish_run(run.run_id, RunStatus.FAILED, error)


async def _produce_prune_summary(
    *,
    run: RunRecord,
    conversation_id: str,
    request: SendMessageRequest,
    slash_result: Any,
    chat_manager: ChatManager,
    run_manager: RunManager,
) -> None:
    target_node_id, custom_instructions = _parse_prune_summary_args(
        slash_result.args,
        request.parent_node_id,
    )
    try:
        if not target_node_id:
            raise ValueError("缺少目标节点")
        result = await chat_manager.prune_summary(
            conversation_id,
            target_node_id,
            custom_instructions=custom_instructions,
            model_id=request.model_id,
            provider_id=request.provider_id,
            persist_records=False,
        )
        await run_manager.append_events(
            run.run_id,
            [
                canonical_run_event("message_committed", {
                    "message_id": str(result["summary_id"]),
                    "role": "user",
                    "content": run_manager.stored_text(str(result.get("summary") or "")),
                    "audience": "both",
                    "created_at": time(),
                    "subtype": "prune_summary",
                    "data": {
                        "covered_node_ids": result.get("covered_node_ids") or [],
                        "covered_direct_child_ids": result.get("covered_direct_child_ids") or [],
                        "compact_node_ids": result.get("compact_node_ids") or [],
                        "truncated_node_ids": result.get("truncated_node_ids") or [],
                        "coverage_notes": result.get("coverage_notes") or [],
                        "branch_digests": result["branch_digests"],
                        **({"user_instructions": custom_instructions} if custom_instructions else {}),
                    },
                }),
            ],
        )
        await run_manager.finish_run(run.run_id, RunStatus.COMPLETED)
    except asyncio.CancelledError:
        await run_manager.finish_run(run.run_id, RunStatus.CANCELLED)
    except Exception as exc:
        error = str(exc) or exc.__class__.__name__
        await run_manager.finish_run(run.run_id, RunStatus.FAILED, error)


def _freeze_message_attachments(conversation_id: str, body: BaseModel, chat_manager: ChatManager) -> None:
    for field in ("import_files", "image_refs"):
        attachments = getattr(body, field) or []
        frozen = []
        for attachment in attachments:
            filename = attachment["filename"]
            if "blob" in attachment:
                blob_id = attachment["blob"]["blob_id"]
                try:
                    _data, mime_type = chat_manager.storage.read_attachment(conversation_id, blob_id)
                except (KeyError, ValueError) as exc:
                    conversation = chat_manager.get_conversation(conversation_id)
                    parent_id = conversation.metadata.get("sidebar_parent_id") if conversation and conversation.metadata.get("supervised") else None
                    if not parent_id:
                        raise RunStartValidationError(f"附件不存在：{filename}") from exc
                    try:
                        _data, mime_type = chat_manager.storage.read_attachment(parent_id, blob_id)
                    except (KeyError, ValueError) as parent_exc:
                        raise RunStartValidationError(f"附件不存在：{filename}") from parent_exc
                    # 同一固定双代理共享用户明确提交的附件引用，其他会话仍保持隔离。
                    with chat_manager.storage.persistence.connect() as conn:
                        conn.execute(
                            "INSERT INTO conversation_attachments VALUES (?, ?, ?) "
                            "ON CONFLICT(conversation_id, filename) DO UPDATE SET blob_id=excluded.blob_id",
                            (conversation_id, filename, blob_id),
                        )
                reference = {"filename": filename, "blob": chat_manager.storage.blobs.get_reference(blob_id)}
            elif field == "import_files":
                reference = chat_manager.storage.get_import_file_reference(conversation_id, filename)
                if reference is None:
                    raise RunStartValidationError(f"附件不存在：{filename}")
                mime_type = reference["blob"]["mime_type"]
            else:
                raise RunStartValidationError(f"图片缺少对象引用：{filename}")
            if (field == "image_refs") != mime_type.startswith("image/"):
                raise RunStartValidationError(f"附件类型与引用字段不一致：{filename}")
            frozen.append(reference)
        setattr(body, field, frozen or None)


class SteerMessageRequest(BaseModel):
    model_config = {"extra": "forbid"}
    expected_run_id: str
    message_id: str
    content: str
    import_files: Optional[List[Dict[str, Any]]] = None
    image_refs: Optional[List[Dict[str, Any]]] = None


@router.post("/conversations/{conversation_id}/messages/steer")
async def steer_message(
    conversation_id: str,
    body: SteerMessageRequest,
    chat_manager: ChatManager = Depends(get_chat_manager),
):
    if not body.content.strip() or not body.message_id.strip():
        raise HTTPException(status_code=400, detail="引导内容和消息编号不能为空")
    if SlashCommandDispatcher().dispatch(body.content).kind != SlashDispatchKind.PASSTHROUGH:
        raise HTTPException(status_code=400, detail="斜杠命令请排队执行")
    try:
        _freeze_message_attachments(conversation_id, body, chat_manager)
        return await chat_manager.send_run_input(conversation_id=conversation_id, **body.model_dump())
    except (ValueError, RunStartValidationError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


async def _start_message_run(
    conversation_id: str,
    body: SendMessageRequest,
    request_id: str,
    idempotency_key: str,
    chat_manager: ChatManager,
    run_manager: RunManager,
    coordinator: RunStartCoordinator,
    subagent_executor: SubagentExecutor,
    workflow_manager: WorkflowManager,
    metadata: dict | None = None,
    initial_message: dict | None = None,
) -> RunStartResult:
    profiler = get_profiler()
    with profiler.span(
        "message.run.start_post",
        conversation_id=conversation_id,
        route="messages",
    ):
        run_manager.validate_run_references(
            conversation_id,
            anchor_node_id=body.parent_node_id,
        )
        _freeze_message_attachments(conversation_id, body, chat_manager)
        slash_result = SlashCommandDispatcher().dispatch(body.content)
        conversation = chat_manager.get_conversation(conversation_id)
        if conversation is not None and conversation.metadata.get("supervised"):
            if not slash_result.is_passthrough:
                raise RunStartValidationError("实验模式不允许通过斜杠命令另建分支、代理或切换执行方式")
            if not conversation.metadata.get("sidebar_parent_id") and (metadata or {}).get("trigger") != "supervision":
                raise RunStartValidationError("实验执行者只能由监督者派发单轮消息启动")
            expected_mode = "full_allow" if conversation.metadata.get("sidebar_parent_id") else "auto_approve"
            if body.tool_permission_mode not in (None, expected_mode, "supervised"):
                raise RunStartValidationError("实验会话已锁定角色权限，不能切换到其它模式")
        if slash_result.kind == SlashDispatchKind.ERROR:
            raise RunStartValidationError(
                slash_result.error or "Slash command error"
            )
        idempotency = RunIdempotency(
            key=idempotency_key,
            request_fingerprint=fingerprint_run_request(
                operation="message",
                conversation_id=conversation_id,
                anchor_node_id=body.parent_node_id,
                payload={**body.model_dump(mode="json"), **({"initial_message": initial_message} if initial_message else {})},
            ),
        )

        async def winner_anchor_factory(_run: RunRecord) -> str:
            return await _create_visible_slash_anchor_node(
                conversation_id=conversation_id,
                request=body,
                chat_manager=chat_manager,
                slash_result=slash_result,
            )

        if slash_result.kind == SlashDispatchKind.SUBAGENT:
            result = await subagent_executor.start_idempotent(
                conversation_id=conversation_id,
                agent_name="implementer",
                input_data=slash_result.args,
                idempotency=idempotency,
                request_id=request_id,
                parent_node_id=body.parent_node_id,
                provider_id=body.provider_id,
                model_id=body.model_id,
                permission_mode=body.tool_permission_mode,
                delegated_task=slash_result.args,
                original_slash_input=slash_result.original_input,
                winner_anchor_factory=winner_anchor_factory,
            )
            return result

        if slash_result.kind == SlashDispatchKind.WORKFLOW:
            result = await workflow_manager.start_idempotent(
                conversation_id=conversation_id,
                script=slash_result.args,
                args={},
                idempotency=idempotency,
                request_id=request_id,
                parent_node_id=body.parent_node_id,
                permission_mode=body.tool_permission_mode,
                delegated_task=slash_result.args,
                original_slash_input=slash_result.original_input,
                winner_anchor_factory=winner_anchor_factory,
            )
            return result

        run_kind = RunKind(str(slash_result.run_kind or RunKind.CHAT.value))
        anchor_node_id = body.parent_node_id
        try:
            tool_permission_mode = await chat_manager.resolve_message_tool_permission_mode(
                conversation_id,
                body.parent_node_id,
                body.tool_permission_mode,
            )
        except ValueError as exc:
            raise RunStartValidationError(str(exc)) from exc
        target_node_id: str | None = str(uuid4()) if run_kind != RunKind.SIDE_QUESTION else None
        create_target_node = run_kind != RunKind.SIDE_QUESTION
        if (
            slash_result.kind == SlashDispatchKind.DIRECT_RESPONSE
            and slash_result.canonical_name == "prune-summary"
        ):
            prune_target_node_id, _instructions = _parse_prune_summary_args(
                slash_result.args,
                body.parent_node_id,
            )
            anchor_node_id = prune_target_node_id or body.parent_node_id
            target_node_id = anchor_node_id
            create_target_node = False

        spec = RunStartSpec(
            conversation_id=conversation_id,
            kind=run_kind,
            anchor_node_id=anchor_node_id,
            target_node_id=target_node_id,
            create_target_node=create_target_node,
            focus_target_node=body.focus_new_node,
            summary=body.content[:80],
            metadata={**_message_run_metadata(
                body,
                chat_manager,
                conversation_id,
                tool_permission_mode=tool_permission_mode,
            ), **(metadata or {})},
            idempotency=idempotency,
            request_id=request_id,
            initial_records=(
                canonical_run_record("message_committed", initial_message or {
                    "message_id": str(uuid4()),
                    "role": "user",
                    "content": run_manager.stored_text(body.content),
                    "audience": "model" if (metadata or {}).get("trigger") in {"goal", "supervision"} else "internal" if slash_result.canonical_name == "prune-summary" else "both",
                    "created_at": time(),
                    **({"import_files": body.import_files} if body.import_files else {}),
                    **({"image_refs": body.image_refs} if body.image_refs else {}),
                    "active_skill_names": (
                        chat_manager.resolve_message_skill_names(
                            conversation_id, body.parent_node_id, body.content,
                        ) if run_kind == RunKind.CHAT else []
                    ),
                    **(
                        {"slash_command": _slash_command_metadata(slash_result)}
                        if not slash_result.is_passthrough
                        else {}
                    ),
                }),
            ),
        )

        async def bootstrap(run: RunRecord) -> asyncio.Task[Any]:
            if (
                run.kind == RunKind.CHAT
                and body.tool_permission_mode not in (None, "")
                and tool_permission_mode not in {"default", "plan"}
                and not (metadata or {}).get("trigger")
                and chat_manager.plan_ledger is not None
            ):
                await chat_manager.plan_ledger.cancel_pending_approval(conversation_id, body.parent_node_id)
            if slash_result.kind == SlashDispatchKind.DIRECT_RESPONSE:
                producer = (
                    _produce_prune_summary(
                        run=run,
                        conversation_id=conversation_id,
                        request=body,
                        slash_result=slash_result,
                        chat_manager=chat_manager,
                        run_manager=run_manager,
                    )
                    if slash_result.canonical_name == "prune-summary"
                    else _produce_direct_response(
                        run=run,
                        conversation_id=conversation_id,
                        request=body,
                        slash_result=slash_result,
                        chat_manager=chat_manager,
                        run_manager=run_manager,
                    )
                )
            else:
                producer = _produce_chat_run(
                    run=run,
                    conversation_id=conversation_id,
                    request=body,
                    chat_manager=chat_manager,
                    run_manager=run_manager,
                )
            return asyncio.create_task(
                producer,
                name=f"message-producer:{run.run_id}",
            )

        return await coordinator.start(spec, bootstrap)


@router.post("/conversations/{conversation_id}/messages/runs", response_model=RunStartResponse, responses=run_start_openapi_responses())
async def start_message_run(
    conversation_id: str, body: SendMessageRequest, http_request: Request,
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
):
    from ..conversation_execution import execution_for_app

    execution = execution_for_app(http_request.app)
    try:
        result = await execution.start_user_message(conversation_id, body.model_dump(mode="json"), idempotency_key, http_request.state.request_id)
    except (
            RunRequestFingerprintError,
            RunReferenceNotFoundError,
            RunReferenceConversationMismatchError,
            RunIdempotencyConflictError,
            RunStartReservationError,
            RunStartSchedulingError,
            RunStartValidationError,
            SubagentConcurrencyLimitError,
    ) as exc:
        raise run_start_api_error(exc) from exc
    return run_start_response(result)
