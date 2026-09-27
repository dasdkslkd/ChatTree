from __future__ import annotations

import asyncio
from typing import Any
from time import time
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from backend.api.dependencies import (
    get_chat_manager,
    get_run_manager,
    get_run_start_coordinator,
    get_task_notification_service,
    get_transcript_assembler,
)
from backend.api.run_start import run_start_api_error
from backend.core.chat.chat_manager import ChatManager
from backend.core.notifications import TaskNotificationService, TaskNotificationTransitionError
from backend.core.runs import (
    RunIdempotency,
    RunIdempotencyConflictError,
    RunKind,
    RunManager,
    RunReferenceConversationMismatchError,
    RunReferenceNotFoundError,
    RunRequestFingerprintError,
    RunStartCoordinator,
    RunStartReservationError,
    RunStartSchedulingError,
    RunStartSpec,
    RunStartValidationError,
    canonical_run_record,
    fingerprint_run_request,
)
from backend.core.transcript import TranscriptAssembler
from .messages import SendMessageRequest, _message_run_metadata, _produce_chat_run


router = APIRouter()


class TaskNotificationCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_run_id: str
    source_run_kind: str = ""
    summary: str = ""
    content: str = ""
    notification_id: str | None = None


class TaskNotificationBindRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    delivery_node_id: str


def _notification_node_id(notification: dict[str, Any]) -> str | None:
    return (
        notification.get("delivery_node_id")
        or notification.get("anchor_node_id")
        or notification.get("target_node_id")
    )


def _notification_patch(
    assembler: TranscriptAssembler,
    conversation_id: str,
    notification: dict[str, Any],
) -> dict[str, Any]:
    node_id = _notification_node_id(notification)
    item_id = f"task-notification:{notification['id']}"
    operations = []
    if node_id:
        try:
            snapshot = assembler.snapshot(conversation_id, str(node_id))
        except KeyError:
            snapshot = None
        if snapshot:
            operations = [
                {"op": "upsert", "item": item, "index": index}
                for index, item in enumerate(item for item in snapshot["items"] if item.get("node_id") == node_id)
                if item["id"] == item_id
            ]
    return {
        "type": "transcript_patch",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "run_id": None,
        "revision": 0,
        "base_revision": None,
        "reset": False,
        "terminal": False,
        "operations": operations,
    }


@router.get("/conversations/{conversation_id}/task-notifications")
async def list_task_notifications(
    conversation_id: str,
    service: TaskNotificationService = Depends(get_task_notification_service),
) -> dict[str, Any]:
    return {
        "conversation_id": conversation_id,
        "notifications": service.list(conversation_id),
    }


@router.post("/conversations/{conversation_id}/task-notifications")
async def create_task_notification(
    conversation_id: str,
    body: TaskNotificationCreateRequest,
    service: TaskNotificationService = Depends(get_task_notification_service),
) -> dict[str, Any]:
    try:
        return {
            "notification": service.create(
                conversation_id=conversation_id,
                source_run_id=body.source_run_id,
                source_run_kind=body.source_run_kind,
                summary=body.summary,
                content=body.content,
                notification_id=body.notification_id,
            )
        }
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="notification source not found") from exc
    except TaskNotificationTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/conversations/{conversation_id}/task-notifications/{notification_id}/bind")
async def bind_task_notification(
    conversation_id: str,
    notification_id: str,
    body: TaskNotificationBindRequest,
    service: TaskNotificationService = Depends(get_task_notification_service),
    assembler: TranscriptAssembler = Depends(get_transcript_assembler),
    chat_manager: ChatManager = Depends(get_chat_manager),
    run_manager: RunManager = Depends(get_run_manager),
    coordinator: RunStartCoordinator = Depends(get_run_start_coordinator),
) -> dict[str, Any]:
    try:
        notification = service.get(conversation_id, notification_id)
        if notification["status"] not in {"unbound", "delivered"} or (
            notification["delivery_node_id"] is not None
            and (notification["delivery_node_id"] != body.delivery_node_id or notification["delivery_run_id"] is None)
        ):
            raise TaskNotificationTransitionError(f"cannot bind task notification from {notification['status']}")
        run_manager.validate_run_references(conversation_id, anchor_node_id=body.delivery_node_id)
        prompt = (
            "以下是已完成的后台任务通知。请结合当前对话继续处理用户原任务；"
            "如已无需后续操作，请向用户简明汇报结果。\n\n"
            f"任务：{notification['summary']}\n结果：{notification['content']}"
        )
        request = SendMessageRequest(content=prompt, parent_node_id=body.delivery_node_id)
        permission_mode = await chat_manager.resolve_message_tool_permission_mode(
            conversation_id, body.delivery_node_id, None,
        )
        idempotency = RunIdempotency(
            key=f"task-notification:{notification_id}",
            request_fingerprint=fingerprint_run_request(
                operation="task_notification_bind",
                conversation_id=conversation_id,
                anchor_node_id=body.delivery_node_id,
                payload={"notification_id": notification_id},
            ),
        )
        spec = RunStartSpec(
            conversation_id=conversation_id,
            kind=RunKind.CHAT,
            anchor_node_id=body.delivery_node_id,
            target_node_id=str(uuid4()),
            create_target_node=True,
            summary=notification["summary"],
            metadata=_message_run_metadata(
                request, chat_manager, conversation_id, tool_permission_mode=permission_mode,
            ),
            notification_binding={
                "notification_id": notification_id,
                "delivery_node_id": body.delivery_node_id,
            },
            idempotency=idempotency,
            request_id=f"task-notification:{notification_id}",
            initial_records=(canonical_run_record("message_committed", {
                "message_id": str(uuid4()),
                "role": "user",
                "content": run_manager.stored_text(prompt),
                "audience": "model",
                "created_at": time(),
            }),),
        )

        async def bootstrap(run):
            return asyncio.create_task(_produce_chat_run(
                run=run,
                conversation_id=conversation_id,
                request=request,
                chat_manager=chat_manager,
                run_manager=run_manager,
            ), name=f"notification-producer:{run.run_id}")

        await coordinator.start(spec, bootstrap)
        notification = service.get(conversation_id, notification_id)
        return {
            "notification": notification,
            "transcript_patch": _notification_patch(assembler, conversation_id, notification),
        }
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="notification not found") from exc
    except TaskNotificationTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (
        RunIdempotencyConflictError,
        RunReferenceConversationMismatchError,
        RunReferenceNotFoundError,
        RunRequestFingerprintError,
        RunStartReservationError,
        RunStartSchedulingError,
        RunStartValidationError,
    ) as exc:
        raise run_start_api_error(exc) from exc


@router.delete("/conversations/{conversation_id}/task-notifications/{notification_id}")
async def delete_task_notification(
    conversation_id: str,
    notification_id: str,
    service: TaskNotificationService = Depends(get_task_notification_service),
    assembler: TranscriptAssembler = Depends(get_transcript_assembler),
) -> dict[str, Any]:
    try:
        notification = service.delete(conversation_id, notification_id)
        return {
            "notification": notification,
            "transcript_patch": _notification_patch(assembler, conversation_id, notification),
        }
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="notification not found") from exc
    except TaskNotificationTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
