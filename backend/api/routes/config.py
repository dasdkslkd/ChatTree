# backend/api/routes/config.py
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from html import escape
from pathlib import Path
from typing import Dict, Any, Optional, List, Literal
from uuid import uuid4
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from ...core.capabilities.bootstrap import build_runtime_config_with_plugin_mcp
from ...core.agents import AgentMailbox, AgentRuntime
from ...core.auth import subscription as sub_mod
from ...core.config.config import (
    Config, ModelRetryConfig, cfg,
    DEFAULT_SUBAGENT_CONCURRENCY_LIMIT, is_configured_model, normalize_model_transport,
)
from ...core.model.model_manager import ModelManager
from ...core.projects import detect_tool_path, normalize_dev_environment, normalize_projects_config
from ...core.persistence import SQLitePersistence, SQLitePlanRepository, SQLiteTaskRepository
from ...core.plans import PlanLedger
from ...core.notifications import TaskNotificationService
from ...core.tasks import ActiveTaskService
from ...core.tools.orchestrator import ToolOrchestrator
from ...core.tools.agent_tools import register_agent_management_tools
from ...core.tools.plan_tools import register_plan_tools
from ...core.tools.task_tools import register_task_tools
from ...core.tools.security.approval import ApprovalManager
from ...core.tools.security.logical_sandbox import LogicalSandbox
from ...core.tools.security.permissions import PermissionEngine
from ...core.tools.tool_manager import ToolManager
from ...core.tools.memory import MemoryTool
from ...core.command_runtime import CommandExecutor
from ..dependencies import get_config_manager, get_tool_manager

router = APIRouter()


class MemoryConfigUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class ConversationTitleModelSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    provider_id: Optional[str] = Field(default=None, min_length=1)
    model_id: Optional[str] = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_model_selection(self):
        if self.model_id is not None and self.provider_id is None:
            raise ValueError("选择标题模型前请先指定供应商")
        return self


class SubagentConfigUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: Optional[str] = Field(default=None, min_length=1)
    model_id: Optional[str] = Field(default=None, min_length=1)
    compact_threshold: Optional[int] = Field(default=None, strict=True, gt=0)

    @model_validator(mode="after")
    def validate_model_selection(self):
        if (self.provider_id is None) != (self.model_id is None):
            raise ValueError("子代理供应商和模型必须同时设置，或同时留空以跟随主模型")
        return self


class SupervisionConfigUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timed_review: bool = Field(default=True, strict=True)
    review_interval_seconds: int = Field(default=300, strict=True, ge=1)


class ExperimentalConfigUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    supervision: SupervisionConfigUpdateRequest = Field(default_factory=SupervisionConfigUpdateRequest)
    dialogue_history_only: bool = Field(default=False, strict=True)


class ConfigUpdateRequest(BaseModel):
    default_provider: Optional[str] = None
    default_model: Optional[str] = None
    default_reasoning_effort: Optional[str] = None
    default_thinking_enabled: Optional[bool] = None
    conversation_title_model: Optional[ConversationTitleModelSelection] = None
    context_window: Optional[Literal[200_000, 400_000, 600_000]] = None
    model_transport: Optional[Dict[str, float]] = None
    model_retries: Optional[ModelRetryConfig] = None
    provider_configs: Optional[Dict[str, Dict[str, Any]]] = None
    tools: Optional[Dict[str, Any]] = None
    projects: Optional[Dict[str, Dict[str, Any]]] = None
    dev_environment: Optional[Dict[str, Any]] = None
    memory: Optional[MemoryConfigUpdateRequest] = None
    subagent: Optional[SubagentConfigUpdateRequest] = None
    experimental: Optional[ExperimentalConfigUpdateRequest] = None

    @field_validator('provider_configs')
    @classmethod
    def validate_subagent_limits(cls, providers):
        if providers:
            for provider in providers.values():
                limit = provider.get('max_concurrent_subagents')
                if 'max_concurrent_subagents' in provider and (type(limit) is not int or limit < 1):
                    raise ValueError('子代理并发上限必须是大于 0 的整数')
        return providers


