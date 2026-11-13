from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any, Dict, List, Literal, Optional
from time import time

from pydantic import BaseModel

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from backend.api.dependencies import (
    get_chat_manager,
    get_command_executor,
    get_run_manager,
    get_subagent_executor,
    get_transcript_assembler,
    get_workflow_manager,
)
from backend.core.agents import SubagentExecutor
from backend.core.chat.chat_manager import ChatManager
from backend.core.config.config import cfg
from backend.core.perf import get_profiler
from backend.core.runs import RunManager, canonical_run_event
from backend.core.runs.types import FINISHED_RUN_STATUSES
from backend.core.runs.public import public_run_dict
from backend.core.transcript import TranscriptAssembler
from backend.core.workflows import WorkflowManager
from .run_control import stop_run_tree

router = APIRouter()


def _format_sse_data(payload: Dict[str, Any] | str) -> str:
    if payload == "[DONE]":
        return "data: [DONE]\n\n"
    import json
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def _subscribed_run_events(
    run_manager: RunManager,
    run_id: str,
    from_revision: int,
):
    subscription = run_manager.subscribe(run_id, from_revision)
    heartbeat_seconds = float(cfg.data["model_transport"]["sse_heartbeat_seconds"])
    pending: asyncio.Task | None = None
    try:
        while True:
            if pending is None:
                pending = asyncio.create_task(anext(subscription))
            done, _ = await asyncio.wait({pending}, timeout=heartbeat_seconds)
            if not done:
                yield None
                continue
            try:
                yield pending.result()
            except StopAsyncIteration:
                break
            finally:
                pending = None
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            with suppress(asyncio.CancelledError):
                await pending
        await subscription.aclose()


def _public_run_payload(run: Dict[str, Any], run_manager: RunManager) -> Dict[str, Any]:
    item = public_run_dict(run)
    kind = str(run.get("kind") or "")
    if kind not in {"command", "workflow"}:
        return item
    snapshot = run_manager.timeline_snapshot(str(item.get("run_id") or ""))
    state = snapshot.get("state")
    if not isinstance(state, dict):
        raise RuntimeError("run timeline snapshot state is missing")
    timeline: Dict[str, Any] = {"revision": int(snapshot.get("revision") or 0)}
    if kind == "command":
        timeline["command_output"] = dict(state.get("command_output") or {})
    else:
        timeline["workflow_phases"] = list(state.get("workflow_phases") or [])
        timeline["workflow_logs"] = list(state.get("workflow_logs") or [])
    if isinstance(state.get("run_result"), dict):
        timeline["run_result"] = dict(state["run_result"])
    item["timeline"] = timeline
    return item


