from fastapi import Request

from backend.core.chat.execution import ConversationExecution
from backend.core.tools.goal_tools import register_goal_tools
from backend.core.chat.supervision import Supervision
from backend.core.tools.supervision_tools import SuperviseTool


def execution_for_app(app) -> ConversationExecution:
    service = getattr(app.state, "conversation_execution", None)
    if service is None:
        from .routes.messages import SendMessageRequest, _start_message_run

        async def start_message(conversation_id, payload, key, metadata, request_id=None, *, initial_message=None):
            return await _start_message_run(
                conversation_id=conversation_id, body=SendMessageRequest.model_validate(payload),
                request_id=request_id or f"execution:{key}", idempotency_key=key, metadata=metadata, initial_message=initial_message,
                chat_manager=app.state.chat_manager, run_manager=app.state.run_manager,
                coordinator=app.state.run_start_coordinator, subagent_executor=app.state.subagent_executor,
                workflow_manager=app.state.workflow_manager,
            )

        service = ConversationExecution(app.state.chat_manager, app.state.run_manager, start_message)
        async def open_sidebar(conversation_id):
            from .routes.conversations import open_sidebar_conversation
            return await open_sidebar_conversation(conversation_id, app.state.chat_manager)

        async def stop_run(run_id, *, source_run_id=None):
            from .routes.run_control import stop_run_tree
            return await stop_run_tree(
                run_id, run_manager=app.state.run_manager, chat_manager=app.state.chat_manager,
                command_executor=app.state.command_executor, subagent_executor=app.state.subagent_executor,
                workflow_manager=app.state.workflow_manager,
                _seen={source_run_id} if source_run_id else None,
            )

        service.supervision = Supervision(service, open_sidebar, stop_run)
        app.state.conversation_execution = service
        app.state.chat_manager.conversation_execution = service
        app.state.run_manager.conversation_execution = service
        register_goal_tools(app.state.tool_manager, service)
        app.state.tool_manager.register(SuperviseTool())
    return service


async def get_conversation_execution(request: Request) -> ConversationExecution:
    return execution_for_app(request.app)
