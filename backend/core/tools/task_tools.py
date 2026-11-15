from __future__ import annotations

import json
from copy import deepcopy
from typing import Any, Dict, Optional

from backend.core.tasks import (
    ActiveTaskConflictError,
    ActiveTaskNotFoundError,
    ActiveTaskService,
    TaskContextMode,
    TaskLifecycleStatus,
    TaskOutcome,
    TaskStateSnapshot,
    TaskStepStatus,
    normalize_context_mode,
)

from .base import BaseTool
from .task_contract import SET_TASK_STEP_DESCRIPTION


TASK_TOOL_NAMES = {"create_task", "set_task_step", "cancel_task"}
TASK_BOUND_RUN_TOOL_NAMES = {"shell", "agent"}


def filter_task_tools_for_context(
    tools: list[Dict[str, Any]],
    mode: TaskContextMode | str,
    *,
    has_active_task: bool,
    allow_task_replacement: bool = False,
    read_only: bool = False,
) -> list[Dict[str, Any]]:
    attached = normalize_context_mode(mode) == TaskContextMode.ATTACHED
    filtered: list[Dict[str, Any]] = []
    for tool in tools:
        name = str((tool.get("function") or {}).get("name") or "")
        if name in TASK_TOOL_NAMES:
            if not attached or read_only:
                continue
            if has_active_task and name == "create_task" and not allow_task_replacement:
                continue
            if not has_active_task and name != "create_task":
                continue
        if name not in TASK_BOUND_RUN_TOOL_NAMES or (attached and has_active_task and not read_only):
            filtered.append(tool)
            continue
        filtered_tool = deepcopy(tool)
        parameters = (filtered_tool.get("function") or {}).get("parameters") or {}
        properties = parameters.get("properties")
        if isinstance(properties, dict):
            properties.pop("step", None)
        required = parameters.get("required")
        if isinstance(required, list):
            parameters["required"] = [item for item in required if item != "step"]
        filtered.append(filtered_tool)
    return filtered


def _runtime_context(kwargs: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    value = kwargs.get("_runtime_context")
    return value if isinstance(value, dict) else None


def _json(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _error(error_type: str, message: str) -> str:
    return _json({"error": {"type": error_type, "message": message}})


def _task_outcome_dict(outcome: TaskOutcome) -> dict[str, Any]:
    return outcome.public_dict()


class ActiveTaskTool(BaseTool):
    def __init__(self, task_service: ActiveTaskService) -> None:
        self._task_service = task_service

    def _context(self, kwargs: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        context = _runtime_context(kwargs)
        if context and context.get("task_conversation_id") and context["task_conversation_id"] != context["conversation_id"]:
            # 监督者维护绑定执行对话的任务；运行编号仍属于侧栏，不能作为主对话的外键证据。
            return {**context, "conversation_id": context["task_conversation_id"], "run_id": None}
        return context

    def _validate_context(self, context: Optional[Dict[str, Any]]) -> Optional[str]:
        if context is None:
            return _error(
                "missing_runtime_context",
                "This tool must be called from an active ChatTree conversation run.",
            )
        if not str(context.get("conversation_id") or ""):
            return _error("invalid_arguments", "conversation_id is required")
        try:
            mode = normalize_context_mode(context.get("task_context_mode"))
        except ValueError:
            return _error("invalid_runtime_context", "invalid task context mode")
        if mode != TaskContextMode.ATTACHED:
            return _error("task_context_disabled", "Task context is detached for this branch.")
        return None

    def _validate_task_version(self, context: Dict[str, Any]) -> Optional[str]:
        if not str(context.get("task_generation_id") or ""):
            return _error("task_context_stale", "The active task was not present in this model context.")
        if context.get("task_revision") is None:
            return _error("task_context_stale", "The active task revision is missing from this model context.")
        return None


class CreateTaskTool(ActiveTaskTool):
    @property
    def name(self) -> str:
        return "create_task"

    @property
    def description(self) -> str:
        return (
            "Create the conversation's single active task with concrete ordered steps. "
            "The hierarchy has only two levels: stage -> concrete step. Group steps by their stage label; do not add intermediate groups or nest steps. "
            "In supervised mode this is the bound executor's plan. Set replace=true to atomically revise an existing plan, "
            "including its completed prefix and resume position. Supply evidence for retained completed or blocked steps; "
            "the first unfinished step is the current position. Read the latest plan first. "
            "Pause any running bound step before replanning. This changes the plan, not the persistent goal or its budget."
        )

    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "title": {"type": "string", "description": "Short task title."},
                "detail": {"type": "string", "description": "Optional task detail."},
                "replace": {"type": "boolean", "description": "Explicitly revise the active plan using the task version from this model context; otherwise creation rejects an existing task."},
                "steps": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 64,
                    "description": "Ordered task steps.",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "title": {"type": "string"},
                            "detail": {"type": "string"},
                            "stage": {"type": "string", "description": "Major phase containing this concrete step."},
                            "status": {"type": "string", "enum": ["pending", "blocked", "completed"], "description": "For replanning: preserve verified completed work or reopen it as pending. New plans start pending."},
                            "evidence": {"type": "string", "description": "Required for completed or blocked steps when replanning; retain valid prior evidence and explain rework in detail."},
                        },
                        "required": ["title"],
                    },
                },
            },
            "required": ["title", "steps"],
        }

    async def execute(self, **kwargs) -> str:
        context = self._context(kwargs)
        invalid = self._validate_context(context)
        if invalid:
            return invalid
        assert context is not None
        replacing = bool(kwargs.get("replace", False))
        if replacing:
            stale = self._validate_task_version(context)
            if stale:
                return stale
        try:
            task = await self._task_service.create_task(
                conversation_id=str(context["conversation_id"]),
                title=str(kwargs.get("title") or ""),
                detail=str(kwargs.get("detail") or ""),
                steps=kwargs.get("steps") if isinstance(kwargs.get("steps"), list) else [],
                created_by_run_id=str(context.get("run_id") or "") or None,
                tool_call_id=str(context.get("tool_call_id") or "") or None,
                replace_existing=replacing,
                expected_generation=context.get("task_generation_id"),
                expected_revision=context.get("task_revision"),
            )
        except ValueError as exc:
            return _error("invalid_arguments", str(exc))
        except ActiveTaskNotFoundError as exc:
            return _error("active_task_not_found", str(exc))
        except ActiveTaskConflictError as exc:
            return _error("task_context_stale" if replacing else "active_task_exists", str(exc))
        return _json({
            "status": "active",
            "task": task.public_dict(),
            "task_outcome": _task_outcome_dict(TaskOutcome(
                kind="task_replanned" if replacing else "task_created",
                task_status=TaskLifecycleStatus.ACTIVE,
                task_snapshot=TaskStateSnapshot.from_task(task),
            )),
        })


