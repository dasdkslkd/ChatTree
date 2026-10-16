from __future__ import annotations

import asyncio
import json
from time import time
from typing import Any, AsyncIterator
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from backend.api.dependencies import (
    get_chat_manager,
    get_persistence,
    get_plan_ledger,
    get_run_manager,
    get_transcript_assembler,
)
from backend.core.chat.chat_manager import ChatManager
from backend.core.config.types import Message
from backend.core.persistence.database import SQLitePersistence
from backend.core.plans import PlanLedger
from backend.core.plans.ledger import PlanNotFoundError
from backend.core.runs import (
    RunKind,
    RunManager,
    RunRecord,
    RunStatus,
    canonical_run_record,
)
from backend.core.transcript import TranscriptAssembler
from .messages import build_run_event_data


router = APIRouter()


class PlanActionRequest(BaseModel):
    tool_call_id: str


class PlanAnswerRequest(PlanActionRequest):
    answers: list[str]


class PlanRejectRequest(PlanActionRequest):
    feedback: str = Field(min_length=1)


def _format_sse_data(payload: dict[str, Any] | str) -> str:
    if payload == "[DONE]":
        return "data: [DONE]\n\n"
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _tool_call_for_plan(
    persistence: SQLitePersistence,
    conversation_id: str,
    tool_call_id: str | None,
) -> dict[str, Any]:
    if not tool_call_id:
        raise KeyError("tool_call_id")
    with persistence.connect() as conn:
        rows = conn.execute(
            """
            SELECT r.id AS run_id, nr.node_id, rr.payload_json,
                   opened.payload_json AS opened_json
            FROM runs AS r
            JOIN run_records AS rr
              ON rr.run_id = r.id AND rr.record_type = 'message_committed'
            JOIN run_records AS opened
              ON opened.run_id = r.id AND opened.record_index = 0
            LEFT JOIN node_runs AS nr ON nr.run_id = r.id
            WHERE r.conversation_id = ?
            ORDER BY r.created_at, rr.record_index
            """,
            (conversation_id,),
        ).fetchall()
    for row in rows:
        payload = json.loads(str(row["payload_json"]))
        opened = json.loads(str(row["opened_json"]))
        for call in payload.get("tool_calls") or []:
            if str(call.get("tool_call_id") or "") != tool_call_id:
                continue
            context = opened.get("context") or {}
            return {
                "id": tool_call_id,
                "name": str(call.get("name") or ""),
                "ref": int(call["ref"]),
                "node_id": row["node_id"],
                "run_id": str(row["run_id"]),
                "provider_id": context.get("provider_id"),
                "model_id": context.get("model_id"),
            }
    raise KeyError(tool_call_id)


def _write_plan_action_result(
    call: dict[str, Any],
    payload: dict[str, Any],
) -> Message:
    output = json.dumps({"tool_call_id": str(call["id"]), **payload}, ensure_ascii=False)
    return Message({
        "id": str(uuid4()),
        "role": "user",
        "content": output,
        "timestamp": int(time()),
        "is_hidden_from_transcript": True,
    })


def _patch_for_tool_call(
    assembler: TranscriptAssembler,
    conversation_id: str,
    node_id: str | None,
    item_id: str,
) -> dict[str, Any]:
    operations = []
    if node_id:
        snapshot = assembler.snapshot(conversation_id, node_id)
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


def _continuation_permission_mode(plan: Any, action: str) -> str:
    if action == "approve":
        return str(plan.previous_permission_mode or "modify_only")
    return "plan"


