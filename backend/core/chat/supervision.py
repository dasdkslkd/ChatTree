"""固定双角色逐轮交接，复用消息队列派发执行并在轮末审查。"""
from __future__ import annotations

import asyncio
import json
from time import time
from typing import Any

from ..config.config import cfg, DEFAULT_SUPERVISION_CONFIG


SUPERVISOR_TOOLS = ("glob", "grep", "read", "web", "read_main_conversation", "notify_main_conversation", "supervise",
                    "create_task", "set_task_step", "cancel_task")
EXECUTOR_FORBIDDEN_TOOLS = {"agent", "enter_plan_mode", "exit_plan_mode", "ask_user_question", "create_goal", "get_goal", "update_goal", "supervise",
                            "create_task", "set_task_step", "cancel_task"}


def supervision_role(metadata: dict) -> str | None:
    if not metadata.get("supervised"):
        return None
    return "supervisor" if metadata.get("sidebar_parent_id") else "executor"


def check_supervision_tool(metadata: dict, name: str, arguments: dict | None = None) -> None:
    role = supervision_role(metadata)
    if role == "supervisor" and name not in SUPERVISOR_TOOLS:
        raise ValueError("监督者只能读取、核验及控制绑定的主对话，不能直接执行或修改文件")
    if role == "executor" and name in EXECUTOR_FORBIDDEN_TOOLS:
        raise ValueError("实验执行者不能另建代理、切换模式或修改任务计划；任务状态只能由监督者更新")
    if role == "executor" and name == "shell" and (arguments or {}).get("step") is not None:
        raise ValueError("任务状态只能由监督者更新，执行者不能绑定命令自动更新步骤")


