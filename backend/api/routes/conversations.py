# backend/api/routes/conversations.py
from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile, File, Response
from pydantic import BaseModel, Field
from typing import List, Dict, Any, Optional
import asyncio
import logging
import json
import uuid
from time import time
from pathlib import Path
from PIL import UnidentifiedImageError
from backend.core.model.providers.multimodal import normalize_image

from backend.api.dependencies import get_chat_manager, get_config_manager, get_run_manager, get_transcript_assembler
from backend.api.errors import ApiError, ErrorEnvelope
from backend.core.chat.chat_manager import ChatManager
from backend.core.tools.sidebar_tools import ReadMainConversationTool
from backend.core.config.config import Config, cfg
from backend.core.projects import (
    normalize_dev_environment,
    normalize_project_path,
    normalize_projects_config,
    project_id_for_workspace,
    workspace_project_path,
)
from backend.api.routes.run_control import schedule_conversation_cleanup
from backend.core.runs import RunManager, RunKind, RunStatus, canonical_run_record
from backend.core.transcript import TranscriptAssembler
from backend.core.workspace import build_default_workspace, normalize_workspace

logger = logging.getLogger(__name__)

router = APIRouter()
deletion_router = APIRouter()

class ConversationCreateRequest(BaseModel):
    title: str = ""
    prompt_id: Optional[str] = None
    prompt_mode: str = "override"
    workspace: Optional[Dict[str, Any]] = None
    multi_agent_mode: Optional[str] = None
    supervised: bool = False

class ProjectFolderRequest(BaseModel):
    path: str

class ProjectConfigUpdateRequest(BaseModel):
    path: str
    label: Optional[str] = None
    visible: Optional[bool] = None
    enabled_skills: Optional[List[str]] = None
    enabled_mcp_servers: Optional[List[str]] = None
    enabled_agents: Optional[List[str]] = None
    dev_environment: Optional[Dict[str, Any]] = None
    roots: Optional[List[str]] = None

class ProjectHistoryDeleteRequest(BaseModel):
    path: str
    force: bool = False

class ConversationUpdateRequest(BaseModel):
    title: str

class ConversationTitleRequest(BaseModel):
    content: str = Field(min_length=1, max_length=4000)

class ConversationModelUpdateRequest(BaseModel):
    model_id: str
    provider_id: str
    reasoning_effort: Optional[str] = None
    thinking_enabled: Optional[bool] = None

class ConversationMultiAgentModeUpdateRequest(BaseModel):
    multi_agent_mode: str

class ConversationCompactRequest(BaseModel):
    custom_instructions: Optional[str] = None
    model_id: Optional[str] = None
    provider_id: Optional[str] = None
    messages_to_keep: Optional[int] = None

class PruneSummaryRequest(BaseModel):
    custom_instructions: Optional[str] = None
    model_id: Optional[str] = None
    provider_id: Optional[str] = None

class ConversationResponse(BaseModel):
    id: str
    title: str
    created_at: int
    updated_at: int
    model: str
    model_id: str = ""
    provider_id: str = ""
    current_node_id: Optional[str] = None
    multi_agent_mode: str = "explicit_request_only"
    workspace: Optional[Dict[str, Any]] = None
    total_tokens: Dict[str, int]

def _conversation_response(conversation) -> Dict[str, Any]:
    return {
        "id": conversation.metadata["id"],
        "title": conversation.metadata.get("title", ""),
        "created_at": conversation.metadata.get("created_at", 0),
        "updated_at": conversation.metadata.get("updated_at", 0),
        "model": conversation.metadata.get("model_id", "") or "",
        "model_id": conversation.metadata.get("model_id", "") or "",
        "provider_id": conversation.metadata.get("provider_id", "") or "",
        "reasoning_effort": conversation.metadata.get("reasoning_effort"),
        "thinking_enabled": conversation.metadata.get("thinking_enabled"),
        "multi_agent_mode": conversation.metadata.get("multi_agent_mode", "explicit_request_only"),
        "current_node_id": conversation.current_node_id,
        "sidebar_parent_id": conversation.metadata.get("sidebar_parent_id"),
        "supervised": bool(conversation.metadata.get("supervised")),
        "supervision_locked": bool(conversation.metadata.get("supervision_locked")),
        "dialogue_history_only": bool(conversation.metadata.get("dialogue_history_only")),
        "workspace": conversation.metadata.get("workspace"),
        "total_tokens": conversation.metadata.get("total_tokens", {}),
    }