class SetTaskStepTool(ActiveTaskTool):
    @property
    def name(self) -> str:
        return "set_task_step"

    @property
    def description(self) -> str:
        return SET_TASK_STEP_DESCRIPTION

    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "step": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "One-based step number shown in the active task.",
                },
                "status": {
                    "type": "string",
                    "enum": [TaskStepStatus.COMPLETED.value, TaskStepStatus.BLOCKED.value],
                },
                "evidence": {
                    "type": "string",
                    "description": "Concise completion evidence or blocking reason.",
                },
            },
            "required": ["step", "status", "evidence"],
        }

    async def execute(self, **kwargs) -> str:
        context = self._context(kwargs)
        invalid = self._validate_context(context)
        if invalid:
            return invalid
        assert context is not None
        stale = self._validate_task_version(context)
        if stale:
            return stale
        try:
            result = await self._task_service.set_step_result(
                conversation_id=str(context["conversation_id"]),
                step=kwargs.get("step"),
                status=str(kwargs.get("status") or ""),
                evidence_summary=str(kwargs.get("evidence") or ""),
                evidence_run_id=str(context.get("run_id") or "") or None,
                expected_generation=str(context.get("task_generation_id") or "") or None,
                expected_revision=(
                    int(context["task_revision"])
                    if context.get("task_revision") is not None
                    else None
                ),
            )
        except ActiveTaskNotFoundError as exc:
            return _error("active_task_not_found", str(exc))
        except ActiveTaskConflictError as exc:
            return _error("task_context_stale", str(exc))
        except ValueError as exc:
            return _error("invalid_arguments", str(exc))
        return _json(result.public_dict())


class CancelTaskTool(ActiveTaskTool):
    @property
    def name(self) -> str:
        return "cancel_task"

    @property
    def description(self) -> str:
        return "Cancel and remove the conversation's active task."

    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "Why the task is being abandoned.",
                },
            },
            "required": ["reason"],
        }

    async def execute(self, **kwargs) -> str:
        context = self._context(kwargs)
        invalid = self._validate_context(context)
        if invalid:
            return invalid
        assert context is not None
        stale = self._validate_task_version(context)
        if stale:
            return stale
        current_task = await self._task_service.get_active_task(str(context["conversation_id"]))
        try:
            cancelled = await self._task_service.cancel_task(
                conversation_id=str(context["conversation_id"]),
                reason=str(kwargs.get("reason") or ""),
                expected_generation=str(context.get("task_generation_id") or "") or None,
                expected_revision=(
                    int(context["task_revision"])
                    if context.get("task_revision") is not None
                    else None
                ),
            )
        except ActiveTaskNotFoundError as exc:
            return _error("active_task_not_found", str(exc))
        except ActiveTaskConflictError as exc:
            return _error("task_context_stale", str(exc))
        except ValueError as exc:
            return _error("invalid_arguments", str(exc))
        return _json({
            "cancelled": cancelled,
            "task": None,
            "task_outcome": _task_outcome_dict(TaskOutcome(
                kind="task_cancelled",
                task_status=TaskLifecycleStatus.CANCELLED,
                task_snapshot=(
                    TaskStateSnapshot.from_task(current_task)
                    if current_task is not None
                    else None
                ),
            )),
        })


def register_task_tools(tool_manager: Any, task_service: ActiveTaskService) -> None:
    register = getattr(tool_manager, "register", None)
    if not callable(register):
        return
    for tool in (
        CreateTaskTool(task_service),
        SetTaskStepTool(task_service),
        CancelTaskTool(task_service),
    ):
        register(tool)
