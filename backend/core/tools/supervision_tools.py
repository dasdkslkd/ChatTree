import json

from .base import BaseTool
from .security.capabilities import ToolCapability


class SuperviseTool(BaseTool):
    name = "supervise"
    description = (
        "控制绑定的执行主对话。status 读取运行、后台命令、排队消息与任务进度；"
        "dispatch 提交一轮具体执行要求，在本轮监督正常结束后启动。每轮监督最多派发一轮，"
        "执行者已有对话运行或待执行消息时不能另起一轮；运行中纠偏使用 notify_main_conversation。"
        "stop 取消待派发消息并停止执行者及其所属后台命令。执行结束或无法启动时程序自动唤醒你审查，"
        "核验后再决定派发下一轮、向用户提问或交付；没有持久目标或自动续跑。"
    )
    capabilities = {ToolCapability.MUTATES_RUNTIME_STATE}

    def parameters_schema(self):
        return {"type": "object", "additionalProperties": False, "required": ["action"], "properties": {
            "action": {"type": "string", "enum": ["status", "dispatch", "stop"]},
            "message": {"type": "string", "minLength": 1, "description": "本轮动作、范围、约束和验收依据；仅 dispatch 使用。"},
        }}

    async def execute(self, **kwargs):
        context = kwargs["_runtime_context"]
        try:
            result = await context["chat_manager"].conversation_execution.supervision.control(context["conversation_id"], kwargs, source_run_id=context["run_id"])
            return json.dumps(result, ensure_ascii=False)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
