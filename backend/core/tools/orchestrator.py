from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from contextlib import suppress
from dataclasses import replace
from inspect import isawaitable
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from backend.core.perf import get_profiler
from backend.core.config.types import Message, Role
from backend.core.runs import RunManager
from backend.core.runs.events import canonical_run_event
from backend.core.tools.security.approval import ApprovalManager, ApprovalRequest
from backend.core.tools.security.command_policy import CommandPolicy, without_windows_launch_paths
from backend.core.tools.security.logical_sandbox import LogicalSandbox, SandboxViolation, is_system_sensitive_path
from backend.core.tools.security.permissions import (
    PermissionContext,
    PermissionDecision,
    PermissionEngine,
    PermissionMode,
    normalize_permission_mode,
)
from backend.core.tools.perf_attrs import summarize_tool_arguments, summarize_tool_result
from backend.core.tools.tool_arguments import normalize_tool_arguments


MUTATING_TOOL_NAME_TOKENS = (
    "write",
    "delete",
    "move",
    "remove",
    "edit",
    "create",
    "mkdir",
    "append",
    "patch",
    "rename",
    "copy",
)

PATH_ARGUMENT_KEYS = {
    "path",
    "file",
    "filepath",
    "file_path",
    "target",
    "destination",
    "dest",
    "output",
    "source",
    "paths",
    "files",
    "cwd",
}

DIRECT_PATH_ARGUMENT_KEYS = PATH_ARGUMENT_KEYS | {
    "directory",
    "dir",
    "folder",
    "root",
    "target_path",
    "source_path",
    "destination_path",
    "working_directory",
}

BUILTIN_CODE_WRITE_TOOLS = {
    "edit",
    "write",
    "patch",
}

COMMAND_TOOL_NAME_TOKENS = {
    "command",
    "shell",
    "bash",
    "powershell",
    "exec",
    "run",
}

COMMAND_ARGUMENT_KEYS = {
    "command",
    "cmd",
    "script",
}