class Supervision:
    def __init__(self, execution, open_sidebar, stop_run):
        self.execution = execution
        self.open_sidebar = open_sidebar
        self.stop_run = stop_run
        self._watches: dict[str, asyncio.Task] = {}

    def role(self, conversation_id: str) -> str | None:
        try:
            conversation = self.execution.chat_manager.chat_repository.get_conversation(conversation_id)
        except KeyError:
            return None
        return supervision_role(json.loads(conversation["settings_json"] or "{}"))

    @property
    def config(self) -> dict:
        return {**DEFAULT_SUPERVISION_CONFIG, **cfg.data.get("experimental", {}).get("supervision", {})}

    def status(self, parent_id: str) -> dict:
        manager = self.execution.run_manager
        runs = manager.list_active(parent_id)
        now = time()
        active = []
        for run in runs:
            projection = manager.timeline_snapshot(run["run_id"])
            state = projection["state"]
            active.append({
                "run_id": run["run_id"], "kind": run["kind"], "status": run["status"],
                "summary": run.get("summary"), "elapsed_seconds": max(0, now - run["created_at"]),
                "stream_revision": projection["revision"], "created_by_run_id": run.get("created_by_run_id"),
                "provider_status": state["provider_status"],
                "tools": [{key: call.get(key) for key in ("id", "name", "status", "created_at", "progress")}
                          for call in state["tool_calls"][-10:]],
                "command_output": {channel: output[-2000:] for channel, output in state["command_output"].items()},
            })
        task = self.execution.chat_manager.task_service.get_active_task_snapshot(parent_id)
        return {"queued_messages": self.execution.snapshot(parent_id)["queued_messages"], "active_runs": active,
                **({"task": task.public_dict()} if task else {})}

    async def review(self, parent_id: str, key: str, reason: str) -> None:
        if self.role(parent_id) != "executor":
            return
        sidebar = await self.open_sidebar(parent_id)
        sidebar_id = sidebar["id"]
        if self.execution.repository.queued_receipt(f"supervision:{key}"):
            return
        active = [run["run_id"] for run in self.execution.run_manager.list_active(sidebar_id) if run["kind"] == "chat"]
        await self.execution.enqueue(sidebar_id, f"supervision:{key}", {
            "content": f"Runtime event (not new user authorization): {reason}. Read the bound main conversation's task stages, execution evidence, and background commands. Review the finished turn against the original requirements, update verified task steps, then dispatch one next turn only if authorized work remains. Otherwise deliver or ask the user. A stopped or interrupted execution requires a new user request; do not restart it from this event.",
            "parent_node_id": sidebar["current_node_id"], "focus_new_node": True,
            "tool_permission_mode": "full_allow", "task_context_mode": "detached",
        }, active)

    def on_finished(self, run: dict) -> None:
        conversation_id = run["conversation_id"]
        role = self.role(conversation_id)
        if run["kind"] != "chat":
            if role == "executor" and not self.execution.run_manager.list_active(conversation_id):
                self.watch(conversation_id)
            return
        if role == "supervisor":
            sidebar = self.execution.chat_manager.get_conversation(conversation_id)
            parent_id = sidebar.metadata["sidebar_parent_id"]
            self.execution.schedule(parent_id)
            if run["status"] == "completed":
                self.watch(parent_id)
        elif role == "executor":
            previous = self._watches.pop(conversation_id, None)
            if previous:
                previous.cancel()
            if run["status"] in {"completed", "failed"}:
                self.execution.producers.create_background(
                    self.review(conversation_id, f"turn:{run['run_id']}",
                                f"Executor turn ended: {run['run_id']}; status: {run['status']}. No next turn starts until you review and explicitly dispatch it"),
                    name=f"supervision-review:{conversation_id}",
                )

    def watch(self, parent_id: str) -> None:
        previous = self._watches.pop(parent_id, None)
        if previous is not None:
            previous.cancel()
        active = self.execution.run_manager.list_active(parent_id)
        if not self.config["timed_review"] or not any(run["status"] != "stopping" for run in active):
            return
        seconds = self.config["review_interval_seconds"]

        async def check():
            await asyncio.sleep(seconds)
            current = self.execution.run_manager.list_active(parent_id)
            if self.config["timed_review"] and any(run["status"] != "stopping" for run in current):
                await self.review(parent_id, f"elapsed:{parent_id}:{time()}",
                                  f"The configured {seconds:g}s review interval has elapsed. Inspect current work without starting another concurrent executor turn. Elapsed time alone does not indicate failure")

        self._watches[parent_id] = self.execution.producers.create_background(check(), name=f"supervision-watch:{parent_id}")

    async def control(self, sidebar_id: str, arguments: dict[str, Any], *, source_run_id: str) -> dict:
        sidebar = self.execution.chat_manager.get_conversation(sidebar_id)
        if sidebar is None or supervision_role(sidebar.metadata) != "supervisor":
            raise ValueError("监督控制只能由实验模式的固定监督侧栏调用")
        parent_id = sidebar.metadata["sidebar_parent_id"]
        parent = self.execution.chat_manager.get_conversation(parent_id)
        if parent is None or supervision_role(parent.metadata) != "executor":
            raise ValueError("绑定的执行主对话不存在")
        action = arguments["action"]
        if action == "dispatch":
            content = str(arguments.get("message") or "").strip()
            if not content:
                raise ValueError("单轮执行要求不能为空")
            settings = {key: parent.metadata.get(key) for key in ("provider_id", "model_id", "reasoning_effort", "thinking_enabled")}
            # 每轮沿用用户明确提交的附件，不要求监督模型重述或重新生成附件内容。
            from .canonical_reader import messages_by_node
            history = messages_by_node(self.execution.chat_manager.chat_repository, sidebar_id, sidebar.nodes.keys())
            attachments = {field: {} for field in ("import_files", "image_refs")}
            for node in sidebar.get_node_chain(sidebar.current_node_id):
                for message in history.get(node["id"], []):
                    if message.get("role") == "user":
                        for field, references in attachments.items():
                            for ref in message.get(field) or []:
                                references[ref["filename"]] = ref
            with self.execution.chat_manager.storage.persistence.connect() as conn:
                for field, references in attachments.items():
                    if references:
                        settings[field] = list(references.values())
                        for ref in references.values():
                            conn.execute(
                                "INSERT INTO conversation_attachments VALUES (?, ?, ?) "
                                "ON CONFLICT(conversation_id, filename) DO UPDATE SET blob_id=excluded.blob_id",
                                (parent_id, ref["filename"], ref["blob"]["blob_id"]),
                            )
            settings.update(tool_permission_mode="auto_approve", task_context_mode="attached")
            settings.update(content=content, parent_node_id=parent.current_node_id, focus_new_node=True)
            await self.execution.enqueue(parent_id, f"supervision:execute:{source_run_id}", settings,
                                         [source_run_id], source_run_id=source_run_id)
        elif action == "stop":
            async with self.execution._lock(parent_id):
                for message in self.execution.repository.queue(parent_id):
                    self.execution.repository.delete_queued(parent_id, message["id"])
            for run in list(self.execution.run_manager.list_active(parent_id)):
                await self.stop_run(run["run_id"], source_run_id=source_run_id)
        elif action != "status":
            raise ValueError("未知的监督控制动作")
        return self.status(parent_id)
