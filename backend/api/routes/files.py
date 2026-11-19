from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from functools import partial
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from backend.api.dependencies import get_config_manager
from backend.api.errors import ApiError
from backend.core.projects import normalize_projects_config
from backend.core.subprocess_utils import subprocess_window_kwargs
from backend.core.workspace import normalize_workspace

router = APIRouter()

_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\/]")
_MAX_TEXT_SIZE = 256 * 1024
_HIDDEN_PREFIXES = (".", "__pycache__", "node_modules")
_HIDDEN_NAMES = {".venv", "venv", ".git", "dist", "build", "__pycache__"}
_PREVIEW_MEDIA_TYPES = {
    ".html": "text/html", ".htm": "text/html", ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".svg": "image/svg+xml", ".ico": "image/x-icon", ".avif": "image/avif",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg",
    ".oga": "audio/ogg", ".opus": "audio/ogg", ".flac": "audio/flac",
    ".m4a": "audio/mp4", ".aac": "audio/aac",
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm",
    ".ogv": "video/ogg", ".mov": "video/quicktime",
}


class OpenFileRequest(BaseModel):
    path: str = Field(min_length=1)


class OpenFileResponse(BaseModel):
    path: str


@router.post("/files/open", response_model=OpenFileResponse)
def open_file(body: OpenFileRequest) -> OpenFileResponse:
    """用系统默认软件打开一个本地文件或目录。"""
    raw = body.path.strip()
    if not (
        os.path.isabs(raw)
        or _WINDOWS_ABSOLUTE.match(raw)
        or "/" in raw
        or "\\" in raw
    ):
        raise ApiError(400, "invalid_file_path", "Path must be absolute or contain a separator", False)
    # 相对路径按服务器工作目录解析
    path = Path(raw).expanduser().resolve()
    if not path.exists():
        raise ApiError(
            404,
            "file_not_found",
            "File or directory does not exist",
            False,
            {"path": str(path)},
        )
    try:
        if sys.platform == "win32":
            os.startfile(str(path))
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except OSError as exc:
        raise ApiError(
            500,
            "open_failed",
            f"Failed to open path: {exc}",
            True,
            {"path": str(path)},
        ) from exc
    return OpenFileResponse(path=str(path))


def _workspace_roots(config_manager) -> list[str] | None:
    """返回当前配置中所有项目 workspace 的根目录列表；无可用项目时返回 None。"""
    projects = normalize_projects_config(getattr(config_manager, "data", None).get("projects"))
    roots: list[str] = []
    for project in projects.values():
        roots.extend(project["roots"])
    return roots or None


def _resolve_project_path(raw: str, config_manager) -> Path:
    """将请求路径解析为绝对路径，并校验其落在某项目 workspace 根目录内。"""
    text = raw.strip()
    path = Path(text).expanduser().resolve()
    roots = [
        Path(root).expanduser().resolve()
        for root in (_workspace_roots(config_manager) or [str(Path.cwd())])
    ]
    if not any(path == root or root in path.parents for root in roots):
        raise ApiError(403, "file_outside_workspace", "Path is outside the project workspace", False, {"path": str(path)})
    return path


@router.get("/files/info")
def file_info(path: str = Query(...), config_manager=Depends(get_config_manager)) -> dict:
    """为侧栏导航解析规范路径，目录和文件沿用相同的工作区边界。"""
    target = _resolve_project_path(path, config_manager)
    if not target.exists():
        raise ApiError(404, "file_not_found", "文件或目录不存在", False, {"path": str(target)})
    return {"path": target.as_posix(), "type": "dir" if target.is_dir() else "file"}


@router.get("/files/list")
async def list_directory(
    path: str = Query(...),
    config_manager=Depends(get_config_manager),
) -> dict:
    """列出目录内容（单层），供文件树懒加载使用。"""
    dir_path = _resolve_project_path(path, config_manager)
    if not dir_path.is_dir():
        raise ApiError(404, "file_not_found", "Directory does not exist", False, {"path": str(dir_path)})
    entries = []
    try:
        for child in dir_path.iterdir():
            name = child.name
            if name.startswith(_HIDDEN_PREFIXES) or name in _HIDDEN_NAMES:
                continue
            entries.append({
                "name": name,
                "type": "dir" if child.is_dir() else "file",
                "size": child.stat().st_size if child.is_file() else 0,
            })
    except OSError as exc:
        raise ApiError(500, "list_failed", f"Failed to list directory: {exc}", True, {"path": str(dir_path)}) from exc
    entries.sort(key=lambda entry: (entry["type"] != "dir", entry["name"].lower()))
    return {"path": str(dir_path), "entries": entries}


@router.get("/files/content")
async def read_file(
    path: str = Query(...),
    config_manager=Depends(get_config_manager),
) -> dict:
    """读取文本文件内容；二进制或超长文件只返回元信息。"""
    file_path = _resolve_project_path(path, config_manager)
    if not file_path.is_file():
        raise ApiError(404, "file_not_found", "File does not exist", False, {"path": str(file_path)})
    size = file_path.stat().st_size
    try:
        with open(file_path, "rb") as handle:
            head = handle.read(8192)
            if b"\x00" in head:
                return {"path": str(file_path), "size": size, "binary": True, "truncated": False, "content": ""}
    except OSError as exc:
        raise ApiError(500, "read_failed", f"Failed to read file: {exc}", True, {"path": str(file_path)}) from exc
    try:
        with open(file_path, "rb") as handle:
            raw = handle.read(_MAX_TEXT_SIZE)
    except OSError as exc:
        raise ApiError(500, "read_failed", f"Failed to read file: {exc}", True, {"path": str(file_path)}) from exc
    return {
        "path": str(file_path),
        "size": size,
        "binary": False,
        "truncated": len(raw) < size,
        "content": raw.decode("utf-8", errors="replace"),
    }