class ToolOrchestrator:
    def __init__(
        self,
        tool_manager: Any,
        permission_engine: PermissionEngine,
        approval_manager: ApprovalManager,
        logical_sandbox: LogicalSandbox,
        run_manager: Optional[RunManager] = None,
    ):
        self.tool_manager = tool_manager
        self.permission_engine = permission_engine
        self.approval_manager = approval_manager
        self.logical_sandbox = logical_sandbox
        self.run_manager = run_manager

    async def execute_tool_call(
        self,
        tool_call: Dict[str, Any],
        conversation_id: str,
        node_id: str,
        emit_event: Optional[Callable[[Dict[str, Any]], Any]] = None,
        workspace: Optional[Dict[str, Any]] = None,
        permission_mode: PermissionMode = "default",
        run_context: Optional[Dict[str, Any]] = None,
        tool_ref: Optional[int] = None,
    ) -> Message:
        name = _tool_name(tool_call)
        arguments = normalize_tool_arguments(
            name,
            _parse_arguments(tool_call.get("function", {}).get("arguments")),
        )
        tool_call_id = str(tool_call.get("id") or "")
        profiler = get_profiler()

        context = PermissionContext(
            conversation_id=conversation_id,
            node_id=node_id,
            tool_call_id=tool_call_id,
            tool_name=name,
            arguments=arguments,
            source="model",
            mode=permission_mode,
            run_id=_run_context_value(run_context, "run_id"),
            run_kind=_run_context_value(run_context, "run_kind"),
            created_by_run_id=_run_context_value(run_context, "created_by_run_id"),
            cancellation_parent_run_id=_run_context_value(run_context, "cancellation_parent_run_id"),
            root_run_id=_run_context_value(run_context, "root_run_id"),
            agent_name=_run_context_value(run_context, "agent_name"),
            task_summary=_run_context_value(run_context, "task_summary"),
        )
        run = self.run_manager.get_run(context.run_id) if self.run_manager and context.run_id else None
        permission_revision = run["stream_revision"] if run else 0

        def evaluate_permission():
            nonlocal permission_mode, context, full_allow
            if run is not None:
                permission_mode = self.run_manager.get_run(context.run_id)["metadata"]["permission_mode"]
            context = replace(context, mode=permission_mode)
            full_allow = normalize_permission_mode(permission_mode) == "full_allow"
            command_decision = None if full_allow else _command_policy_decision(name, arguments)
            if command_decision and command_decision.behavior == "deny":
                return command_decision, False
            decision = self.permission_engine.evaluate(context)
            if full_allow and any(
                is_system_sensitive_path(target)
                for target in _direct_operation_targets(name, arguments, workspace)
            ):
                decision = PermissionDecision("ask", "Direct operation on a system-sensitive directory requires approval")
            command_policy_ask = _command_policy_ask_applies(command_decision, permission_mode)
            if decision.behavior != "deny" and command_policy_ask:
                decision = PermissionDecision(
                    "ask", f"Command approval required: {command_decision.reason}", decision.matched_rules,
                )
            return decision, command_policy_ask

        full_allow = False
        decision, command_policy_ask = evaluate_permission()
        if decision.behavior == "deny":
            return _tool_message(
                name=name, tool_call_id=tool_call_id,
                content=_permission_denied_content(
                    tool_name=name, reason=decision.reason, message="Tool execution requires permission.",
                ),
            )

        session_allow_applies = decision.behavior == "ask" and _session_allow_applies(
            decision,
            self.approval_manager,
            conversation_id,
            name,
            command_policy_ask=command_policy_ask,
        )
        if session_allow_applies and emit_event is not None and tool_ref is not None:
            await _maybe_await(
                emit_event(canonical_run_event("tool_approval", {
                    "ref": tool_ref,
                    "phase": "reused",
                    "scope": "session",
                    "reason": "Session approval grant reused.",
                    "reused_at": time.time(),
                }))
            )

        if decision.behavior == "ask" and not session_allow_applies:
            if emit_event is None or tool_ref is None:
                return _tool_message(
                    name=name,
                    tool_call_id=tool_call_id,
                    content=_permission_denied_content(
                        tool_name=name,
                        reason=f"{decision.reason}; approval UI unavailable",
                        message="Tool execution requires permission.",
                    ),
                )

            approval_request = ApprovalRequest(
                id=str(uuid.uuid4()),
                conversation_id=conversation_id,
                node_id=node_id,
                tool_call_id=tool_call_id,
                tool_name=name,
                arguments_preview=_arguments_preview(arguments),
                risk_level="medium",
                reason=decision.reason,
                suggested_actions=["allow_once", "allow_session", "deny"],
                **_approval_source_payload(run_context),
            )

            async def reconsider_approval():
                subscription = self.run_manager.subscribe(context.run_id, permission_revision)
                try:
                    async for event in subscription:
                        if event["event_type"] != "permission_mode_changed":
                            continue
                        updated, _ = evaluate_permission()
                        if approval_request.status != "pending":
                            return
                        if updated.behavior != "ask":
                            self.approval_manager.decide(
                                approval_request.id,
                                "approve" if updated.behavior == "allow" else "deny",
                                "once",
                            )
                            return
                finally:
                    await subscription.aclose()

            approval_wait_task = self.approval_manager.begin_request(approval_request)
            permission_watch = asyncio.create_task(reconsider_approval()) if run is not None else None
            try:
                await _maybe_await(
                    emit_event(canonical_run_event("tool_approval", {
                        "ref": tool_ref,
                        "phase": "requested",
                        "approval_id": approval_request.id,
                        "risk_level": approval_request.risk_level,
                        "reason": approval_request.reason,
                        "suggested_actions": list(approval_request.suggested_actions),
                        "created_at": approval_request.created_at,
                        **(
                            {"expires_at": approval_request.expires_at}
                            if approval_request.expires_at is not None
                            else {}
                        ),
                    }))
                )
                with profiler.span(
                    "tool.approval_wait",
                    conversation_id=conversation_id,
                    node_id=node_id,
                    run_id=_run_context_value(run_context, "run_id"),
                    tool_name=name,
                ):
                    approval = await approval_wait_task
            except BaseException:
                if not approval_wait_task.done():
                    approval_wait_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await approval_wait_task
                raise
            finally:
                if permission_watch is not None:
                    permission_watch.cancel()
                    with suppress(asyncio.CancelledError):
                        await permission_watch
            await _maybe_await(
                emit_event(canonical_run_event("tool_approval", {
                    "ref": tool_ref,
                    "phase": "resolved",
                    "approval_id": approval_request.id,
                    "decision": approval.status,
                    **(
                        {"scope": approval.scope}
                        if approval.status == "approved" and approval.scope is not None
                        else {}
                    ),
                    "resolved_at": time.time(),
                }))
            )

            if approval.status != "approved":
                return _tool_message(
                    name=name,
                    tool_call_id=tool_call_id,
                    content=_permission_denied_content(
                        tool_name=name,
                        reason=f"Tool approval status: {approval.status}",
                        message="Tool approval was not granted.",
                    ),
                )

        if emit_event is not None and tool_ref is not None:
            await _maybe_await(
                emit_event(canonical_run_event("tool_execution_started", {
                    "ref": tool_ref,
                    "started_at": time.time(),
                }))
            )

        with profiler.span(
            "tool.sandbox_check",
            conversation_id=conversation_id,
            node_id=node_id,
            run_id=_run_context_value(run_context, "run_id"),
            tool_name=name,
        ):
            sandbox = self._sandbox_for_workspace(workspace)
            try:
                if not full_allow:
                    for target in _filesystem_write_targets(
                        name,
                        arguments,
                        include_builtin_relative=workspace is not None,
                    ):
                        sandbox.check_filesystem_write(_resolve_workspace_target(target, workspace))
            except SandboxViolation as exc:
                return _tool_message(
                    name=name,
                    tool_call_id=tool_call_id,
                    content=_permission_denied_content(
                        tool_name=name,
                        reason=str(exc),
                        message="Tool execution violates logical sandbox.",
                    ),
                )

        runtime_context = {
            "conversation_id": conversation_id,
            "node_id": node_id,
            "tool_call_id": tool_call_id,
            "workspace": workspace,
            **(run_context if isinstance(run_context, dict) else {}),
            "permission_mode": permission_mode,
        }
        execute_attrs = {
            "conversation_id": conversation_id,
            "node_id": node_id,
            "run_id": _run_context_value(run_context, "run_id"),
            "tool_name": name,
            "tool_call_id": tool_call_id,
            **summarize_tool_arguments(name, arguments),
        }
        started = time.perf_counter()
        profiler.mark("tool.execute.start", **execute_attrs)
        try:
            content = await _execute_manager_tool(
                self.tool_manager,
                name,
                arguments,
                workspace=workspace,
                runtime_context=runtime_context,
            )
        except Exception as exc:
            profiler.record({
                "type": "span",
                "name": "tool.execute",
                "duration_ms": (time.perf_counter() - started) * 1000.0,
                "attrs": {**execute_attrs, "error_type": type(exc).__name__},
            })
            raise
        profiler.record({
            "type": "span",
            "name": "tool.execute",
            "duration_ms": (time.perf_counter() - started) * 1000.0,
            "attrs": {**execute_attrs, **summarize_tool_result(content)},
        })
        return _tool_message(name=name, tool_call_id=tool_call_id, content=content)

    def _sandbox_for_workspace(self, workspace: Optional[Dict[str, Any]]) -> LogicalSandbox:
        if not workspace:
            return self.logical_sandbox
        return LogicalSandbox(
            workspace_roots=workspace.get("workspace_roots") or [workspace.get("cwd")],
            protected_paths=workspace.get("protected_paths") or [],
        )


