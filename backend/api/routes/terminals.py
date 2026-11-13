from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from backend.api.errors import ApiError
from backend.core.projects import resolve_dev_environment
from backend.core.terminal import TerminalManager, TerminalSession

router = APIRouter(prefix="/terminals")


class TerminalSize(BaseModel):
    cols: int = Field(default=80, ge=2, le=500)
    rows: int = Field(default=24, ge=1, le=300)


class CreateTerminal(TerminalSize):
    cwd: str | None = None


class TerminalInput(BaseModel):
    data: str = Field(min_length=1, max_length=65536)


class TerminalName(BaseModel):
    name: str = Field(min_length=1, max_length=80)


def _manager(request: Request) -> TerminalManager:
    return request.app.state.terminal_manager


def _session(request: Request, terminal_id: str) -> TerminalSession:
    session = _manager(request).sessions.get(terminal_id)
    if session is None:
        raise ApiError(404, "terminal_not_found", "终端不存在", False)
    return session


@router.get("")
async def list_terminals(request: Request):
    return [session.snapshot() for session in _manager(request).sessions.values()]


@router.post("", status_code=201)
async def create_terminal(body: CreateTerminal, request: Request):
    cwd = Path(body.cwd).expanduser().resolve() if body.cwd else Path.home()
    if not cwd.is_dir():
        raise ApiError(400, "invalid_terminal_directory", "终端工作目录不存在", False)
    env = os.environ.copy()
    config = request.app.state.config_manager.data
    paths = resolve_dev_environment(config, str(cwd))["path_dirs"]
    if paths:
        env["PATH"] = os.pathsep.join([*paths, env.get("PATH", "")])
    try:
        session = await _manager(request).create(str(cwd), body.cols, body.rows, env)
    except (OSError, RuntimeError) as exc:
        raise ApiError(500, "terminal_start_failed", f"无法启动终端：{exc}", False) from exc
    return session.snapshot()


@router.patch("/{terminal_id}")
async def rename_terminal(terminal_id: str, body: TerminalName, request: Request):
    session = _session(request, terminal_id)
    name = body.name.strip()
    if not name:
        raise ApiError(400, "invalid_terminal_name", "终端名称不能为空", False)
    session.name = name
    return session.snapshot()


@router.post("/{terminal_id}/input", status_code=204)
async def terminal_input(terminal_id: str, body: TerminalInput, request: Request):
    try:
        await _session(request, terminal_id).write(body.data)
    except EOFError as exc:
        raise ApiError(409, "terminal_exited", "终端已退出，请新建终端", False) from exc


@router.post("/{terminal_id}/size", status_code=204)
async def terminal_size(terminal_id: str, body: TerminalSize, request: Request):
    try:
        await _session(request, terminal_id).resize(body.cols, body.rows)
    except EOFError as exc:
        raise ApiError(409, "terminal_exited", "终端已退出", False) from exc


@router.delete("/{terminal_id}", status_code=204)
async def close_terminal(terminal_id: str, request: Request):
    _session(request, terminal_id)
    await _manager(request).remove(terminal_id)


@router.get("/{terminal_id}/events")
async def terminal_events(terminal_id: str, request: Request, after: int = Query(default=0, ge=0)):
    session = _session(request, terminal_id)

    async def stream():
        async for event in session.events(after):
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
    })
