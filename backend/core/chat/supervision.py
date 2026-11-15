"""实验监督只负责控制与复核，执行仍由既有目标调度器推进。"""
from __future__ import annotations

import asyncio
import json
from time import time
from typing import Any

from ..config.config import cfg, DEFAULT_SUPERVISION_CONFIG


SUPERVISOR_TOOLS = ("glob", "grep", "read", "web", "read_main_conversation", "notify_main_conversation", "supervise",
                    "create_task", "set_task_step", "cancel_task")
EXECUTOR_FORBIDDEN_TOOLS = {"agent", "enter_plan_mode", "exit_plan_mode", "ask_user_question", "create_goal", "supervise",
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
        return {**self.execution.snapshot(parent_id), "active_runs": active,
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
            "content": f"Runtime event (not new user authorization): {reason}. Read the bound main conversation's current goal, task stages and resume position, execution evidence, and background commands. Check stage completion and omissions against the original requirements, then decide whether to continue, replan the task, adjust the goal, or accept and deliver. A user pause or restart pause must remain paused until the user resumes it.",
            "parent_node_id": sidebar["current_node_id"], "focus_new_node": True,
            "tool_permission_mode": "full_allow", "task_context_mode": "detached",
        }, active)

    def on_finished(self, run: dict) -> None:
        parent_id = run["conversation_id"]
        if run["kind"] != "chat":
            return
        role = self.role(parent_id)
        if role == "supervisor":
            sidebar = self.execution.chat_manager.get_conversation(parent_id)
            self.watch(sidebar.metadata["sidebar_parent_id"])
            return
        if role != "executor":
            return
        goal = self.execution.repository.goal(parent_id)
        if not goal:
            return
        if goal["status"] != "active" and self.config["goal_stopped"]:
            self.on_goal_stopped(goal)
        elif run["status"] == "completed" and self.config["turn_finished"]:
            self.execution.producers.create_background(
                self.review(parent_id, f"turn:{run['run_id']}",
                            f"Executor turn finished: {run['run_id']}; goal status: {goal['status']}. Check the results and stage handoff without interrupting independent authorized work"),
                name=f"supervision-review:{parent_id}",
            )
        if goal["status"] != "active":
            watch = self._watches.pop(parent_id, None)
            if watch:
                watch.cancel()

    def on_goal_stopped(self, goal: dict) -> None:
        parent_id = goal["conversation_id"]
        if self.role(parent_id) != "executor" or goal["status"] == "active":
            return
        watch = self._watches.pop(parent_id, None)
        if watch:
            watch.cancel()
        if not self.config["goal_stopped"]:
            return
        if any(run["kind"] == "chat" for run in self.execution.run_manager.list_active(parent_id)):
            return
        self.execution.producers.create_background(
            self.review(parent_id, f"{goal['goal_id']}:{goal['revision']}:{goal['status']}",
                        f"Executor goal stopped; status: {goal['status']}; reason: {goal['reason']}"),
            name=f"supervision-review:{parent_id}",
        )

    def watch(self, parent_id: str) -> None:
        previous = self._watches.pop(parent_id, None)
        if previous is not None:
            previous.cancel()
        goal = self.execution.repository.goal(parent_id)
        if not goal or goal["status"] != "active" or not self.config["timed_review"]:
            return
        seconds = self.config["review_interval_seconds"]

        async def check():
            await asyncio.sleep(seconds)
            current = self.execution.repository.goal(parent_id)
            if self.config["timed_review"] and current and current["status"] == "active" and current["goal_id"] == goal["goal_id"] and current["revision"] == goal["revision"]:
                await self.review(parent_id, f"{goal['goal_id']}:{goal['revision']}:elapsed:{time()}",
                                  f"The runtime's configured {seconds:g}s review interval has elapsed. Elapsed time alone does not indicate a failure or authorize additional budget")

        self._watches[parent_id] = self.execution.producers.create_background(check(), name=f"supervision-watch:{parent_id}")

    async def control(self, sidebar_id: str, arguments: dict[str, Any]) -> dict:
        sidebar = self.execution.chat_manager.get_conversation(sidebar_id)
        if sidebar is None or supervision_role(sidebar.metadata) != "supervisor":
            raise ValueError("监督控制只能由实验模式的固定监督侧栏调用")
        parent_id = sidebar.metadata["sidebar_parent_id"]
        parent = self.execution.chat_manager.get_conversation(parent_id)
        if parent is None or supervision_role(parent.metadata) != "executor":
            raise ValueError("绑定的执行主对话不存在")
        action = arguments["action"]
        goal = self.execution.repository.goal(parent_id)
        if action in {"set_goal", "pause", "resume", "accept"} and goal:
            if arguments.get("goal_id") != goal["goal_id"] or arguments.get("revision") != goal["revision"]:
                raise ValueError("目标已变化，请先读取最新目标及版本")
        if action == "set_goal":
            objective = str(arguments.get("objective") or "").strip()
            budget = arguments.get("token_budget", goal["token_budget"] if goal else None)
            if goal and budget != goal["token_budget"]:
                raise ValueError("监督者不能修改用户预算")
            settings = {key: parent.metadata.get(key) for key in ("provider_id", "model_id", "reasoning_effort", "thinking_enabled")}
            # 目标沿用用户实际提交的附件，不要求监督模型重述或重新生成附件内容。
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
            await self.execution.set_goal(
                parent_id, objective=objective, node_id=parent.current_node_id, token_budget=budget,
                settings=settings, replace=bool(goal), continue_existing=True,
                expected_goal_id=arguments.get("goal_id"), expected_revision=arguments.get("revision"),
            )
        elif action == "pause":
            if goal:
                await self.execution.change_status(parent_id, "paused", reason="监督暂停",
                                                   expected_goal_id=goal["goal_id"], expected_revision=goal["revision"])
            for run in list(self.execution.run_manager.list_active(parent_id)):
                await self.stop_run(run["run_id"])
        elif action == "resume":
            if goal and (goal["status"] != "paused" or goal["reason"] != "监督暂停"):
                raise ValueError("只能恢复监督者暂停的目标；用户暂停或重启后需要用户点击继续，其它情况请更新目标")
            await self.execution.change_status(parent_id, "active", expected_goal_id=arguments.get("goal_id"),
                                               expected_revision=arguments.get("revision"))
        elif action == "accept":
            if not goal or goal["status"] != "complete":
                raise ValueError("执行者尚未提交目标完成报告，不能最终验收")
            if self.execution.run_manager.list_active(parent_id):
                raise ValueError("执行者或所属后台命令尚未结束，不能最终验收")
            if self.execution.chat_manager.task_service.get_active_task_snapshot(parent_id) is not None:
                raise ValueError("仍有未经监督者核验完成的任务步骤，不能最终验收")
            goal["settings"]["supervision_accepted_revision"] = goal["revision"]
            self.execution.repository.save_goal(goal)
        elif action != "status":
            raise ValueError("未知的监督控制动作")
        return self.status(parent_id)