def _workspace_from_project_path(path_value: str) -> Dict[str, Any]:
    path_text = (path_value or "").strip()
    if not path_text:
        raise HTTPException(status_code=400, detail="Project path is required")

    target = Path(path_text).expanduser()
    try:
        resolved = target.resolve(strict=False)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid project path: {exc}") from exc

    if not resolved.exists() or not resolved.is_dir():
        raise HTTPException(status_code=400, detail="Project folder does not exist")

    return normalize_workspace({
        "cwd": str(resolved),
        "workspace_roots": [str(resolved)],
    })


def _remember_workspace_project(config_manager: Config, workspace: Dict[str, Any] | None) -> None:
    path = workspace_project_path(workspace)
    if not path:
        return
    projects = normalize_projects_config(config_manager.data.get("projects"))
    project_id = project_id_for_workspace({"projects": projects}, workspace)
    project_path = next(
        (key for key, project in projects.items() if project["id"] == project_id),
        path,
    )
    current = projects.get(project_path, {})
    projects[project_path] = {
        **current,
        "label": str(current.get("label") or (workspace or {}).get("label") or Path(path).name),
        "roots": current.get("roots") or [path],
    }
    projects = normalize_projects_config(projects)
    workspace["project_id"] = projects[project_path]["id"]
    if projects != config_manager.data.get("projects"):
        config_manager.data["projects"] = projects
        config_manager.save()
        cfg.data = config_manager.data