class AddProviderRequest(BaseModel):
    id: str
    name: str
    base_url: str = ""
    api_key: str = ""
    max_concurrent_subagents: int = Field(default=DEFAULT_SUBAGENT_CONCURRENCY_LIMIT, strict=True, ge=1)
    auth: Optional[Dict[str, Any]] = None
    models: List[str] = Field(default_factory=list)
    hidden_models: List[str] = Field(default_factory=list)
    enabled: bool = False
    organization: str = ""
    project: str = ""
    models_url_override: str = ""
    custom_user_agent: str = ""


class SubscriptionLoginRequest(BaseModel):
    subscription: str
    enterprise_domain: Optional[str] = None
    redirect_uri: str = ""


class SubscriptionPollRequest(BaseModel):
    subscription: str
    handle: Dict[str, Any]


class CliImportRequest(BaseModel):
    subscription: str


def _provider_config_without_default_model(conf: Dict[str, Any]) -> Dict[str, Any]:
    cleaned = dict(conf)
    cleaned.pop("default_model", None)
    return cleaned


def _sync_runtime_managers(app, config_data: Dict[str, Any], model_manager, tool_manager: ToolManager) -> None:
    memory_store = getattr(app.state, 'memory_store', None)
    if memory_store is not None and tool_manager._enabled:
        tool_manager.register(MemoryTool(memory_store))
    app.state.model_manager = model_manager
    app.state.tool_manager = tool_manager
    chat_manager = getattr(app.state, 'chat_manager', None)
    capability_registry = getattr(app.state, 'capability_registry', None)
    if capability_registry is None and chat_manager is not None:
        capability_registry = getattr(chat_manager, 'capability_registry', None)
    if capability_registry is not None:
        app.state.capability_registry = capability_registry

    run_manager = getattr(app.state, 'run_manager', None)
    old_orchestrator = getattr(app.state, 'tool_orchestrator', None)
    approval_manager = getattr(app.state, 'approval_manager', None) or getattr(
        old_orchestrator,
        'approval_manager',
        None,
    )
    if approval_manager is None:
        approval_manager = ApprovalManager()
    app.state.approval_manager = approval_manager

    logical_sandbox = LogicalSandbox.for_config(config_data, Path.cwd())
    if old_orchestrator:
        old_orchestrator.tool_manager = tool_manager
        old_orchestrator.permission_engine = PermissionEngine.default()
        old_orchestrator.approval_manager = approval_manager
        old_orchestrator.logical_sandbox = logical_sandbox
        tool_orchestrator = old_orchestrator
    else:
        tool_orchestrator = ToolOrchestrator(
            tool_manager=tool_manager,
            permission_engine=PermissionEngine.default(),
            approval_manager=approval_manager,
            logical_sandbox=logical_sandbox,
            run_manager=run_manager,
        )
        app.state.tool_orchestrator = tool_orchestrator

    if chat_manager is not None:
        chat_manager.model_manager = model_manager
        chat_manager.tool_manager = tool_manager
        chat_manager.tool_orchestrator = tool_orchestrator
        chat_manager.capability_registry = capability_registry
    subagent_executor = getattr(app.state, 'subagent_executor', None)
    if run_manager is not None:
        run_manager.subagent_concurrency_limits = {
            provider_id: provider.get('max_concurrent_subagents', DEFAULT_SUBAGENT_CONCURRENCY_LIMIT)
            for provider_id, provider in config_data.get('provider', {}).items()
        }
    plan_ledger = getattr(app.state, 'plan_ledger', None)
    if plan_ledger is None:
        plan_repository = getattr(app.state, 'plan_repository', None)
        persistence = getattr(app.state, 'persistence', None)
        if persistence is None:
            config_manager = getattr(app.state, 'config_manager', None)
            config_path = getattr(config_manager, 'config_path', None)
            home = Path(config_path).parent if config_path else None
            persistence = SQLitePersistence(home)
            persistence.initialize()
            app.state.persistence = persistence
        if plan_repository is None:
            plan_repository = SQLitePlanRepository(persistence)
            app.state.plan_repository = plan_repository
        plan_ledger = PlanLedger(repository=plan_repository)
        app.state.plan_ledger = plan_ledger
    task_service = getattr(app.state, 'task_service', None)
    task_notification_service = getattr(app.state, 'task_notification_service', None)
    if task_service is None:
        persistence = getattr(app.state, 'persistence', None)
        task_repository = SQLiteTaskRepository(persistence) if persistence is not None else None
        task_service = ActiveTaskService(repository=task_repository)
        app.state.task_service = task_service
    if task_notification_service is None:
        persistence = getattr(app.state, 'persistence', None)
        if persistence is not None:
            task_notification_service = TaskNotificationService(persistence)
            app.state.task_notification_service = task_notification_service
    if run_manager is not None:
        run_manager.task_service = task_service
        task_service.run_manager = run_manager
    if chat_manager is not None:
        chat_manager.task_service = task_service
        chat_manager.plan_ledger = plan_ledger
    command_executor = getattr(app.state, 'command_executor', None)
    if command_executor is None and run_manager is not None:
        command_executor = CommandExecutor(run_manager, task_service=task_service)
        app.state.command_executor = command_executor
    elif command_executor is not None and hasattr(command_executor, "__dict__"):
        command_executor.task_service = task_service
    tool_manager.command_executor = command_executor
    agent_mailbox = getattr(app.state, 'agent_mailbox', None)
    if agent_mailbox is None:
        agent_mailbox = AgentMailbox()
        app.state.agent_mailbox = agent_mailbox
    if subagent_executor is not None:
        subagent_executor.chat_manager = chat_manager
        subagent_executor.capability_registry = capability_registry
        subagent_executor.mailbox = agent_mailbox
    workflow_manager = getattr(app.state, 'workflow_manager', None)
    if workflow_manager is not None and subagent_executor is not None:
        workflow_manager.subagent_executor = subagent_executor
        workflow_manager.mailbox = agent_mailbox
    agent_runtime = getattr(app.state, 'agent_runtime', None)
    wait_agent_timeout = float(config_data.get("tools", {}).get("wait_agent_timeout_seconds", 900.0))
    if (
        agent_runtime is None
        and run_manager is not None
        and subagent_executor is not None
        and capability_registry is not None
    ):
        agent_runtime = AgentRuntime(
            run_manager=run_manager,
            mailbox=agent_mailbox,
            subagent_executor=subagent_executor,
            workflow_manager=workflow_manager,
            capability_registry=capability_registry,
            task_service=task_service,
            task_notification_service=task_notification_service,
            default_wait_timeout_seconds=wait_agent_timeout,
        )
        app.state.agent_runtime = agent_runtime
    elif agent_runtime is not None:
        agent_runtime.run_manager = run_manager
        agent_runtime.mailbox = agent_mailbox
        agent_runtime.subagent_executor = subagent_executor
        agent_runtime.workflow_manager = workflow_manager
        agent_runtime.capability_registry = capability_registry
        agent_runtime.task_service = task_service
        agent_runtime.task_notification_service = task_notification_service
        agent_runtime.default_wait_timeout_seconds = wait_agent_timeout
    if workflow_manager is not None:
        workflow_manager.agent_runtime = agent_runtime
    register_agent_management_tools(
        tool_manager,
        agent_runtime=agent_runtime,
    )
    register_plan_tools(tool_manager, plan_ledger)
    register_task_tools(tool_manager, task_service)
    execution = getattr(app.state, "conversation_execution", None)
    if execution is not None:
        from ...core.tools.goal_tools import register_goal_tools
        from ...core.tools.supervision_tools import SuperviseTool
        register_goal_tools(tool_manager, execution)
        tool_manager.register(SuperviseTool())


