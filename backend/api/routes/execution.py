from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.api.conversation_execution import get_conversation_execution
from backend.api.run_start import run_start_api_error
from backend.core.chat.execution import ConversationExecution
from backend.core.runs import RunReferenceConversationMismatchError, RunReferenceNotFoundError
from .messages import SendMessageRequest, _freeze_message_attachments

router = APIRouter()


class SetGoalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request: SendMessageRequest
    token_budget: int | None = Field(default=None, strict=True, gt=0, lt=2**63)
    replace: bool = False


class GoalStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["active", "paused", "complete", "blocked"]


class QueueMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=100)
    request: SendMessageRequest
    blocking_run_ids: list[str]


class QueueEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str = Field(min_length=1)

    @field_validator("content")
    @classmethod
    def nonempty(cls, value):
        if not value.strip():
            raise ValueError("消息不能为空")
        return value


class QueueSteerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_run_id: str


@router.get("/conversations/{conversation_id}/execution")
async def get_execution(conversation_id: str, service: ConversationExecution = Depends(get_conversation_execution)):
    return service.snapshot(conversation_id)


@router.put("/conversations/{conversation_id}/goal")
async def set_goal(conversation_id: str, body: SetGoalRequest, service: ConversationExecution = Depends(get_conversation_execution)):
    if service.supervision and service.supervision.role(conversation_id):
        raise HTTPException(409, "逐轮监督模式不使用持久目标，请向监督者发送要求")
    if not body.request.content.strip():
        raise HTTPException(422, "目标不能为空")
    settings = body.request.model_dump(exclude={"content", "parent_node_id", "import_files", "image_refs", "focus_new_node"})
    try:
        return await service.set_goal(conversation_id, objective=body.request.content.strip(),
                                      node_id=body.request.parent_node_id, token_budget=body.token_budget,
                                      settings=settings, replace=body.replace)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (RunReferenceConversationMismatchError, RunReferenceNotFoundError) as exc:
        raise run_start_api_error(exc) from exc


@router.patch("/conversations/{conversation_id}/goal")
async def change_goal_status(conversation_id: str, body: GoalStatusRequest, service: ConversationExecution = Depends(get_conversation_execution)):
    if service.supervision and service.supervision.role(conversation_id):
        raise HTTPException(409, "逐轮监督模式不使用目标状态，请停止运行或向监督者发送要求")
    try:
        return await service.change_status(conversation_id, body.status, reason="用户暂停" if body.status == "paused" else "")
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.delete("/conversations/{conversation_id}/goal")
async def clear_goal(conversation_id: str, service: ConversationExecution = Depends(get_conversation_execution)):
    if service.supervision and service.supervision.role(conversation_id):
        raise HTTPException(409, "逐轮监督模式不使用持久目标")
    return await service.clear_goal(conversation_id)


@router.post("/conversations/{conversation_id}/messages/queue")
async def queue_message(conversation_id: str, body: QueueMessageRequest, service: ConversationExecution = Depends(get_conversation_execution)):
    try:
        service.run_manager.validate_run_references(conversation_id, anchor_node_id=body.request.parent_node_id)
    except (RunReferenceConversationMismatchError, RunReferenceNotFoundError) as exc:
        raise run_start_api_error(exc) from exc
    _freeze_message_attachments(conversation_id, body.request, service.chat_manager)
    try:
        return await service.enqueue(conversation_id, body.id, body.request.model_dump(mode="json"), body.blocking_run_ids)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.patch("/conversations/{conversation_id}/messages/queue/{message_id}")
async def edit_queued_message(conversation_id: str, message_id: str, body: QueueEditRequest,
                              service: ConversationExecution = Depends(get_conversation_execution)):
    try:
        return await service.edit_queued(conversation_id, message_id, body.content)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.delete("/conversations/{conversation_id}/messages/queue/{message_id}")
async def delete_queued_message(conversation_id: str, message_id: str,
                                service: ConversationExecution = Depends(get_conversation_execution)):
    try:
        return await service.edit_queued(conversation_id, message_id, None)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/conversations/{conversation_id}/messages/queue/{message_id}/steer")
async def steer_queued_message(conversation_id: str, message_id: str, body: QueueSteerRequest,
                               service: ConversationExecution = Depends(get_conversation_execution)):
    try:
        return await service.steer_queued(conversation_id, message_id, body.expected_run_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