def _tool_name(tool_call: Dict[str, Any]) -> str:
    return str(tool_call.get("function", {}).get("name") or "")


def _parse_arguments(raw_arguments: Any) -> Dict[str, Any]:
    if raw_arguments is None or raw_arguments == "":
        return {}
    if isinstance(raw_arguments, dict):
        return raw_arguments
    if isinstance(raw_arguments, str):
        try:
            parsed = json.loads(raw_arguments)
        except json.JSONDecodeError:
            return {"arguments": raw_arguments}
        if isinstance(parsed, dict):
            return parsed
        return {}
    return {}


def _arguments_preview(arguments: Dict[str, Any]) -> str:
    return json.dumps(arguments, ensure_ascii=False, default=str)[:1000]


def _resolve_workspace_target(target: str | Path, workspace: Optional[Dict[str, Any]]) -> str | Path:
    path = Path(str(target)).expanduser()
    if path.is_absolute() or not workspace:
        return path
    cwd = workspace.get("cwd") or "."
    return Path(str(cwd)).expanduser() / path


async def _maybe_await(result: Any) -> None:
    if isawaitable(result):
        await result


def _is_write_like_tool(tool_name: str) -> bool:
    lowered = tool_name.lower()
    return any(token in lowered for token in MUTATING_TOOL_NAME_TOKENS)