def _runtime_config_for_app(app, config_data: Dict[str, Any]) -> Dict[str, Any]:
    capability_registry = getattr(app.state, 'capability_registry', None)
    if capability_registry is None:
        chat_manager = getattr(app.state, 'chat_manager', None)
        capability_registry = getattr(chat_manager, 'capability_registry', None)
    if capability_registry is None:
        return config_data
    return build_runtime_config_with_plugin_mcp(config_data, capability_registry)


@router.get("/config", response_model=Dict[str, Any])
async def get_config(config_manager: Config = Depends(get_config_manager)):
    """获取配置"""
    try:
        config_manager.data = config_manager._load_config()
        cfg.data = config_manager.data
        return config_manager.data
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/tools/mcp/status", response_model=Dict[str, Any])
async def get_mcp_status(tool_manager: ToolManager = Depends(get_tool_manager)):
    """获取 MCP 运行时状态"""
    try:
        return await tool_manager.describe_inventory_async()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/tools/builtin/web/status", response_model=Dict[str, Any])
async def get_builtin_web_status(
    config_manager: Config = Depends(get_config_manager),
    tool_manager: ToolManager = Depends(get_tool_manager),
):
    """获取内置联网工具配置和 SearXNG 可用性"""
    tools = config_manager.data.get("tools") or {}
    builtin = tools.get("builtin") or {}
    web_search = tools.get("web_search") or builtin.get("web_search") or {}
    searxng = web_search.get("searxng") or web_search.get("searxng_config") or {}
    enabled = (
        tools.get("enabled", True) is not False
        and builtin.get("enabled", True) is not False
        and web_search.get("enabled", True) is not False
    )
    configured_url = str(searxng.get("searxng_url") or "http://localhost:8888").rstrip("/")
    result: Dict[str, Any] = {
        "enabled": enabled,
        "searxng_url": configured_url,
        "available": False,
        "status_code": None,
        "error": None,
    }
    if not enabled:
        result["error"] = "web_search is disabled"
        return result
    url = await tool_manager.resolve_web_search_url()
    if url is None:
        result["error"] = (
            f"SearXNG 不可用：{configured_url} 不可达，且未在 bundled tools/searxng 或 PATH 找到可启动的实例"
        )
        return result
    result["searxng_url"] = url
    result["available"] = True
    return result