async def _subscribe_sse(
    run_manager: RunManager,
    transcript_assembler: TranscriptAssembler,
    run_id: str,
    from_revision: int = 0,
    include_transcript: bool = True,
):
    profiler = get_profiler()
    emitted = 0
    run = run_manager.get_run(run_id)
    if run is None:
        return
    patch_session = transcript_assembler.patch_session(run) if include_transcript else None

    def project_child(payload: Dict[str, Any]) -> Dict[str, Any] | None:
        if payload.get("event_type", payload.get("record_type")) != "child_run_started":
            return None
        child_run_id = str(payload.get("child_run_id") or "")
        if not child_run_id:
            raise RuntimeError("child_run_started event is missing child_run_id")
        record_index = payload.get("record_index")
        if not isinstance(record_index, int):
            raise RuntimeError("child_run_started event is missing record_index")
        discovered_run = run_manager.get_run(child_run_id)
        if discovered_run is None:
            raise RuntimeError(f"child run is unavailable: {child_run_id}")
        return {
            "type": "run_discovered",
            "source_run_id": run_id,
            "record_index": record_index,
            "run": public_run_dict(discovered_run),
        }

    # 详情模式恢复正文快照；仅状态模式只恢复子运行和生命周期，不构造正文投影。
    snapshot = run_manager.timeline_snapshot(run_id) if include_transcript else None
    records = run_manager.read_records(run_id, 0)
    next_record = len(records)
    cursor = max(0, int(from_revision or 0), int(run.get("stream_revision") or 0))
    finished = run.get("status") in {status.value for status in FINISHED_RUN_STATUSES}
    for payload in records:
        discovery = project_child(payload)
        if discovery is not None:
            emitted += 1
            yield _format_sse_data(discovery)
    if patch_session is not None:
        patch_session.restore(snapshot)
        patch = patch_session.restored_patch()
        if patch is not None:
            profiler.mark("sse.first_event", run_id=run_id, route="runs")
            emitted += 1
            yield _format_sse_data(patch)
    else:
        yield _format_sse_data({"type": "run_updated", "run": run})

    if not finished:
        terminal_received = False
        with profiler.span("sse.subscribe", run_id=run_id, from_revision=cursor, route="runs"):
            async for payload in _subscribed_run_events(run_manager, run_id, cursor):
                if payload is None:
                    yield ": keepalive\n\n"
                    continue
                terminal_received = payload.get("event_type") == "run_finished"
                discovery = project_child(payload)
                if discovery is not None:
                    stream_event = discovery
                elif patch_session is not None:
                    stream_event = patch_session.feed(payload)
                elif payload["event_type"] in {
                    "run_status_changed", "run_anchor_bound", "run_target_bound",
                    "run_cancellation_parent_updated", "permission_mode_changed", "run_finished",
                }:
                    stream_event = {"type": "run_updated", "run": run_manager.get_run(run_id)}
                else:
                    stream_event = None
                if stream_event is not None:
                    emitted += 1
                    yield _format_sse_data(stream_event)
        if not terminal_received:
            # 快照发出后、订阅登记前已提交终态时，瞬态缓存可能已回收。
            for payload in run_manager.read_records(run_id, next_record):
                discovery = project_child(payload)
                if discovery is not None:
                    emitted += 1
                    yield _format_sse_data(discovery)
            if patch_session is not None:
                snapshot = run_manager.timeline_snapshot(run_id)
                patch_session.restore(snapshot)
                stream_event = patch_session.restored_patch()
            else:
                stream_event = {"type": "run_updated", "run": run_manager.get_run(run_id)}
            if stream_event is not None:
                emitted += 1
                yield _format_sse_data(stream_event)
    profiler.mark("sse.done", run_id=run_id, route="runs", emitted_events=emitted)
    yield _format_sse_data("[DONE]")


async def _subscribe_run_transcript_sse(
    run_manager: RunManager,
    transcript_assembler: TranscriptAssembler,
    run_id: str,
    from_revision: int,
):
    run = run_manager.get_run(run_id)
    if run is None:
        return
    finished_status_values = {status.value for status in FINISHED_RUN_STATUSES}
    finished = run.get("status") in finished_status_values
    final_revision = int(
        transcript_assembler.run_snapshot(
            run, run_manager.read_records(run_id, 0)
        )["revision"]
        if finished
        else run.get("stream_revision") or 0
    )
    if finished and from_revision == final_revision:
        yield _format_sse_data("[DONE]")
        return
    if finished:
        raise RuntimeError("completed run transcript requires a snapshot")

    history = run_manager.read_events(run_id, 0)
    session = transcript_assembler.run_patch_session(
        run, from_revision,
        initial_records=run_manager.read_records(run_id, 0)[:2],
    )
    session.prime([
        event
        for event in history
        if int(event.get("stream_revision") or 0) < from_revision
    ])

    def render(payload: dict[str, Any]) -> str:
        latest = run_manager.get_run(run_id) or run
        if payload.get("event_type") == "run_finished" and payload.get("status"):
            latest = {**latest, "status": payload["status"]}
        return _format_sse_data(session.feed(payload, run=latest))

    async for payload in _subscribed_run_events(run_manager, run_id, from_revision):
        if payload is None:
            yield ": keepalive\n\n"
            continue
        yield render(payload)
    yield _format_sse_data("[DONE]")