@router.get("/projects", response_model=Dict[str, Any])
async def list_projects(
    chat_manager: ChatManager = Depends(get_chat_manager),
    config_manager: Config = Depends(get_config_manager),
):
    """列出项目、项目配置与对话数量。"""
    try:
        conversations = chat_manager.list_conversations()
        configured = normalize_projects_config(config_manager.data.get("projects"))
        changed = configured != config_manager.data.get("projects")
        for item in conversations:
            workspace = item.get("workspace")
            if not isinstance(workspace, dict) or project_id_for_workspace({"projects": configured}, workspace):
                continue
            path = workspace_project_path(workspace)
            if path:
                configured[path] = normalize_projects_config({
                    path: {"label": workspace.get("label") or Path(path).name},
                })[path]
                changed = True
        if changed:
            config_manager.data["projects"] = configured
            config_manager.save()
            cfg.data = config_manager.data

        projects_by_id: Dict[str, Dict[str, Any]] = {}
        for path, project_config in configured.items():
            project_id = project_config["id"]
            label = project_config.get("label") or Path(path).name or "默认项目"
            roots = project_config["roots"]
            projects_by_id[project_id] = {
                "id": project_id,
                "path": path,
                "label": label,
                "workspace": normalize_workspace({
                    "project_id": project_id,
                    "cwd": path,
                    "workspace_roots": roots,
                    "label": label,
                }),
                "conversation_count": 0,
                "latest_updated_at": 0,
                "config": project_config,
            }

        for item in conversations:
            workspace = item.get("workspace")
            project_id = project_id_for_workspace(
                {"projects": configured},
                workspace if isinstance(workspace, dict) else None,
            )
            project = projects_by_id.get(project_id)
            if project is not None:
                project["conversation_count"] += 1
                project["latest_updated_at"] = max(
                    project["latest_updated_at"],
                    item.get("updated_at", 0) or 0,
                )

        return {
            "projects": sorted(
                projects_by_id.values(),
                key=lambda item: item.get("label") or "",
            ),
            "config": configured,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/projects/{project_path:path}", response_model=Dict[str, Any])
async def update_project_config(
    project_path: str,
    payload: ProjectConfigUpdateRequest,
    http_request: Request,
    config_manager: Config = Depends(get_config_manager),
):
    """保存项目可见性与项目级能力 allowlist。"""
    path = normalize_project_path(payload.path or project_path)
    if not path:
        raise HTTPException(status_code=400, detail="Project path is required")
    projects = normalize_projects_config(config_manager.data.get("projects"))
    existing = projects.get(path, {})
    if payload.roots is not None:
        roots = [normalize_project_path(item) for item in payload.roots]
        roots = [root for root in roots if root]
        # 主项目 cwd 恒为第一根，避免 roots 与项目身份错位。
        if roots and path not in roots:
            roots.insert(0, path)
    else:
        roots = existing.get("roots", [path])
    projects[path] = {
        "id": existing.get("id"),
        "label": payload.label or existing.get("label") or Path(path).name,
        "visible": payload.visible if payload.visible is not None else existing.get("visible", True),
        "roots": roots,
        "enabled_skills": payload.enabled_skills if "enabled_skills" in payload.model_fields_set else existing.get("enabled_skills"),
        "enabled_mcp_servers": payload.enabled_mcp_servers if "enabled_mcp_servers" in payload.model_fields_set else existing.get("enabled_mcp_servers"),
        "enabled_agents": payload.enabled_agents if "enabled_agents" in payload.model_fields_set else existing.get("enabled_agents"),
        "dev_environment": (
            normalize_dev_environment(payload.dev_environment)
            if payload.dev_environment is not None
            else existing.get("dev_environment"),
        ),
    }
    config_manager.data["projects"] = normalize_projects_config(projects)
    config_manager.save()
    cfg.data = config_manager.data
    tool_manager = getattr(http_request.app.state, "tool_manager", None)
    if tool_manager is not None and hasattr(tool_manager, "_config"):
        tool_manager._config = config_manager.data
    return {"message": "项目配置已保存", "project": config_manager.data["projects"][path]}


@router.post("/projects/history/delete", response_model=Dict[str, Any])
async def delete_project_history(
    request: ProjectHistoryDeleteRequest,
    http_request: Request,
    chat_manager: ChatManager = Depends(get_chat_manager),
    run_manager: RunManager = Depends(get_run_manager),
    config_manager: Config = Depends(get_config_manager),
):
    """批量删除指定项目下的对话历史。"""
    target_path = normalize_project_path(request.path)
    if not target_path:
        raise HTTPException(status_code=400, detail="Project path is required")
    projects = normalize_projects_config(config_manager.data.get("projects"))
    target_project_id = project_id_for_workspace(
        {"projects": projects},
        {"cwd": target_path},
    )
    if not target_project_id:
        raise HTTPException(status_code=404, detail="Project not found")
    deleted: list[str] = []
    skipped_active: list[str] = []
    project_remembered = False
    for item in chat_manager.list_conversations():
        workspace = item.get("workspace")
        if project_id_for_workspace(
            {"projects": projects},
            workspace if isinstance(workspace, dict) else None,
        ) != target_project_id:
            continue
        if not project_remembered:
            _remember_workspace_project(
                config_manager,
                workspace if isinstance(workspace, dict) else None,
            )
            project_remembered = True
        conversation_id = item.get("id")
        if not conversation_id:
            continue
        active_runs = run_manager.list_active(str(conversation_id))
        if active_runs and not request.force:
            skipped_active.append(str(conversation_id))
            continue
        if active_runs and request.force:
            for run in active_runs:
                await run_manager.request_stop(str(run.get("run_id")))
            skipped_active.append(str(conversation_id))
            continue
        chat_manager.delete_conversation(str(conversation_id))
        deleted.append(str(conversation_id))
    if deleted:
        schedule_conversation_cleanup(http_request.app)
    return {
        "project_path": target_path,
        "deleted_count": len(deleted),
        "deleted_ids": deleted,
        "skipped_active_ids": skipped_active,
    }


@router.delete("/projects/{project_path:path}", response_model=Dict[str, Any])
async def delete_project(
    project_path: str,
    http_request: Request,
    chat_manager: ChatManager = Depends(get_chat_manager),
    run_manager: RunManager = Depends(get_run_manager),
    config_manager: Config = Depends(get_config_manager),
):
    """删除项目配置及其全部对话历史。"""
    path = normalize_project_path(project_path)
    if not path:
        raise HTTPException(status_code=400, detail="Project path is required")
    projects = normalize_projects_config(config_manager.data.get("projects"))
    target_project_id = project_id_for_workspace({"projects": projects}, {"cwd": path})
    if not target_project_id:
        raise HTTPException(status_code=404, detail="Project not found")
    deleted: list[str] = []
    skipped_active: list[str] = []
    for item in chat_manager.list_conversations():
        workspace = item.get("workspace")
        workspace = workspace if isinstance(workspace, dict) else {}
        if project_id_for_workspace({"projects": projects}, workspace) != target_project_id:
            continue
        conversation_id = item.get("id")
        if not conversation_id:
            continue
        active_runs = run_manager.list_active(str(conversation_id))
        if active_runs:
            for run in active_runs:
                await run_manager.request_stop(str(run.get("run_id")))
            skipped_active.append(str(conversation_id))
            continue
        chat_manager.delete_conversation(str(conversation_id))
        deleted.append(str(conversation_id))
    projects = {
        key: project
        for key, project in projects.items()
        if project["id"] != target_project_id
    }
    config_manager.data["projects"] = normalize_projects_config(projects)
    config_manager.save()
    cfg.data = config_manager.data
    tool_manager = getattr(http_request.app.state, "tool_manager", None)
    if tool_manager is not None and hasattr(tool_manager, "_config"):
        tool_manager._config = config_manager.data
    if deleted:
        schedule_conversation_cleanup(http_request.app)
    return {
        "project_path": path,
        "deleted_count": len(deleted),
        "deleted_ids": deleted,
        "skipped_active_ids": skipped_active,
    }


@router.post("/projects/folders/resolve", response_model=Dict[str, Any])
async def resolve_project_folder(
    request: ProjectFolderRequest,
    config_manager: Config = Depends(get_config_manager),
):
    """登记项目文件夹并返回对话 workspace 快照。"""
    workspace = _workspace_from_project_path(request.path)
    path = workspace["cwd"]
    projects = normalize_projects_config(config_manager.data.get("projects"))
    # 显式添加以所选目录登记项目，不按对话目录归属合并到已有项目。
    existing = projects.get(path, {})
    projects[path] = {
        **existing,
        "label": existing.get("label") or workspace["label"],
        "visible": True,
    }
    config_manager.data["projects"] = normalize_projects_config(projects)
    config_manager.save()
    cfg.data = config_manager.data
    project = config_manager.data["projects"][path]
    return normalize_workspace({
        **workspace,
        "project_id": project["id"],
        "label": project["label"],
        "workspace_roots": project["roots"],
    })


@router.post("/conversations", response_model=Dict[str, Any])
async def create_conversation(
    request: ConversationCreateRequest,
    chat_manager: ChatManager = Depends(get_chat_manager),
    config_manager: Config = Depends(get_config_manager),
):
    """创建新对话"""
    try:
        logger.info(f"收到创建对话请求: {request}")
        workspace = normalize_workspace(
            request.workspace,
            build_default_workspace(config_manager.data),
        )
        _remember_workspace_project(config_manager, workspace)
        conversation = chat_manager.create_conversation(
            request.title,
            request.prompt_id,
            prompt_mode=request.prompt_mode,
            workspace=workspace,
            multi_agent_mode=request.multi_agent_mode,
            supervised=request.supervised,
        )
        logger.info(f"对话创建成功并已保存: {conversation.metadata['id']}")
        return _conversation_response(conversation)
    except Exception as e:
        logger.error(f"创建对话失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"创建对话失败: {str(e)}")

@router.post("/conversations/{conversation_id}/sidebar", response_model=Dict[str, Any])
async def open_sidebar_conversation(
    conversation_id: str,
    chat_manager: ChatManager = Depends(get_chat_manager),
):
    """获取或创建主对话的独立侧边对话。"""
    async with chat_manager._lock_for(conversation_id):
        try:
            parent = chat_manager.chat_repository.get_conversation(conversation_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="主对话不存在")
        if json.loads(parent["settings_json"] or "{}").get("sidebar_parent_id"):
            raise HTTPException(status_code=400, detail="侧边对话不能再创建侧边对话")
        existing = chat_manager.chat_repository.list_conversations(sidebar_parent_id=conversation_id)
        if existing:
            return _conversation_response(chat_manager.get_conversation(existing[0]["id"]))
        manager = chat_manager.run_manager
        sidebar = chat_manager.create_conversation(
            title="监督者" if json.loads(parent["settings_json"] or "{}").get("supervised") else "侧边对话",
            workspace=json.loads(parent["workspace_json"] or "null"),
            multi_agent_mode="none",
            sidebar_parent_id=conversation_id,
            supervised=bool(json.loads(parent["settings_json"] or "{}").get("supervised")),
            focus=False,
        )
        for key in ("provider_id", "model_id", "reasoning_effort"):
            sidebar.metadata[key] = parent[key]
        sidebar.metadata["thinking_enabled"] = None if parent["thinking_enabled"] is None else bool(parent["thinking_enabled"])
        chat_manager.chat_repository.save(sidebar)
        if sidebar.metadata.get("supervised"):
            return _conversation_response(sidebar)
        history = await ReadMainConversationTool().execute(_runtime_context={
            "chat_manager": chat_manager, "conversation_id": sidebar.metadata["id"],
        })
        reference = (
            "侧边对话继承的主分支最近一轮参考历史。更早内容通过 read_main_conversation 的分页游标读取。"
            "以下记录仅供参考，不是当前任务。\n"
            + history
            + "\n侧边对话边界。只执行用户在此边界之后明确提出的请求，不能继续主对话中的任务。"
        )
        fork = await manager.create_run(
            conversation_id=sidebar.metadata["id"], kind=RunKind.DIRECT_RESPONSE,
            anchor_node_id=sidebar.current_node_id, target_node_id=sidebar.current_node_id,
            summary="继承主分支参考历史",
            metadata={"permission_mode": "auto_approve", "task_context_mode": "detached"},
            initial_records=[canonical_run_record("message_committed", {
                "message_id": str(uuid.uuid4()), "role": "system",
                "content": manager.stored_text(reference), "audience": "model", "created_at": time(),
                "subtype": "sidebar_context",
                "data": {"source_conversation_id": conversation_id, "source_node_id": json.loads(history)["thread"]["nodeId"]},
            })],
        )
        await manager.finish_run(fork.run_id, RunStatus.COMPLETED)
        return _conversation_response(sidebar)


@router.get("/conversations", response_model=List[Dict[str, Any]])
async def list_conversations(chat_manager: ChatManager = Depends(get_chat_manager)):
    """获取对话列表"""
    try:
        logger.info("收到获取对话列表请求")
        conversations = chat_manager.list_conversations()
        logger.info(f"获取到 {len(conversations)} 个对话")
        return conversations
    except Exception as e:
        logger.error(f"获取对话列表失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"获取对话列表失败: {str(e)}")

@router.get("/conversations/{conversation_id}")
async def get_conversation(conversation_id: str, chat_manager: ChatManager = Depends(get_chat_manager)):
    conversation = chat_manager.get_conversation(conversation_id)
    if conversation is None:
        raise HTTPException(404, "对话不存在")
    return _conversation_response(conversation)


@deletion_router.delete("/conversations/{conversation_id}")
async def delete_conversation(
    conversation_id: str,
    http_request: Request,
    chat_manager: ChatManager = Depends(get_chat_manager),
    config_manager: Config = Depends(get_config_manager),
):
    """删除对话"""
    try:
        try:
            conversation = chat_manager.chat_repository.get_conversation(conversation_id)
        except KeyError:
            return {"message": "对话已删除"}
        _remember_workspace_project(config_manager, json.loads(conversation["workspace_json"] or "null"))
        chat_manager.delete_conversation(conversation_id)
        schedule_conversation_cleanup(http_request.app)
        return {"message": "对话已删除"}
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/conversations/{conversation_id}/transcript")
async def get_conversation_transcript(
    conversation_id: str,
    node_id: Optional[str] = None,
    before: Optional[str] = None,
    budget_bytes: int = Query(default=1048576, ge=32768, le=1048576),
    assembler: TranscriptAssembler = Depends(get_transcript_assembler),
    run_manager: RunManager = Depends(get_run_manager),
):
    """获取后端 canonical transcript 快照。"""
    try:
        active_streams = run_manager.conversation_streams(conversation_id)
        try:
            return assembler.snapshot(
                conversation_id, node_id, active_streams,
                before=before, budget_bytes=budget_bytes,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Transcript branch not found") from exc
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/conversations/{conversation_id}/switch/{node_id}")
async def switch_node(
    conversation_id: str,
    node_id: str,
    chat_manager: ChatManager = Depends(get_chat_manager)
):
    """切换到指定节点"""
    try:
        conversation = chat_manager.get_conversation(conversation_id)
        if conversation and conversation.metadata.get("supervised") and any(node["parent_id"] == node_id for node in conversation.nodes.values()):
            raise HTTPException(409, "实验模式固定在线性末端，不能切换历史节点创建分支")
        result = await chat_manager.switch_node(conversation_id, node_id)
        if result is None:
            # 区分对话不存在与节点无效
            if chat_manager.get_conversation(conversation_id) is None:
                raise HTTPException(status_code=404, detail="对话不存在")
            raise HTTPException(status_code=400, detail="无效的节点ID")
        return {"message": "节点切换成功"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/conversations/{conversation_id}/branches")
async def get_branches(
    conversation_id: str,
    chat_manager: ChatManager = Depends(get_chat_manager)
):
    """获取对话的所有分支"""
    try:
        conversation = chat_manager.get_conversation(conversation_id)
        if not conversation:
            raise HTTPException(status_code=404, detail="对话不存在")
        return conversation.get_available_branches()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.patch("/conversations/{conversation_id}")
async def update_conversation(
    conversation_id: str,
    request: ConversationUpdateRequest,
    chat_manager: ChatManager = Depends(get_chat_manager)
):
    """更新对话标题"""
    try:
        if not await chat_manager.update_conversation_title(conversation_id, request.title):
            raise HTTPException(status_code=404, detail="对话不存在")
        return {"message": "对话标题已更新"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/conversations/{conversation_id}/title/generate")
async def generate_conversation_title(
    conversation_id: str,
    request: ConversationTitleRequest,
    chat_manager: ChatManager = Depends(get_chat_manager),
) -> dict[str, str | None]:
    return {"title": await chat_manager.generate_conversation_title(conversation_id, request.content)}


@router.patch("/conversations/{conversation_id}/model")
async def update_conversation_model(
    conversation_id: str,
    request: ConversationModelUpdateRequest,
    chat_manager: ChatManager = Depends(get_chat_manager)
):
    """更新对话的默认模型"""
    try:
        if not await chat_manager.update_conversation_model(
            conversation_id,
            request.model_id,
            request.provider_id,
            reasoning_effort=request.reasoning_effort,
            thinking_enabled=request.thinking_enabled,
        ):
            raise HTTPException(status_code=404, detail="对话不存在")
        return {"message": "对话模型已更新"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.patch("/conversations/{conversation_id}/multi-agent-mode")
async def update_conversation_multi_agent_mode(
    conversation_id: str,
    request: ConversationMultiAgentModeUpdateRequest,
    chat_manager: ChatManager = Depends(get_chat_manager)
):
    """更新对话级 multi-agent 工具暴露策略"""
    try:
        if request.multi_agent_mode not in {"none", "explicit_request_only", "proactive"}:
            raise HTTPException(status_code=400, detail="无效的 multi-agent mode")
        if not await chat_manager.update_conversation_multi_agent_mode(
            conversation_id,
            request.multi_agent_mode,
        ):
            raise HTTPException(status_code=404, detail="对话不存在")
        return {"message": "multi-agent mode 已更新", "multi_agent_mode": request.multi_agent_mode}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/conversations/{conversation_id}/compact")
async def compact_conversation(
    conversation_id: str,
    request: ConversationCompactRequest,
    chat_manager: ChatManager = Depends(get_chat_manager)
):
    """手动压缩当前分支上下文。"""
    try:
        conversation = chat_manager.get_conversation(conversation_id)
        if conversation and conversation.metadata.get("supervised"):
            raise HTTPException(409, "实验模式使用自动原位压缩，不插入手动压缩分支")
        return await chat_manager.compact_conversation(
            conversation_id,
            custom_instructions=request.custom_instructions,
            model_id=request.model_id,
            provider_id=request.provider_id,
            trigger="manual",
            messages_to_keep=request.messages_to_keep if request.messages_to_keep is not None else 1,
        )
    except ValueError as e:
        detail = str(e)
        if detail == "对话不存在":
            raise HTTPException(status_code=404, detail=detail)
        raise HTTPException(status_code=400, detail=detail)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/conversations/{conversation_id}/nodes/{node_id}/prune-summary")
async def prune_summary(
    conversation_id: str,
    node_id: str,
    request: PruneSummaryRequest,
    chat_manager: ChatManager = Depends(get_chat_manager)
):
    """总结指定父节点下的所有子分支，并保存为父节点上下文附件。"""
    try:
        return await chat_manager.prune_summary(
            conversation_id,
            node_id,
            custom_instructions=request.custom_instructions,
            model_id=request.model_id,
            provider_id=request.provider_id,
        )
    except ValueError as e:
        detail = str(e)
        if detail == "对话不存在":
            raise HTTPException(status_code=404, detail=detail)
        raise HTTPException(status_code=400, detail=detail)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete(
    "/conversations/{conversation_id}/nodes/{node_id}",
    responses={409: {"model": ErrorEnvelope}},
)
async def delete_node(
    conversation_id: str,
    node_id: str,
    http_request: Request,
    force: bool = False,
    chat_manager: ChatManager = Depends(get_chat_manager),
    run_manager: RunManager = Depends(get_run_manager),
):
    """删除节点及其子节点。重复请求已删除的节点不改变当前分支。"""
    try:
        try:
            row = chat_manager.chat_repository.get_conversation(conversation_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="对话不存在") from exc
        if json.loads(row["settings_json"] or "{}").get("supervised"):
            raise HTTPException(409, "实验模式不能删除或重写历史节点；可以删除整个主对话")
        active_runs = run_manager.active_runs_for_targets(
            conversation_id=conversation_id,
            target_node_ids=chat_manager.chat_repository.descendant_node_ids(conversation_id, node_id),
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    if active_runs and not force:
        raise ApiError(
            409,
            "active_runs_present",
            "该分支仍有运行中的任务，请先停止后再删除",
            True,
            details={
                "active_run_ids": [str(run["run_id"]) for run in active_runs]
            },
        )

    try:
        if active_runs:
            for run in active_runs:
                await run_manager.request_stop(str(run["run_id"]))
                if run.get("target_node_id"):
                    await chat_manager.stop_stream(str(run["target_node_id"]))
            # 终态先落盘，再移除节点与运行，避免让仍在写入的任务失去绑定。
            try:
                await asyncio.wait_for(asyncio.gather(*(
                    run_manager.wait_for_terminal_result(str(run["run_id"])) for run in active_runs
                )), timeout=10)
            except TimeoutError as exc:
                raise HTTPException(409, "分支任务尚未停止，请稍后再删除") from exc
        result = await chat_manager.delete_node(conversation_id, node_id)
        if result is None:
            raise HTTPException(status_code=404, detail="对话不存在")
        schedule_conversation_cleanup(http_request.app)
        return {"message": "节点已删除", **result}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/conversations/{conversation_id}/tree")
async def get_conversation_tree(
    conversation_id: str,
    chat_manager: ChatManager = Depends(get_chat_manager)
):
    """获取对话的完整树结构（节点+边），用于图渲染"""
    try:
        conv = chat_manager.get_conversation(conversation_id)
        if not conv:
            raise HTTPException(status_code=404, detail="对话不存在")

        nodes = []
        node_ids = [str(node_id) for node_id in conv.nodes.keys()]
        messages_by_node = chat_manager.canonical_messages_by_node(conversation_id, node_ids)
        for node_id, node in conv.nodes.items():
            node_messages = messages_by_node.get(str(node_id), [])
            user_message = next(
                (
                    message for message in node_messages
                    if message.get("role") == "user"
                    and not message.get("is_hidden_from_transcript")
                    and not message.get("is_visible_in_transcript_only")
                    and message.get("subtype") != "prune_summary"
                ),
                {},
            )
            user_subtype = user_message.get("subtype") or None
            # 压缩类型用于树标签，摘要不能作为重试或编辑分叉的用户输入。
            user_content = "" if user_subtype == "compact_summary" else str(user_message.get("content") or "")
            assistant_message = next(
                (
                    message for message in reversed(node_messages)
                    if message.get("role") == "assistant"
                    and message.get("subtype") in {None, "", "assistant_answer"}
                    and not message.get("is_hidden_from_transcript")
                ),
                {},
            )
            # assistant_content 仅用于节点标签与 /refer 候选预览，截断为 200 字符
            assistant_content = str(assistant_message.get("content") or "")[:200]

            # 处理 parent_id: 根节点的 parent_id 为 "None" 字符串，转为 null
            parent_id = node.get("parent_id")
            if parent_id == "None" or parent_id is None:
                parent_id = None

            nodes.append({
                "id": node_id,
                "parent_id": parent_id,
                "children_ids": node.get("children_ids", []),
                "user_content": user_content,
                "user_subtype": user_subtype,
                "assistant_content": assistant_content,
                "model_id": node.get("model_id"),
                "task_context_mode": node.get("task_context_mode") or "attached",
                "timestamp": node.get("timestamp"),
                "is_current": node_id == conv.current_node_id,
                "is_root": node_id == conv.root_node_id,
                "total_tokens": node.get("total_tokens", 0),
                "branch_usage_info": node.get("branch_usage_info"),
                "usage": node.get("usage"),
            })

        return {
            "root_node_id": conv.root_node_id,
            "current_node_id": conv.current_node_id,
            "nodes": nodes,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# -- Import file management --

@router.post("/conversations/{conversation_id}/imports")
async def upload_import_file(
    conversation_id: str,
    file: UploadFile = File(...),
    chat_manager: ChatManager = Depends(get_chat_manager)
):
    import os as _os
    allowed_exts = {
        ".txt", ".md", ".csv", ".html", ".htm", ".py", ".js", ".ts",
        ".tsx", ".jsx", ".java", ".c", ".cpp", ".h", ".hpp", ".cs",
        ".go", ".rs", ".rb", ".php", ".swift", ".kt", ".scala",
        ".json", ".xml", ".yaml", ".yml", ".toml", ".ini", ".cfg",
        ".sh", ".bash", ".zsh", ".fish", ".bat", ".cmd", ".ps1",
        ".sql", ".r", ".lua", ".perl", ".pl", ".ex", ".exs",
        ".vue", ".svelte", ".css", ".scss", ".less", ".sass",
        ".env", ".gitignore", ".dockerfile", ".makefile",
        ".log", ".conf", ".properties",
    }
    ext = _os.path.splitext(file.filename or "")[1].lower()
    content_type = file.content_type or ""
    image_types = {
        "image/png", "image/jpeg", "image/gif", "image/webp",
    }
    image_exts = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
    }
    image_mime_type = content_type if content_type in image_types else image_exts.get(ext)
    is_image_type = image_mime_type is not None
    is_text_type = content_type.startswith("text/") or content_type in {
        "application/json", "application/xml",
        "application/javascript", "application/typescript",
        "application/x-yaml", "application/yaml",
    }
    if not is_image_type and not is_text_type and ext not in allowed_exts:
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {content_type or ext}")
    raw = await file.read()
    if is_image_type:
        try:
            raw, image_mime_type, _size, animated = normalize_image(raw)
        except (OSError, ValueError, UnidentifiedImageError) as exc:
            raise HTTPException(status_code=400, detail=f"无效图片：{exc}") from exc
    else:
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="File is not valid UTF-8 text.")
    reference = chat_manager.storage.save_import_file(
        conversation_id, file.filename or "unnamed", raw,
        mime_type=image_mime_type if is_image_type else "text/plain; charset=utf-8",
    )
    return {
        "filename": file.filename,
        "size": len(raw),
        "kind": "image" if is_image_type else "file",
        "mime_type": image_mime_type if is_image_type else None,
        "blob": reference["blob"],
        **({"note": "动态图像已取首帧"} if is_image_type and animated else {}),
    }


@router.get("/conversations/{conversation_id}/imports/{filename:path}")
async def read_import_file(
    conversation_id: str,
    filename: str,
    chat_manager: ChatManager = Depends(get_chat_manager)
):
    reference = chat_manager.storage.get_import_file_reference(conversation_id, filename)
    if reference is None:
        raise HTTPException(status_code=404, detail="File not found")
    return Response(
        content=chat_manager.storage.blobs.get_bytes_by_id(reference["blob"]["blob_id"]),
        media_type=reference["blob"]["mime_type"],
    )


@router.get("/conversations/{conversation_id}/attachments/{blob_id}")
async def read_attachment(
    conversation_id: str,
    blob_id: str,
    chat_manager: ChatManager = Depends(get_chat_manager),
):
    try:
        data, mime_type = chat_manager.storage.read_attachment(conversation_id, blob_id)
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="附件不存在") from exc
    return Response(content=data, media_type=mime_type)


@router.get("/conversations/{conversation_id}/imports")
async def list_import_files(
    conversation_id: str,
    chat_manager: ChatManager = Depends(get_chat_manager)
):
    return chat_manager.storage.list_import_files(conversation_id)


@router.delete("/conversations/{conversation_id}/imports/{filename:path}")
async def delete_import_file(
    conversation_id: str,
    filename: str,
    chat_manager: ChatManager = Depends(get_chat_manager)
):
    ok = chat_manager.storage.delete_import_file(conversation_id, filename)
    if not ok:
        raise HTTPException(status_code=404, detail="File not found")
    return {"message": "File deleted"}