def _filesystem_write_targets(
    tool_name: str,
    arguments: Dict[str, Any],
    *,
    include_builtin_relative: bool = False,
) -> list[Any]:
    if not _is_write_like_tool(tool_name):
        return []

    skip_relative_paths = tool_name in BUILTIN_CODE_WRITE_TOOLS and not include_builtin_relative
    targets: list[Any] = []
    for key, value in arguments.items():
        if key.lower() not in PATH_ARGUMENT_KEYS:
            continue
        for path_value in _path_values(value):
            if skip_relative_paths and _is_relative_path_value(path_value):
                continue
            targets.append(path_value)
    return targets


def _direct_operation_targets(
    tool_name: str,
    arguments: Dict[str, Any],
    workspace: Optional[Dict[str, Any]],
) -> list[Path]:
    if tool_name == "shell" and isinstance(command := arguments.get("command"), str):
        arguments = {**arguments, "command": without_windows_launch_paths(command)}
    base = Path(_resolve_workspace_target(arguments.get("cwd") or ".", workspace)).resolve()
    targets = [base] if "cwd" in arguments else []

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key.lower() == "cwd":
                    continue
                if key.lower() in DIRECT_PATH_ARGUMENT_KEYS:
                    for path_value in _path_values(item):
                        if isinstance(path_value, str):
                            targets.append((base / path_value).resolve())
                        else:
                            collect(path_value)
                else:
                    collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)
        elif isinstance(value, str) and (
            Path(value).is_absolute() or value.startswith(("./", "../", ".\\", "..\\"))
        ):
            targets.append((base / value).resolve())

    collect(arguments)
    if tool_name in {"patch", "edit"} and arguments.get("patch"):
        for line in str(arguments["patch"]).splitlines():
            if line.startswith(("--- ", "+++ ")):
                path = line[4:].strip()
                if path.startswith(("a/", "b/")):
                    path = path[2:]
                targets.append((base / path).resolve())

    command = _command_from_arguments(arguments)
    if command:
        for quoted in re.findall(r"(['\"])(.*?)\1", command):
            path = quoted[1]
            if path and not path.startswith("-") and "://" not in path:
                targets.append((base / path).resolve())
        for token in re.split(r"[\s;&|<>]+", command):
            path = token.strip("\"'(),")
            if "=" in path:
                path = path.split("=", 1)[1]
            if path and not path.startswith("-") and "://" not in path:
                targets.append((base / path).resolve())
    return targets