async def _plan_action_stream(
    *,
    conversation_id: str,
    node_id: str,
    first_patch: dict[str, Any],
    run: RunRecord,
    chat_manager: ChatManager,
    run_manager: RunManager,
    assembler: TranscriptAssembler,
    permission_mode: str,
) -> AsyncIterator[str]:
    yield _format_sse_data(first_patch)
    patch_session = assembler.patch_session(run.to_dict())
    final_status = RunStatus.COMPLETED
    final_error: str | None = None
    try:
        async for chunk in chat_manager.send_message_stream(
            conversation_id=conversation_id,
            content="",
            parent_node_id=node_id,
            focus_new_node=False,
            tool_permission_mode=permission_mode,
            hidden_user_message=True,
            suppress_user_message=True,
            append_to_existing_node=True,
            run_id=run.run_id,
        ):
            chunk_status = str(
                getattr(chunk.get("status"), "value", chunk.get("status")) or ""
            )
            payload = build_run_event_data(chunk, run_manager)
            if payload is not None:
                persisted = await run_manager.append_event(run.run_id, payload)
                if persisted is not None:
                    patch = patch_session.feed(persisted)
                    if patch is not None:
                        yield _format_sse_data(patch)
            if chunk_status == "error":
                final_status = RunStatus.FAILED
                final_error = str(chunk.get("error") or "")
            elif chunk_status in {"stopped", "cancelled", "interrupted"}:
                final_status = RunStatus.CANCELLED
    except BaseException as exc:
        final_status = RunStatus.CANCELLED if isinstance(exc, (asyncio.CancelledError, GeneratorExit)) else RunStatus.FAILED
        final_error = None if final_status == RunStatus.CANCELLED else str(exc) or exc.__class__.__name__
        await run_manager.finish_run(run.run_id, final_status, final_error)
        raise
    await run_manager.finish_run(run.run_id, final_status, final_error)
    patch_session.restore(run_manager.timeline_snapshot(run.run_id))
    patch = patch_session.restored_patch()
    if patch is not None:
        yield _format_sse_data(patch)
    yield _format_sse_data("[DONE]")


def _create_plan_action_run(
    run_manager: RunManager,
    *,
    conversation_id: str,
    node_id: str,
    action: str,
    source_run_id: str | None,
    provider_id: str,
    model_id: str,
    permission_mode: str,
    continuation_message: Message,
):
    return run_manager.create_run(
        conversation_id=conversation_id,
        kind=RunKind.CHAT,
        anchor_node_id=node_id,
        target_node_id=node_id,
        created_by_run_id=source_run_id,
        summary=f"plan {action}",
        metadata={
            "provider_id": provider_id,
            "model_id": model_id,
            "permission_mode": permission_mode,
            "task_context_mode": "attached",
        },
        initial_records=[canonical_run_record("message_committed", {
            "message_id": str(continuation_message["id"]),
            "role": "user",
            "content": run_manager.stored_text(str(continuation_message["content"])),
            "audience": "model",
            "created_at": time(),
        })],
    )


async def _start_plan_action_response(
    *,
    conversation_id: str,
    plan_id: str,
    action: str,
    plan: Any,
    call: dict[str, Any],
    continuation_message: Message,
    item_id: str,
    ledger: PlanLedger,
    chat_manager: ChatManager,
    run_manager: RunManager,
    assembler: TranscriptAssembler,
) -> StreamingResponse:
    node_id = str(call.get("node_id") or plan.blocking_node_id or "")
    if not node_id:
        raise KeyError("node_id")
    permission_mode = _continuation_permission_mode(plan, action)
    provider_id = str(call.get("provider_id") or "")
    model_id = str(call.get("model_id") or "")
    if not provider_id or not model_id:
        raise ValueError("plan source run is missing model route")
    run = await _create_plan_action_run(
        run_manager,
        conversation_id=conversation_id,
        node_id=node_id,
        action=action,
        source_run_id=call.get("run_id") or plan.blocking_run_id,
        provider_id=provider_id,
        model_id=model_id,
        permission_mode=permission_mode,
        continuation_message=continuation_message,
    )
    if action == "approve":
        await ledger.update_approved_run_id(
            conversation_id=conversation_id,
            plan_id=plan_id,
            approved_run_id=run.run_id,
        )
    first_patch = _patch_for_tool_call(
        assembler,
        conversation_id,
        node_id,
        item_id,
    )
    return StreamingResponse(
        _plan_action_stream(
            conversation_id=conversation_id,
            node_id=node_id,
            first_patch=first_patch,
            run=run,
            chat_manager=chat_manager,
            run_manager=run_manager,
            assembler=assembler,
            permission_mode=permission_mode,
        ),
        media_type="text/event-stream",
    )


@router.get("/conversations/{conversation_id}/plans/current")
async def get_current_plan(
    conversation_id: str,
    node_id: str | None = None,
    ledger: PlanLedger = Depends(get_plan_ledger),
) -> dict[str, Any]:
    plan = await ledger.get_active_or_awaiting(conversation_id, node_id)
    return {"plan": plan.to_dict() if plan is not None else None}