@router.get("/runs/active", response_model=List[Dict[str, Any]])
async def list_active_runs(
    conversation_id: Optional[str] = None,
    run_manager: RunManager = Depends(get_run_manager),
):
    runs = []
    for run in run_manager.list_active(conversation_id):
        if run_manager.repository.is_conversation_deleted(str(run["conversation_id"])):
            continue
        item = _public_run_payload(run, run_manager)
        run_id = item.get("run_id")
        item["node_id"] = item.get("target_node_id")
        item["done"] = False
        if run_id:
            if item.get("kind") == "subagent":
                item["stream_url"] = f"/api/v1/runs/{run_id}/transcript/events"
            else:
                item["stream_url"] = f"/api/v1/runs/{run_id}/events"
        runs.append(item)
    return runs


@router.get("/conversations/{conversation_id}/runs", response_model=List[Dict[str, Any]])
async def list_conversation_runs(
    conversation_id: str,
    run_manager: RunManager = Depends(get_run_manager),
):
    return [_public_run_payload(run, run_manager) for run in run_manager.list_runs(conversation_id)]


@router.get("/runs/{run_id}", response_model=Dict[str, Any])
async def get_run(
    run_id: str,
    run_manager: RunManager = Depends(get_run_manager),
):
    run = run_manager.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="运行不存在")
    return _public_run_payload(run, run_manager)


@router.get("/runs/{run_id}/transcript")
async def get_run_transcript(
    run_id: str,
    run_manager: RunManager = Depends(get_run_manager),
    transcript_assembler: TranscriptAssembler = Depends(get_transcript_assembler),
):
    run = run_manager.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="运行不存在")
    if run.get("kind") != "subagent":
        raise HTTPException(status_code=400, detail="当前仅支持 subagent transcript")
    records = run_manager.read_records(run_id, 0)
    finished = run.get("status") in {status.value for status in FINISHED_RUN_STATUSES}
    events = records if finished else run_manager.read_events(run_id, 0)
    return transcript_assembler.run_snapshot(
        run, events,
        initial_records=None if finished else records[:2],
    )


