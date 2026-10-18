import json
from time import time

from .base import BaseTool


class GoalTool(BaseTool):
    def __init__(self, name, service):
        self._name = name
        self.service = service

    @property
    def name(self):
        return self._name

    @property
    def description(self):
        return {
            "get_goal": "读取当前主对话目标、生命周期、预算及实际用量。",
            "create_goal": "仅在用户明确要求设置目标时创建持久目标。只有用户明确指定预算时才填写 token_budget。已有未完成目标时不能创建。",
            "update_goal": "更新当前目标状态。核验全部要求完成后才能标记 complete；同一真实阻碍连续出现至少 3 轮且无法继续时标记 blocked；仅在用户明确要求暂停时标记 paused。不能自行缩小目标、设置预算、恢复目标或将预算耗尽标为完成。",
        }[self.name]

    def parameters_schema(self):
        if self.name == "create_goal":
            properties = {"objective": {"type": "string", "minLength": 1},
                          "token_budget": {"type": "integer", "minimum": 1, "maximum": 2**63 - 1}}
            required = ["objective"]
        elif self.name == "update_goal":
            properties = {"status": {"type": "string", "enum": ["complete", "blocked", "paused"]}}
            required = ["status"]
        else:
            properties, required = {}, []
        return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}

    async def execute(self, **kwargs):
        context = kwargs["_runtime_context"]
        if context["run_kind"] != "chat":
            return json.dumps({"error": "目标工具只能由主对话使用"}, ensure_ascii=False)
        conversation_id = context["conversation_id"]
        try:
            if self.name == "create_goal":
                run = self.service.run_manager.get_run(context["run_id"])
                result = await self.service.set_goal(
                    conversation_id, objective=kwargs["objective"].strip(), node_id=context["node_id"],
                    token_budget=kwargs.get("token_budget"),
                    settings={key: run["metadata"].get(key) for key in
                              ("model_id", "provider_id", "reasoning_effort", "thinking_enabled", "tool_permission_mode", "task_context_mode")},
                )
            elif self.name == "update_goal":
                if not context.get("goal_id"):
                    raise ValueError("当前模型轮次没有目标，请先读取目标后再继续")
                result = await self.service.change_status(
                    conversation_id, kwargs["status"], expected_goal_id=context["goal_id"],
                    expected_revision=context["goal_revision"],
                )
            else:
                result = self.service.snapshot(conversation_id)
                if result["goal"]:
                    context["goal_id"] = result["goal"]["goal_id"]
                    context["goal_revision"] = result["goal"]["revision"]
            if result["goal"] and result["goal"]["active_since"] is not None:
                result["goal"]["time_used_seconds"] += max(0, time() - result["goal"]["active_since"])
            return json.dumps({"goal": result["goal"]}, ensure_ascii=False)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)


def register_goal_tools(tool_manager, service):
    for name in ("create_goal", "get_goal", "update_goal"):
        tool_manager.register(GoalTool(name, service))