@router.get("/files/preview")
def preview_file(request: Request, path: str = Query(...), config_manager=Depends(get_config_manager)) -> Response:
    """完整读取可预览文件；未修改时不重复传输。"""
    file_path = _resolve_project_path(path, config_manager)
    if not file_path.is_file():
        raise ApiError(404, "file_not_found", "File does not exist", False, {"path": str(file_path)})
    media_type = _PREVIEW_MEDIA_TYPES.get(file_path.suffix.lower())
    if media_type is None:
        raise ApiError(415, "unsupported_preview", "该文件格式不支持预览", False)
    stat = file_path.stat()
    etag = f'"{stat.st_mtime_ns:x}-{stat.st_ctime_ns:x}-{stat.st_size:x}"'
    headers = {
        "ETag": etag,
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        # 直接访问时也不允许工作区网页获得应用的同源权限。
        "Content-Security-Policy": "sandbox",
    }
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return FileResponse(file_path, media_type=media_type, stat_result=stat, headers=headers)


@router.get("/files/diff")
def workspace_diff(
    path: str = Query(...),
    config_manager=Depends(get_config_manager),
) -> dict:
    """读取工作区相对于当前提交的差异，包含暂存与未跟踪文件。"""
    workspace = _resolve_project_path(path, config_manager)
    run = partial(
        subprocess.run,
        cwd=workspace,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **subprocess_window_kwargs(),
    )
    git = ["git", "-c", "core.quotepath=false"]
    try:
        repository = run([*git, "rev-parse", "--is-inside-work-tree"])
        if repository.returncode != 0 or repository.stdout.strip() != b"true":
            return {"path": str(workspace), "is_git_repository": False, "patch": ""}
        head = run([*git, "rev-parse", "--verify", "--quiet", "HEAD"])
        base = "HEAD" if head.returncode == 0 else run([*git, "hash-object", "-t", "tree", "--stdin"], input=b"", check=True).stdout.decode("utf-8").strip()
        options = ["--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "--src-prefix=a/", "--dst-prefix=b/", "--unified=3"]
        tracked = run([*git, "diff", *options, "--relative", base, "--", "."], check=True)
        patches = [tracked.stdout.decode("utf-8", errors="replace")]
        untracked = run([*git, "ls-files", "--others", "--exclude-standard", "-z", "--", "."], check=True)
        for name in untracked.stdout.decode("utf-8").split("\0"):
            if not name:
                continue
            diff = run([*git, "diff", "--no-index", *options, "--", os.devnull, name])
            if diff.returncode not in {0, 1}:
                raise subprocess.CalledProcessError(diff.returncode, diff.args, stderr=diff.stderr)
            patches.append(diff.stdout.decode("utf-8", errors="replace"))
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ApiError(500, "diff_failed", "读取工作区差异失败", True) from exc
    return {"path": str(workspace), "is_git_repository": True, "patch": "\n".join(patches)}


class RenameFileRequest(BaseModel):
    path: str = Field(min_length=1)
    new_name: str = Field(min_length=1)


def _reject_root(path: Path, config_manager) -> None:
    """拒绝删除/重命名任一 workspace 根目录。"""
    for root in (_workspace_roots(config_manager) or []):
        if path == Path(root).expanduser().resolve():
            raise ApiError(403, "protected_root", "Cannot modify a workspace root", False, {"path": str(path)})


@router.post("/files/reveal", response_model=OpenFileResponse)
def reveal_file(body: OpenFileRequest, config_manager=Depends(get_config_manager)) -> OpenFileResponse:
    """在系统文件管理器中定位显示文件或目录。"""
    path = _resolve_project_path(body.path, config_manager)
    if not path.exists():
        raise ApiError(404, "file_not_found", "Path does not exist", False, {"path": str(path)})
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", str(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path.parent)])
    except OSError as exc:
        raise ApiError(500, "reveal_failed", f"Failed to reveal path: {exc}", True, {"path": str(path)}) from exc
    return OpenFileResponse(path=str(path))


@router.post("/files/rename", response_model=OpenFileResponse)
def rename_file(body: RenameFileRequest, config_manager=Depends(get_config_manager)) -> OpenFileResponse:
    """重命名文件或目录（仅改名，不改变父目录）。"""
    path = _resolve_project_path(body.path, config_manager)
    name = body.new_name.strip()
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise ApiError(400, "invalid_name", "Name must be a single non-empty entry name", False)
    if not path.exists():
        raise ApiError(404, "file_not_found", "Path does not exist", False, {"path": str(path)})
    _reject_root(path, config_manager)
    target = path.parent / name
    if target.exists():
        raise ApiError(409, "target_exists", "A path with that name already exists", False, {"path": str(target)})
    try:
        path.rename(target)
    except OSError as exc:
        raise ApiError(500, "rename_failed", f"Failed to rename path: {exc}", True, {"path": str(path)}) from exc
    return OpenFileResponse(path=str(target))


@router.post("/files/delete", response_model=OpenFileResponse)
def delete_file(body: OpenFileRequest, config_manager=Depends(get_config_manager)) -> OpenFileResponse:
    """删除文件或目录（递归）。"""
    path = _resolve_project_path(body.path, config_manager)
    if not path.exists():
        raise ApiError(404, "file_not_found", "Path does not exist", False, {"path": str(path)})
    _reject_root(path, config_manager)
    try:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    except OSError as exc:
        raise ApiError(500, "delete_failed", f"Failed to delete path: {exc}", True, {"path": str(path)}) from exc
    return OpenFileResponse(path=str(path))
