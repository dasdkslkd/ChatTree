from fastapi import Request

from backend.core.chat.execution import ConversationExecution
from backend.core.tools.goal_tools import register_goal_tools


def execution_for_app(app) -> ConversationExecution:
    service = getattr(app.state, "conversation_execution", None)
    if service is None:
        from .routes.messages import SendMessageRequest, _start_message_run

        async def start_message(conversation_id, payload, key, metadata, request_id=None):
            return await _start_message_run(
                conversation_id=conversation_id, body=SendMessageRequest.model_validate(payload),
                request_id=request_id or f"execution:{key}", idempotency_key=key, metadata=metadata,
                chat_manager=app.state.chat_manager, run_manager=app.state.run_manager,
                coordinator=app.state.run_start_coordinator, subagent_executor=app.state.subagent_executor,
                workflow_manager=app.state.workflow_manager,
            )

        service = ConversationExecution(app.state.chat_manager, app.state.run_manager, start_message)
        app.state.conversation_execution = service
        app.state.chat_manager.conversation_execution = service
        app.state.run_manager.conversation_execution = service
        register_goal_tools(app.state.tool_manager, service)
    return service


async def get_conversation_execution(request: Request) -> ConversationExecution:
    return execution_for_app(request.app)