@router.post("/tools/builtin/web/restart", response_model=Dict[str, Any])
async def restart_builtin_web(
    tool_manager: ToolManager = Depends(get_tool_manager),
):
    """重启内置联网工具的 SearXNG 子进程（读最新代理/配置生效）"""
    try:
        restarted = await tool_manager.restart_web_search()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    if not restarted:
        raise HTTPException(status_code=409, detail="未发现被管理的 SearXNG 实例")
    return {"restarted": True}


@router.post("/tools/mcp/servers/{server_name}/connect", response_model=Dict[str, Any])
async def connect_mcp_server(
    server_name: str,
    tool_manager: ToolManager = Depends(get_tool_manager),
):
    """连接或重连指定 MCP Server"""
    try:
        return await tool_manager.connect_mcp_server(server_name)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"MCP Server {server_name} 不存在")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/tools/mcp/servers/{server_name}/disconnect", response_model=Dict[str, Any])
async def disconnect_mcp_server(
    server_name: str,
    tool_manager: ToolManager = Depends(get_tool_manager),
):
    """断开指定 MCP Server 的运行时连接"""
    try:
        return await tool_manager.disconnect_mcp_server(server_name)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"MCP Server {server_name} 不存在")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/config", response_model=Dict[str, str])
async def update_config(
    request: ConfigUpdateRequest,
    http_request: Request,
    config_manager: Config = Depends(get_config_manager)
):
    """更新配置"""
    title_model = request.conversation_title_model
    previous_title_model = config_manager.data.get("conversation_title_model") or {}
    if title_model is not None and (provider_id := title_model.provider_id) and (
        provider_id != previous_title_model.get("provider_id")
        or title_model.model_id != previous_title_model.get("model_id")
    ):
        provider = (request.provider_configs or {}).get(provider_id, config_manager.get_provider_config(provider_id))
        if not provider or not provider.get("enabled") or (
            title_model.model_id and not is_configured_model(provider, title_model.model_id)
        ):
            raise HTTPException(status_code=400, detail="请从已启用的供应商中选择已配置的标题模型")
    try:
        rebuild_runtime = (
            bool(request.provider_configs)
            or request.tools is not None
            or request.projects is not None
        )
        if request.provider_configs:
            for provider, conf in request.provider_configs.items():
                config_manager.data['provider'][provider] = _provider_config_without_default_model(conf)
        if request.tools is not None:
            config_manager.data['tools'] = request.tools
        if request.projects is not None:
            config_manager.data['projects'] = normalize_projects_config(request.projects)
        if request.dev_environment is not None:
            config_manager.data['dev_environment'] = normalize_dev_environment(request.dev_environment)
        if request.memory is not None:
            config_manager.data['memory'] = {'enabled': request.memory.enabled}
        if request.subagent is not None:
            config_manager.data['subagent'] = request.subagent.model_dump()
        if request.experimental is not None:
            experimental = config_manager.data.setdefault('experimental', {})
            if 'dialogue_history_only' in request.experimental.model_fields_set:
                experimental['dialogue_history_only'] = request.experimental.dialogue_history_only
            if 'supervision' in request.experimental.model_fields_set:
                experimental.setdefault('supervision', {}).update(
                    request.experimental.supervision.model_dump(exclude_unset=True)
                )
        if request.model_transport is not None:
            config_manager.data['model_transport'] = normalize_model_transport({
                **config_manager.data['model_transport'],
                **request.model_transport,
            })
        if request.model_retries is not None:
            retries = config_manager.data.setdefault('model_retries', {})
            for stage, limits in request.model_retries.model_dump(exclude_unset=True).items():
                retries[stage] = {**retries.get(stage, {}), **limits}
        if request.default_provider is not None:
            config_manager.data['default_provider'] = request.default_provider
        if request.default_model is not None:
            config_manager.data['default_model'] = request.default_model
        if 'default_reasoning_effort' in request.model_fields_set:
            config_manager.data['default_reasoning_effort'] = request.default_reasoning_effort
        if 'default_thinking_enabled' in request.model_fields_set:
            config_manager.data['default_thinking_enabled'] = request.default_thinking_enabled
        if 'conversation_title_model' in request.model_fields_set:
            config_manager.data['conversation_title_model'] = title_model.model_dump() if title_model else None
        if 'context_window' in request.model_fields_set:
            config_manager.data['context_window'] = request.context_window
        config_manager.save()

        # 同步全局配置与运行中的模型管理器
        config_manager.data = config_manager._load_config()
        cfg.data = config_manager.data

        if request.experimental is not None and 'supervision' in request.experimental.model_fields_set:
            execution = getattr(http_request.app.state, 'conversation_execution', None)
            if execution is not None and execution.supervision is not None:
                for conversation_id in {run['conversation_id'] for run in execution.run_manager.list_active()} | set(execution.supervision._watches):
                    if execution.supervision.role(conversation_id) == 'executor':
                        execution.supervision.watch(conversation_id)

        if not rebuild_runtime:
            tool_manager = getattr(http_request.app.state, 'tool_manager', None)
            if tool_manager is not None:
                tool_manager._config = config_manager.data
            return {"message": "配置已更新"}

        model_manager = ModelManager()
        old_tool_manager = getattr(http_request.app.state, 'tool_manager', None)
        if old_tool_manager:
            await old_tool_manager.close()
        runtime_config = _runtime_config_for_app(http_request.app, config_manager.data)
        tool_manager = ToolManager(runtime_config)
        await tool_manager.init()
        _sync_runtime_managers(http_request.app, runtime_config, model_manager, tool_manager)

        return {"message": "配置已更新"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


DEV_ENVIRONMENT_DETECT_TOOLS = ("python", "node", "npm", "git", "java", "go", "cargo", "uv")


@router.get("/config/dev-environment/detected", response_model=Dict[str, Any])
async def get_dev_environment_detected():
    """检测系统 PATH 中已存在的常用开发工具，作为配置默认值。"""
    return {tool: detect_tool_path(tool) or None for tool in DEV_ENVIRONMENT_DETECT_TOOLS}


@router.post("/config/providers", response_model=Dict[str, str])
async def add_provider(
    request: AddProviderRequest,
    http_request: Request,
    config_manager: Config = Depends(get_config_manager)
):
    """添加新提供商"""
    try:
        provider_id = request.id.strip()
        if not provider_id:
            raise HTTPException(status_code=400, detail="提供商ID不能为空")

        # 检查是否已存在
        if provider_id in config_manager.data.get('provider', {}):
            raise HTTPException(status_code=409, detail=f"提供商 {provider_id} 已存在")

        new_config = {
            'name': request.name,
            'base_url': request.base_url,
            'api_key': request.api_key,
            'max_concurrent_subagents': request.max_concurrent_subagents,
            'models': request.models,
            'hidden_models': request.hidden_models,
            'enabled': request.enabled,
            'organization': request.organization,
            'project': request.project,
            'models_url_override': request.models_url_override,
            'custom_user_agent': request.custom_user_agent,
        }
        if request.auth:
            new_config['auth'] = request.auth
        config_manager.add_provider(provider_id, new_config)

        # 同步
        config_manager.data = config_manager._load_config()
        cfg.data = config_manager.data

        model_manager = ModelManager()
        old_tool_manager = getattr(http_request.app.state, 'tool_manager', None)
        if old_tool_manager:
            await old_tool_manager.close()
        runtime_config = _runtime_config_for_app(http_request.app, config_manager.data)
        tool_manager = ToolManager(runtime_config)
        await tool_manager.init()
        _sync_runtime_managers(http_request.app, runtime_config, model_manager, tool_manager)

        return {"message": f"提供商 {provider_id} 已添加"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/config/providers/{provider_id}", response_model=Dict[str, str])
async def delete_provider(
    provider_id: str,
    http_request: Request,
    config_manager: Config = Depends(get_config_manager)
):
    """删除提供商"""
    try:
        if not config_manager.delete_provider(provider_id):
            raise HTTPException(status_code=404, detail=f"提供商 {provider_id} 不存在")

        # 同步
        config_manager.data = config_manager._load_config()
        cfg.data = config_manager.data

        model_manager = ModelManager()
        old_tool_manager = getattr(http_request.app.state, 'tool_manager', None)
        if old_tool_manager:
            await old_tool_manager.close()
        runtime_config = _runtime_config_for_app(http_request.app, config_manager.data)
        tool_manager = ToolManager(runtime_config)
        await tool_manager.init()
        _sync_runtime_managers(http_request.app, runtime_config, model_manager, tool_manager)

        return {"message": f"提供商 {provider_id} 已删除"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── 订阅式 provider：OAuth 登录、模型发现、额度查询 ────────────────────────
@router.post("/config/providers/{provider_id}/auth/login")
async def start_provider_login(
    provider_id: str,
    request: SubscriptionLoginRequest,
    config_manager: Config = Depends(get_config_manager),
):
    """启动订阅登录，返回浏览器授权地址或设备码。"""
    try:
        pc = config_manager.data.get("provider", {}).get(provider_id)
        if pc is None:
            raise HTTPException(status_code=404, detail=f"提供商 {provider_id} 不存在")
        host_id = ""
        if request.subscription == "chatgpt":
            host_id = config_manager.data.setdefault("chatgpt_host_id", f"urn:uuid:{uuid4()}")
            config_manager.save()
        handle = await sub_mod.start_login(
            request.subscription,
            enterprise_domain=request.enterprise_domain,
            provider_id=provider_id,
            auth=pc.get("auth") if (pc.get("auth") or {}).get("subscription") == "chatgpt" else {},
            host_id=host_id, redirect_uri=request.redirect_uri,
        )
        return handle
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/config/providers/{provider_id}/auth/poll")
async def poll_provider_login(
    provider_id: str,
    request: SubscriptionPollRequest,
    config_manager: Config = Depends(get_config_manager),
):
    """轮询登录结果；成功则写入 cfg.data['provider'][id]['auth']。"""
    try:
        auth = await sub_mod.poll_login(request.subscription, request.handle, provider_id=provider_id)
        if auth is None:
            return {"status": "pending"}
        if provider_id not in config_manager.data.get("provider", {}):
            raise HTTPException(status_code=404, detail=f"提供商 {provider_id} 不存在")
        config_manager.data["provider"][provider_id]["auth"] = auth
        config_manager.save()
        cfg.data = config_manager.data
        return {"status": "ok", "auth": auth}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get(
    "/config/providers/{provider_id}/auth/callback", response_class=Response,
    responses={200: {"content": {"text/html": {"schema": {"type": "string"}}}}},
)
async def complete_chatgpt_login(
    provider_id: str,
    request: Request,
    config_manager: Config = Depends(get_config_manager),
):
    """浏览器回调由启动器转发；随机状态和校验材料由所属服务器验证。"""
    from ...core.auth import chatgpt
    try:
        if provider_id not in config_manager.data.get("provider", {}):
            raise ValueError("授权对应的供应商已不存在")
        auth = await chatgpt.complete_login(provider_id, dict(request.query_params))
        config_manager.data["provider"][provider_id]["auth"] = auth
        config_manager.save()
        cfg.data = config_manager.data
        message = "授权完成，可以返回 ChatTree。" if chatgpt.PLAN_SCOPE in auth["scopes"] else "登录完成，尚未允许使用订阅额度。请返回 ChatTree 继续授权。"
        status = 200
    except Exception as exc:
        message, status = str(exc), 400
    return HTMLResponse(
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>ChatGPT 授权</title><main style="max-width:36rem;margin:15vh auto;padding:2rem;font-family:system-ui">'
        f'<h1>ChatGPT 授权</h1><p>{escape(message)}</p></main></html>',
        status_code=status, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.post("/config/providers/{provider_id}/auth/cancel")
async def cancel_provider_login(provider_id: str, request: SubscriptionPollRequest):
    if request.subscription == "chatgpt":
        from ...core.auth import chatgpt
        chatgpt.cancel_login(provider_id, request.handle)
    return {"status": "ok"}


@router.post("/config/providers/{provider_id}/auth/cli-import")
async def import_cli_credentials(
    provider_id: str,
    request: CliImportRequest,
    config_manager: Config = Depends(get_config_manager),
):
    """从 Claude 命令行工具的本地凭据文件导入。"""
    try:
        auth = await sub_mod.read_cli_credentials(request.subscription)
        if auth is None:
            raise HTTPException(status_code=404, detail="未找到 CLI 凭据")
        if provider_id not in config_manager.data.get("provider", {}):
            raise HTTPException(status_code=404, detail=f"提供商 {provider_id} 不存在")
        config_manager.data["provider"][provider_id]["auth"] = auth
        config_manager.save()
        cfg.data = config_manager.data
        return {"status": "ok", "auth": auth}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/config/providers/{provider_id}/quota")
async def get_provider_quota(
    provider_id: str,
    config_manager: Config = Depends(get_config_manager),
):
    """查询订阅 provider 的额度。"""
    pc = config_manager.data.get("provider", {}).get(provider_id) or {}
    auth = pc.get("auth") or {}
    if not auth.get("subscription"):
        raise HTTPException(status_code=400, detail="非订阅 provider，不支持额度查询")
    try:
        return await sub_mod.query_quota(auth)
    except sub_mod.SubscriptionError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/config/providers/{provider_id}/models/refresh")
async def refresh_provider_models(
    provider_id: str,
    config_manager: Config = Depends(get_config_manager),
):
    """强制刷新 provider 的模型列表（订阅 provider 走 OAuth 模型端点）。"""
    pc = config_manager.data.get("provider", {}).get(provider_id) or {}
    auth = pc.get("auth") or {}
    try:
        if auth.get("subscription"):
            models = await sub_mod.fetch_models(auth, provider_id=provider_id)
            ids = [m["id"] for m in models]
        else:
            from ...core.model.providers.model_fetch import fetch_models
            models = fetch_models(
                base_url=pc.get("base_url", ""),
                api_key=pc.get("api_key", ""),
                models_url_override=pc.get("models_url_override"),
                custom_user_agent=pc.get("custom_user_agent"),
            )
            ids = [m["id"] for m in models]
        if ids or auth.get("subscription") == "chatgpt":
            pc["models"] = ids
            config_manager.save()
            cfg.data = config_manager.data
        return {"models": ids}
    except sub_mod.SubscriptionError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