@router.get("/runs/{run_id}/transcript/events")
async def stream_run_transcript_events(
    run_id: str,
    from_revision: int = 0,
    run_manager: RunManager = Depends(get_run_manager),
    transcript_assembler: TranscriptAssembler = Depends(get_transcript_assembler),
):
    run = run_manager.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="运行不存在")
    if run.get("kind") != "subagent":
        raise HTTPException(status_code=400, detail="当前仅支持 subagent transcript")
    revision = max(0, int(from_revision or 0))
    finished = run.get("status") in {
        status.value for status in FINISHED_RUN_STATUSES
    }
    revision_limit = int(
        transcript_assembler.run_snapshot(
            run, run_manager.read_records(run_id, 0)
        )["revision"]
        if finished
        else run.get("stream_revision") or 0
    )
    if revision > revision_limit:
        raise HTTPException(status_code=409, detail={
            "code": "cursor_ahead",
            "run_id": run_id,
            "requested_revision": revision,
            "snapshot_revision": revision_limit,
        })
    if (
        finished
        and revision < revision_limit
    ):
        raise HTTPException(status_code=409, detail={
            "code": "snapshot_required",
            "run_id": run_id,
            "requested_revision": revision,
            "snapshot_revision": revision_limit,
        })
    return StreamingResponse(
        _subscribe_run_transcript_sse(
            run_manager,
            transcript_assembler,
            run_id,
            revision,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/runs/{run_id}/observe", response_model=Dict[str, Any])
async def observe_run(
    run_id: str,
    run_manager: RunManager = Depends(get_run_manager),
):
    run = run_manager.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="运行不存在")
    if run.get("kind") != "command":
        raise HTTPException(status_code=400, detail="只有 command 运行可以被消费")
    metadata = run.get("metadata") if isinstance(run.get("metadata"), dict) else {}
    if metadata.get("shell_auto_backgrounded") is not True:
        raise HTTPException(status_code=400, detail="只有自动转后台的 command 可以被消费")
    if run.get("status") not in {status.value for status in FINISHED_RUN_STATUSES}:
        raise HTTPException(status_code=409, detail="运行尚未结束")
    observed = await run_manager.mark_observed(run_id, via="side_panel")
    return public_run_dict(observed.to_dict())


@router.get("/runs/{run_id}/events")
async def stream_run_events(
    request: Request,
    run_id: str,
    from_revision: int = 0,
    include_transcript: bool = True,
    run_manager: RunManager = Depends(get_run_manager),
):
    run = run_manager.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="运行不存在")
    if run.get("kind") == "subagent":
        raise HTTPException(
            status_code=400,
            detail="subagent 运行必须使用 run transcript events",
        )
    transcript_assembler = get_transcript_assembler(request)
    return StreamingResponse(
        _subscribe_sse(run_manager, transcript_assembler, run_id, from_revision, include_transcript),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


class PermissionModeUpdate(BaseModel):
    permission_mode: Literal["auto_approve", "full_allow", "modify_only", "ask_always", "plan"]


@router.patch("/runs/{run_id}/permission-mode", response_model=Dict[str, Any])
async def update_run_permission_mode(
    run_id: str,
    body: PermissionModeUpdate,
    run_manager: RunManager = Depends(get_run_manager),
    chat_manager: ChatManager = Depends(get_chat_manager),
):
    run = run_manager.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="运行不存在")
    if run["kind"] != "chat":
        raise HTTPException(status_code=400, detail="只能修改对话运行的权限")
    if run["status"] not in {"queued", "running", "waiting_approval"}:
        raise HTTPException(status_code=409, detail="运行已停止或结束")
    conversation = chat_manager.get_conversation(run["conversation_id"])
    if conversation.metadata.get("supervised"):
        raise HTTPException(status_code=409, detail="监督执行的权限已锁定")
    if body.permission_mode == "plan" and await chat_manager._current_plan(
        run["conversation_id"], run["target_node_id"] or run["anchor_node_id"],
    ) is None:
        raise HTTPException(status_code=409, detail="请通过计划流程进入计划模式")
    if run["metadata"]["permission_mode"] != body.permission_mode:
        event = await run_manager.append_event(run_id, canonical_run_event("permission_mode_changed", {
            "permission_mode": body.permission_mode, "changed_at": time(),
        }))
        if event is None:
            raise HTTPException(status_code=409, detail="运行已结束")
    return _public_run_payload(run_manager.get_run(run_id), run_manager)


@router.post("/runs/{run_id}/stop")
async def stop_run(
    run_id: str,
    run_manager: RunManager = Depends(get_run_manager),
    chat_manager: ChatManager = Depends(get_chat_manager),
    subagent_executor: SubagentExecutor = Depends(get_subagent_executor),
    command_executor: Any = Depends(get_command_executor),
    workflow_manager: WorkflowManager = Depends(get_workflow_manager),
):
    run = run_manager.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="运行不存在")
    await stop_run_tree(
        run_id,
        run_manager=run_manager,
        chat_manager=chat_manager,
        subagent_executor=subagent_executor,
        command_executor=command_executor,
        workflow_manager=workflow_manager,
    )
    return {"detail": "运行已请求停止"}


@router.post("/conversations/{conversation_id}/runs/stop")
async def stop_conversation_runs(
    conversation_id: str,
    run_manager: RunManager = Depends(get_run_manager),
    chat_manager: ChatManager = Depends(get_chat_manager),
    subagent_executor: SubagentExecutor = Depends(get_subagent_executor),
    command_executor: Any = Depends(get_command_executor),
    workflow_manager: WorkflowManager = Depends(get_workflow_manager),
):
    stopped: list[str] = []
    seen: set[str] = set()
    for run in run_manager.list_active(conversation_id):
        run_id = str(run["run_id"])
        stopped.extend(await stop_run_tree(
            run_id,
            run_manager=run_manager,
            chat_manager=chat_manager,
            subagent_executor=subagent_executor,
            command_executor=command_executor,
            workflow_manager=workflow_manager,
            _seen=seen,
        ))
    return {"detail": "会话运行已请求停止", "run_ids": stopped}