@router.post("/conversations/{conversation_id}/plans/{plan_id}/answer")
async def answer_plan_question(
    conversation_id: str,
    plan_id: str,
    body: PlanAnswerRequest,
    ledger: PlanLedger = Depends(get_plan_ledger),
    persistence: SQLitePersistence = Depends(get_persistence),
    assembler: TranscriptAssembler = Depends(get_transcript_assembler),
    chat_manager: ChatManager = Depends(get_chat_manager),
    run_manager: RunManager = Depends(get_run_manager),
):
    try:
        plan = await ledger.get_plan(conversation_id, plan_id)
        if plan is None:
            raise PlanNotFoundError(plan_id)
        call = _tool_call_for_plan(persistence, conversation_id, body.tool_call_id)
        await ledger.answer_question(
            conversation_id=conversation_id,
            plan_id=plan_id,
            tool_call_id=body.tool_call_id,
            answers=body.answers,
        )
        continuation_message = _write_plan_action_result(
            call,
            {
                "plan_id": plan_id,
                "status": "answered",
                "answers": body.answers,
            },
        )
        return await _start_plan_action_response(
            conversation_id=conversation_id,
            plan_id=plan_id,
            action="answer",
            plan=plan,
            call=call,
            continuation_message=continuation_message,
            item_id=f"plan-question:{call['id']}",
            ledger=ledger,
            chat_manager=chat_manager,
            run_manager=run_manager,
            assembler=assembler,
        )
    except PlanNotFoundError as exc:
        raise HTTPException(status_code=404, detail="plan not found") from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="plan tool call not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/conversations/{conversation_id}/plans/{plan_id}/approve")
async def approve_plan(
    conversation_id: str,
    plan_id: str,
    body: PlanActionRequest,
    ledger: PlanLedger = Depends(get_plan_ledger),
    persistence: SQLitePersistence = Depends(get_persistence),
    assembler: TranscriptAssembler = Depends(get_transcript_assembler),
    chat_manager: ChatManager = Depends(get_chat_manager),
    run_manager: RunManager = Depends(get_run_manager),
):
    try:
        plan = await ledger.get_plan(conversation_id, plan_id)
        if plan is None:
            raise PlanNotFoundError(plan_id)
        call = _tool_call_for_plan(persistence, conversation_id, body.tool_call_id)
        await ledger.approve_plan(conversation_id=conversation_id, plan_id=plan_id, tool_call_id=body.tool_call_id)
        continuation_message = _write_plan_action_result(
            call,
            {
                "plan_id": plan_id,
                "status": "approved",
            },
        )
        return await _start_plan_action_response(
            conversation_id=conversation_id,
            plan_id=plan_id,
            action="approve",
            plan=plan,
            call=call,
            continuation_message=continuation_message,
            item_id=f"plan-approval:{call['id']}",
            ledger=ledger,
            chat_manager=chat_manager,
            run_manager=run_manager,
            assembler=assembler,
        )
    except PlanNotFoundError as exc:
        raise HTTPException(status_code=404, detail="plan not found") from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="plan tool call not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/conversations/{conversation_id}/plans/{plan_id}/reject")
async def reject_plan(
    conversation_id: str,
    plan_id: str,
    body: PlanRejectRequest,
    ledger: PlanLedger = Depends(get_plan_ledger),
    persistence: SQLitePersistence = Depends(get_persistence),
    assembler: TranscriptAssembler = Depends(get_transcript_assembler),
    chat_manager: ChatManager = Depends(get_chat_manager),
    run_manager: RunManager = Depends(get_run_manager),
):
    try:
        plan = await ledger.get_plan(conversation_id, plan_id)
        if plan is None:
            raise PlanNotFoundError(plan_id)
        call = _tool_call_for_plan(persistence, conversation_id, body.tool_call_id)
        await ledger.reject_plan(
            conversation_id=conversation_id,
            plan_id=plan_id,
            tool_call_id=body.tool_call_id,
        )
        continuation_message = _write_plan_action_result(
            call,
            {
                "plan_id": plan_id,
                "status": "rejected",
                "feedback": body.feedback,
            },
        )
        return await _start_plan_action_response(
            conversation_id=conversation_id,
            plan_id=plan_id,
            action="reject",
            plan=plan,
            call=call,
            continuation_message=continuation_message,
            item_id=f"plan-approval:{call['id']}",
            ledger=ledger,
            chat_manager=chat_manager,
            run_manager=run_manager,
            assembler=assembler,
        )
    except PlanNotFoundError as exc:
        raise HTTPException(status_code=404, detail="plan not found") from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="plan tool call not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
