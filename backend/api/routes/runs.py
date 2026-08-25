from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any, Dict, List, Optional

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
from backend.core.runs import RunManager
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
    from_event: int,
):
    subscription = run_manager.subscribe(run_id, from_event)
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


def _public_run_payload(run: Dict[str, Any], command_executor: Any = None) -> Dict[str, Any]:
    item = public_run_dict(run)
    metadata = run.get("metadata") if isinstance(run.get("metadata"), dict) else {}
    if (
        command_executor is not None
        and run.get("kind") == "command"
        and metadata.get("shell_auto_backgrounded") is True
        and "result_observed_at" not in metadata
    ):
        snapshot = command_executor.snapshot(str(item.get("run_id") or ""))
        if snapshot is not None:
            item["command"] = {
                "command": snapshot.get("command"),
                "cwd": snapshot.get("cwd"),
                "stdout": snapshot.get("stdout_tail") or "",
                "stderr": snapshot.get("stderr_tail") or "",
                "exit_code": snapshot.get("exit_code"),
                "duration_seconds": snapshot.get("duration_seconds"),
                "status": snapshot.get("command_status") or snapshot.get("status"),
                "error": snapshot.get("error"),
            }
    return item


async def _subscribe_sse(
    run_manager: RunManager,
    transcript_assembler: TranscriptAssembler,
    run_id: str,
    from_event: int = 0,
):
    profiler = get_profiler()
    emitted = 0
    first_event = True
    patch_session = transcript_assembler.patch_session(run_id)
    run = run_manager.get_run(run_id)
    finished_status_values = {status.value for status in FINISHED_RUN_STATUSES}
    finished = bool(run and run.get("status") in finished_status_values)
    if finished:
        patch = patch_session.feed({
            "type": "run_finished",
            "run_id": run_id,
            "conversation_id": run.get("conversation_id"),
            "target_node_id": run.get("target_node_id") or run.get("anchor_node_id"),
            "status": run.get("status"),
            "error": (run.get("metadata") or {}).get("error"),
        })
        if patch is not None:
            emitted += 1
            yield _format_sse_data(patch)
        profiler.mark("sse.done", run_id=run_id, route="runs", emitted_events=emitted)
        yield _format_sse_data("[DONE]")
        return

    def project(payload: Dict[str, Any]) -> Dict[str, Any] | None:
        event_type = str(payload.get("event_type") or payload.get("type") or "")
        if event_type != "child_run_started":
            return patch_session.feed(payload)
        child = payload.get("child_run")
        if not isinstance(child, dict):
            raise RuntimeError("child_run_started event is missing child_run")
        event_index = payload.get("event_index")
        if not isinstance(event_index, int):
            raise RuntimeError("child_run_started event is missing event_index")
        discovered_run = dict(child)
        discovered_run.setdefault("conversation_id", payload.get("conversation_id"))
        discovered_run.setdefault("created_by_run_id", run_id)
        return {
            "type": "run_discovered",
            "source_run_id": run_id,
            "event_index": event_index,
            "run": public_run_dict(discovered_run),
        }

    with profiler.span("sse.replay", run_id=run_id, from_event=from_event, route="runs"):
        for payload in run_manager.read_events(run_id, 0):
            if int(payload.get("event_index") or 0) >= max(0, int(from_event or 0)):
                break
            event_type = str(payload.get("event_type") or payload.get("type") or "")
            if event_type != "child_run_started":
                patch_session.feed(payload, emit=False)
    with profiler.span("sse.subscribe", run_id=run_id, from_event=from_event, route="runs"):
        async for payload in _subscribed_run_events(run_manager, run_id, from_event):
            if payload is None:
                yield ": keepalive\n\n"
                continue
            if first_event:
                profiler.mark("sse.first_event", run_id=run_id, route="runs")
                first_event = False
            stream_event = project(payload)
            if stream_event is None:
                continue
            emitted += 1
            yield _format_sse_data(stream_event)
    if first_event:
        run = run_manager.get_run(run_id)
        if run and run.get("status") in finished_status_values:
            for payload in run_manager.read_events(run_id, from_event):
                stream_event = project(payload)
                if stream_event is None:
                    continue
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
    final_revision = int(run.get("event_count") or 0)
    if finished and from_revision == final_revision:
        yield _format_sse_data("[DONE]")
        return

    history = run_manager.read_events(run_id, 0)
    if finished:
        indexes = [int(event.get("event_index", -1)) for event in history]
        if indexes != list(range(final_revision)):
            raise RuntimeError(
                f"completed run {run_id} has no continuous in-memory transcript suffix"
            )
    session = transcript_assembler.run_patch_session(run, from_revision)
    session.prime([
        event
        for event in history
        if int(event.get("event_index") or 0) < from_revision
    ])

    def render(payload: dict[str, Any]) -> str:
        latest = run_manager.get_run(run_id) or run
        if payload.get("type") == "run_finished" and payload.get("status"):
            latest = {**latest, "status": payload["status"]}
        return _format_sse_data(session.feed(payload, run=latest))

    if finished:
        for payload in history[from_revision:]:
            yield render(payload)
        yield _format_sse_data("[DONE]")
        return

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
        item = public_run_dict(run)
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
    command_executor: Any = Depends(get_command_executor),
):
    return [_public_run_payload(run, command_executor) for run in run_manager.list_runs(conversation_id)]


@router.get("/runs/{run_id}", response_model=Dict[str, Any])
async def get_run(
    run_id: str,
    run_manager: RunManager = Depends(get_run_manager),
    command_executor: Any = Depends(get_command_executor),
):
    run = run_manager.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="运行不存在")
    return _public_run_payload(run, command_executor)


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
    if run.get("status") in {status.value for status in FINISHED_RUN_STATUSES}:
        timeline_snapshot = run_manager.repository.get_timeline_snapshot(run_id)
        if timeline_snapshot is None:
            raise HTTPException(
                status_code=500,
                detail="finished run is missing its timeline snapshot",
            )
        return transcript_assembler.restored_run_snapshot(run, timeline_snapshot)
    return transcript_assembler.run_snapshot(run, run_manager.read_events(run_id, 0))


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
    event_count = int(run.get("event_count") or 0)
    if revision > event_count:
        raise HTTPException(status_code=409, detail={
            "code": "cursor_ahead",
            "run_id": run_id,
            "requested_revision": revision,
            "snapshot_revision": event_count,
        })
    if (
        run.get("status") in {status.value for status in FINISHED_RUN_STATUSES}
        and revision < event_count
    ):
        raise HTTPException(status_code=409, detail={
            "code": "snapshot_required",
            "run_id": run_id,
            "requested_revision": revision,
            "snapshot_revision": event_count,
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
    from_event: int = 0,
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
        _subscribe_sse(run_manager, transcript_assembler, run_id, from_event),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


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