def _path_values(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [item for item in value if item is not None]
    return [value]


def _is_relative_path_value(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    return not _is_absolute_path_value(value)


def _is_absolute_path_value(value: str) -> bool:
    if re.match(r"^[a-zA-Z]:[\\/]", value):
        return True
    if value.startswith("\\\\"):
        return True
    return Path(value).expanduser().is_absolute()


def _command_policy_decision(tool_name: str, arguments: Dict[str, Any]):
    if not _is_command_like_tool(tool_name):
        return None

    command = _command_from_arguments(arguments)
    if command is None:
        return None

    return CommandPolicy.default().classify(command)


def _command_policy_ask_applies(command_decision: Any, permission_mode: PermissionMode) -> bool:
    if not command_decision or command_decision.behavior != "ask":
        return False
    mode = normalize_permission_mode(permission_mode)
    return mode != "auto_approve"


def _run_context_value(run_context: Optional[Dict[str, Any]], key: str) -> Optional[str]:
    if not isinstance(run_context, dict):
        return None
    value = run_context.get(key)
    if value is None:
        return None
    return str(value)


def _approval_source_payload(run_context: Optional[Dict[str, Any]]) -> Dict[str, Optional[str]]:
    if not isinstance(run_context, dict):
        return {}
    run_kind = _run_context_value(run_context, "run_kind")
    source_label = _run_context_value(run_context, "source_label")
    if not source_label:
        source_label = {
            "chat": "主对话",
            "subagent": "Subagent",
            "workflow": "Workflow",
            "workflow_step": "Workflow 子任务",
        }.get(run_kind or "", run_kind)
    return {
        "run_id": _run_context_value(run_context, "run_id"),
        "run_kind": run_kind,
        "created_by_run_id": _run_context_value(run_context, "created_by_run_id"),
        "cancellation_parent_run_id": _run_context_value(run_context, "cancellation_parent_run_id"),
        "root_run_id": _run_context_value(run_context, "root_run_id"),
        "agent_name": _run_context_value(run_context, "agent_name"),
        "task_summary": _run_context_value(run_context, "task_summary"),
        "source_label": source_label,
    }


def _is_command_like_tool(tool_name: str) -> bool:
    lowered = tool_name.lower()
    parts = [part for part in re.split(r"[^a-z0-9]+", lowered) if part]
    return any(part in COMMAND_TOOL_NAME_TOKENS for part in parts)


def _command_from_arguments(arguments: Dict[str, Any]) -> Optional[str]:
    for key, value in arguments.items():
        if key.lower() in COMMAND_ARGUMENT_KEYS and isinstance(value, str):
            return value
    return None


def _session_allow_applies(
    decision: PermissionDecision,
    approval_manager: ApprovalManager,
    conversation_id: str,
    tool_name: str,
    command_policy_ask: bool = False,
) -> bool:
    if not approval_manager.is_session_allowed(conversation_id, tool_name):
        return False
    if any(
        rule.behavior == "ask" and rule.source in ("user", "project")
        for rule in decision.matched_rules
    ):
        return False
    if command_policy_ask:
        return True
    return any(
        rule.behavior == "ask" and rule.source == "default"
        for rule in decision.matched_rules
    )


def _permission_denied_content(tool_name: str, reason: str, message: str) -> str:
    return json.dumps(
        {
            "error": {
                "type": "permission_denied",
                "message": message,
                "reason": reason,
                "tool_name": tool_name,
            }
        },
        ensure_ascii=False,
    )


def _tool_message(name: str, tool_call_id: str, content: str | list[Dict[str, Any]]) -> Message:
    return {
        "id": str(uuid.uuid4()),
        "role": Role.TOOL,
        "content": content,
        "name": name,
        "tool_calls": None,
        "tool_call_id": tool_call_id,
        "timestamp": int(time.time()),
    }


async def _execute_manager_tool(
    tool_manager: Any,
    name: str,
    arguments: Dict[str, Any],
    *,
    workspace: Optional[Dict[str, Any]],
    runtime_context: Dict[str, Any],
) -> str | list[Dict[str, Any]]:
    return await tool_manager.execute_tool(
        name,
        arguments,
        workspace=workspace,
        runtime_context=runtime_context,
    )
