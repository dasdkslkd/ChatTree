from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any, Dict

from . import common
from ..task_contract import task_step_parameter_schema
from ...command_runtime import _command_env, public_command_result
from ...shell_profile import ShellProfile, ShellProfileResolver, render_command_tool_guidance
from ...subprocess_utils import subprocess_window_kwargs


class RunCommandTool(common._CodeTool):
    def __init__(self, config: common.CodeToolConfig, *, shell_profile: ShellProfile | None = None):
        super().__init__(config)
        self.shell_profile = shell_profile or ShellProfileResolver().resolve()

    @property
    def name(self) -> str:
        return "shell"

    @property
    def description(self) -> str:
        return (
            "Run development commands in the workspace. Use glob, read, and grep for file listing, reading, and search. "
            f"A managed command starts in foreground by default and auto-backgrounds after {self.config.shell_initial_wait_seconds:g}s with command_run_id. "
            "Set background to true to return command_run_id immediately. Subagents wait for foreground commands to complete. Commands have no execution timeout. "
            "Use wait_command to get background results; its timeout only ends the wait.\n\n"
            f"{render_command_tool_guidance(self.shell_profile)}"
        )

    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "command": {"type": "string"},
                "cwd": {"type": "string"},
                "background": {
                    "type": "boolean",
                    "description": "Disabled by default. Start in the background for long-running terminal commands when you need to perform other tasks while waiting.",
                },
                "step": task_step_parameter_schema(),
            },
            "required": ["command"],
        }

    async def execute(self, **kwargs) -> str:
        command = str(kwargs.get("command") or "")
        if not command.strip():
            return common._error("command_failed", "command is required")
        try:
            cwd = self.workspace.check_read(kwargs.get("cwd") or ".")
        except common.CodeToolError as exc:
            return common._error(exc.error_type, str(exc), path=str(kwargs.get("cwd") or "."))
        runtime_context = kwargs.get("_runtime_context")
        if isinstance(runtime_context, dict) and runtime_context.get("command_executor") is not None:
            return await self._execute_managed(
                command=command,
                cwd=cwd,
                runtime_context=runtime_context,
                background=kwargs.get("background", False),
                step=kwargs.get("step"),
            )
        if kwargs.get("background", False) or kwargs.get("step") is not None:
            return common._error("missing_runtime_context", "background execution and step binding require ChatTree runtime context")
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                args=self.shell_profile.command_argv(command),
                shell=False,
                cwd=str(cwd),
                env=_command_env(str(cwd)),
                capture_output=True,
                **subprocess_window_kwargs(),
            )
        except Exception as exc:
            return common._error(
                type(exc).__name__,
                str(exc),
                tool_name=self.name,
                command=command,
                cwd=self.workspace.relative(cwd),
            )
        return common._json(public_command_result(
            status="completed" if proc.returncode == 0 else "failed",
            exit_code=proc.returncode,
            stdout=common._decode_output(proc.stdout, self.config.max_output_chars),
            stderr=common._decode_output(proc.stderr, self.config.max_output_chars),
        ))

    async def _execute_managed(
        self,
        *,
        command: str,
        cwd: Path,
        runtime_context: Dict[str, Any],
        background: bool = False,
        step: Any = None,
    ) -> str:
        command_executor = runtime_context.get("command_executor")
        if command_executor is None or not hasattr(command_executor, "start"):
            return common._error("missing_command_executor", "managed shell requires a command executor")
        run = await command_executor.start(
            conversation_id=str(runtime_context.get("conversation_id") or ""),
            command=command,
            cwd=str(cwd),
            anchor_node_id=str(runtime_context.get("anchor_node_id") or runtime_context.get("node_id") or "") or None,
            created_by_run_id=str(runtime_context.get("run_id") or "") or None,
            cancellation_parent_run_id=None if background else str(runtime_context.get("run_id") or "") or None,
            summary=command[:80],
            step=step,
            task_context_mode=str(runtime_context.get("task_context_mode") or "attached"),
            task_generation_id=str(runtime_context.get("task_generation_id") or "") or None,
            task_revision=(
                int(runtime_context["task_revision"])
                if runtime_context.get("task_revision") is not None
                else None
            ),
            metadata={
                "tool_name": self.name,
                "tool_call_id": runtime_context.get("tool_call_id"),
                "workspace_relative_cwd": self.workspace.relative(cwd),
                "shell_managed": True,
                "agent_name": runtime_context.get("agent_name"),
                "source_run_id": runtime_context.get("run_id"),
                "source_run_kind": runtime_context.get("run_kind"),
                "root_run_id": runtime_context.get("root_run_id"),
            },
        )
        run_id = str(run["run_id"])
        if background:
            await command_executor.run_manager.update_metadata(run_id, {"shell_auto_backgrounded": True})
            return common._json({"command_run_id": run_id})

        initial_wait = max(0.0, float(self.config.shell_initial_wait_seconds))
        controller = runtime_context.get("stream_controller")
        try:
            waiting = command_executor.wait(
                run_id,
                timeout=None if runtime_context.get("run_kind") == "subagent" else initial_wait,
            )
            if controller is not None:
                interrupted, _ = await controller.wait_with_input(waiting)
                if interrupted:
                    await command_executor.run_manager.update_cancellation_parent(run_id, None)
                    await command_executor.run_manager.update_metadata(run_id, {"shell_auto_backgrounded": True})
                    return common._json({"command_run_id": run_id, "wait_interrupted": True})
            else:
                await waiting
        except asyncio.TimeoutError:
            if hasattr(command_executor, "run_manager"):
                await command_executor.run_manager.update_cancellation_parent(run_id, None)
                await command_executor.run_manager.update_metadata(run_id, {
                    "shell_auto_backgrounded": True,
                    "shell_initial_wait_seconds": initial_wait,
                })
            return common._json({"command_run_id": run_id})

        snapshot = command_executor.snapshot(
            run_id,
            max_output_chars=self.config.max_output_chars,
        )
        if snapshot is None:
            return common._error("not_found", "managed command run not found", command=command)
        if snapshot.get("status") in common.FINISHED_STATUS_VALUES and hasattr(command_executor, "mark_observed"):
            await command_executor.mark_observed(
                run_id,
                observer_run_id=str(runtime_context.get("run_id") or "") or None,
                via=self.name,
            )
            snapshot = command_executor.snapshot(
                run_id,
                max_output_chars=self.config.max_output_chars,
            ) or snapshot
        return common._json(snapshot)


