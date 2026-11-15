import json

from .base import BaseTool
from .security.capabilities import ToolCapability


class SuperviseTool(BaseTool):
    name = "supervise"
    description = (
        "Control the bound executor's main conversation: status reads its goal, revision, current runs, and background commands; "
        "set_goal sets or revises the execution goal text instead of sending another request to continue; "
        "pause pauses the goal and stops its owned commands; resume resumes a goal paused by the supervisor; "
        "accept records your final acceptance after independently checking the completed goal and recording all task steps. "
        "Updating, pausing, resuming, or accepting an existing goal requires its latest goal_id and revision. "
        "Do not lower the user's acceptance requirements or change the budget. "
        "Review wakeups are scheduled automatically by the runtime using the user's global experimental settings. "
        "Provide token_budget only when the user explicitly specified a budget."
    )
    capabilities = {ToolCapability.MUTATES_RUNTIME_STATE}

    def parameters_schema(self):
        return {"type": "object", "additionalProperties": False, "required": ["action"], "properties": {
            "action": {"type": "string", "enum": ["status", "set_goal", "pause", "resume", "accept"]},
            "objective": {"type": "string", "minLength": 1},
            "goal_id": {"type": "string"}, "revision": {"type": "integer", "minimum": 0},
            "token_budget": {"type": "integer", "minimum": 1, "maximum": 2**63 - 1},
        }}

    async def execute(self, **kwargs):
        context = kwargs["_runtime_context"]
        try:
            result = await context["chat_manager"].conversation_execution.supervision.control(context["conversation_id"], kwargs)
            return json.dumps(result, ensure_ascii=False)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