class WaitCommandTool(common._CodeTool):
    @property
    def name(self) -> str:
        return "wait_command"

    @property
    def description(self) -> str:
        return (
            "Wait for a managed command's result when the current answer needs it; otherwise finish the turn. "
            "Do not short-poll, start another shell command to poll a run, or use agent to wait for command runs. "
            "The timeout ends only this wait without stopping the command."
        )

    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "command_run_id": {
                    "type": "string",
                    "description": "The command_run_id returned by shell.",
                },
                "timeout_seconds": {"type": "number", "minimum": 0},
            },
            "required": ["command_run_id"],
        }

    async def execute(self, **kwargs) -> str:
        runtime_context = kwargs.get("_runtime_context")
        command_executor = runtime_context.get("command_executor") if isinstance(runtime_context, dict) else None
        if (
            command_executor is None
            or not hasattr(command_executor, "wait")
            or not hasattr(command_executor, "snapshot")
        ):
            return common._error("missing_command_executor", "wait_command requires ChatTree runtime context")
        run_id = str(kwargs.get("command_run_id") or "").strip()
        if not run_id:
            return common._error("command_run_id_required", "command_run_id is required")
        snapshot = command_executor.snapshot(
            run_id,
            max_output_chars=self.config.max_output_chars,
        )
        if snapshot is None:
            return common._error("not_found", "managed command run not found", command_run_id=run_id)

        timeout = kwargs.get("timeout_seconds")
        controller = runtime_context.get("stream_controller")
        try:
            waiting = command_executor.wait(
                run_id,
                timeout=float(timeout) if timeout is not None else 30.0,
            )
            if controller is not None:
                interrupted, _ = await controller.wait_with_input(waiting)
                if interrupted:
                    return common._json({"command_run_id": run_id, "status": snapshot["status"], "wait_interrupted": True})
            else:
                await waiting
        except asyncio.TimeoutError:
            snapshot = command_executor.snapshot(
                run_id,
                max_output_chars=self.config.max_output_chars,
            ) or snapshot
            return common._json({
                "status": snapshot.get("status"),
                "wait_expired": True,
            })

        snapshot = command_executor.snapshot(
            run_id,
            max_output_chars=self.config.max_output_chars,
        ) or snapshot
        if snapshot.get("status") in common.FINISHED_STATUS_VALUES and hasattr(command_executor, "mark_observed"):
            await command_executor.mark_observed(
                run_id,
                observer_run_id=str(runtime_context.get("run_id") or "") or None,
                via=self.name,
            )
            snapshot = command_executor.snapshot(
                run_id,
                max_output_chars=self.config.max_output_chars,
            ) or snapshot
        return common._json(snapshot)
