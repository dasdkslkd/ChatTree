import asyncio
import inspect
import json
import os
import sys
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from backend.api.routes.messages import build_run_event_data
from backend.core.chat.chat_manager import ChatManager
from backend.core.config.types import Role, StreamChunk, StreamController, StreamStatus
from backend.core.storage.chat_storage import ChatStorage
from backend.core.storage.prompt_storage import PromptStorage
from backend.core.runs import RunManager
from backend.core.runs.events import canonical_run_event
from backend.core.tools.orchestrator import ToolOrchestrator
from backend.core.tools.security.capabilities import ToolCapability
from backend.core.tools.security.approval import ApprovalManager
from backend.core.tools.security.logical_sandbox import LogicalSandbox
from backend.core.tools.security.permissions import PermissionEngine
from model_route_support import fake_model_route


def make_tool_call(name="web_search", arguments=None):
    return {
        "id": "call-1",
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(arguments or {"query": "ChatTree"}, ensure_ascii=False),
        },
    }


class FakeChatRepository:
    def __init__(self):
        self.saved = []
        self.calls = []
        self.persistence = None

    def tool_call_exists(self, conversation_id, tool_call_id, *, run_id=None):
        return any(call.get("tool_call_id") == tool_call_id for call in self.calls)

    def add_tool_call(self, *args, **kwargs):
        self.calls.append(kwargs)
        return kwargs.get("tool_call_id")

    def add_tool_result(self, *args, **kwargs):
        self.saved.append(kwargs)
        return "result-1"


class FakeToolManager:
    def __init__(self):
        self.calls = []

    def capabilities_for(self, name, workspace=None):
        return {ToolCapability.READ_ONLY, ToolCapability.PARALLEL_SAFE}

    async def execute_tool(self, name, arguments, workspace=None, runtime_context=None):
        self.calls.append((name, arguments))
        return "direct-result"


class FakeOrchestrator:
    def __init__(self):
        self.calls = []

    async def execute_tool_call(
        self,
        tool_call,
        conversation_id,
        node_id,
        emit_event=None,
        workspace=None,
        permission_mode="default",
        run_context=None,
        tool_ref=None,
    ):
        self.calls.append((tool_call, conversation_id, node_id))
        if emit_event:
            events = [
                canonical_run_event("tool_approval", {
                    "ref": tool_ref,
                    "phase": "requested",
                    "approval_id": "approval-1",
                    "risk_level": "medium",
                    "reason": "test approval",
                    "suggested_actions": ["allow_once", "deny"],
                    "created_at": 1,
                }),
                canonical_run_event("tool_execution_started", {
                    "ref": tool_ref,
                    "started_at": 2,
                }),
            ]
            for event in events:
                result = emit_event(event)
                if inspect.isawaitable(result):
                    await result
        return {
            "id": str(uuid.uuid4()),
            "role": Role.TOOL,
            "content": "raw orchestrator result",
            "name": tool_call["function"]["name"],
            "tool_calls": None,
            "tool_call_id": tool_call["id"],
        }


class FakeProvider:
    async def generate_response_stream(
        self,
        model,
        messages,
        stream_controller: StreamController = None,
        **kwargs,
    ):
        yield StreamChunk(
            status=StreamStatus.START,
            content=None,
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=0,
        )
        yield StreamChunk(
            status=StreamStatus.CONTENT,
            content="",
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=0,
            event_type="tool_calls_committed",
            tool_calls=[make_tool_call("filesystem__read_file", {"path": "notes.txt"})],
        )
        yield StreamChunk(
            status=StreamStatus.COMPLETE,
            content=None,
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=1,
            metadata={"finish_reason": "tool_calls"},
            usage_info={
                "input_tokens": 1,
                "output_tokens": 0,
                "total_tokens": 1,
                "source": "test",
            },
        )


class ApprovalPersistenceProvider:
    def __init__(self):
        self.calls = 0

    async def generate_response_stream(
        self,
        model,
        messages,
        stream_controller: StreamController = None,
        **kwargs,
    ):
        self.calls += 1
        yield StreamChunk(
            status=StreamStatus.START,
            content=None,
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=0,
        )
        if self.calls == 1:
            yield StreamChunk(
                status=StreamStatus.CONTENT,
                content="",
                node_id=stream_controller.node_id,
                conversation_id=stream_controller.conversation_id,
                error=None,
                tokens_used=0,
                event_type="tool_calls_committed",
                tool_calls=[make_tool_call("filesystem__write_file", {"path": "notes.txt"})],
            )
        else:
            yield StreamChunk(
                status=StreamStatus.CONTENT,
                content="done",
                node_id=stream_controller.node_id,
                conversation_id=stream_controller.conversation_id,
                error=None,
                tokens_used=0,
            )
        yield StreamChunk(
            status=StreamStatus.COMPLETE,
            content=None,
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=1,
            metadata={"finish_reason": "tool_calls" if self.calls == 1 else "stop"},
            usage_info={
                "input_tokens": 1,
                "output_tokens": 1,
                "total_tokens": 2,
                "source": "test",
            },
        )


class PlainAssistantProvider:
    async def generate_response_stream(
        self,
        model,
        messages,
        stream_controller: StreamController = None,
        **kwargs,
    ):
        yield StreamChunk(
            status=StreamStatus.START,
            content=None,
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=0,
        )
        yield StreamChunk(
            status=StreamStatus.CONTENT,
            content="plain response",
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=0,
        )
        yield StreamChunk(
            status=StreamStatus.COMPLETE,
            content=None,
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=1,
            metadata={"finish_reason": "stop"},
            usage_info={
                "input_tokens": 1,
                "output_tokens": 1,
                "total_tokens": 2,
                "source": "test",
            },
        )


def make_indexed_tool_call(index, name="filesystem__read_file", arguments=None):
    return {
        "id": f"call-{index}",
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(arguments or {"path": f"notes-{index}.txt"}, ensure_ascii=False),
        },
    }


class ParallelToolSnapshotProvider:
    def __init__(self):
        self.calls = 0

    async def generate_response_stream(
        self,
        model,
        messages,
        stream_controller: StreamController = None,
        **kwargs,
    ):
        self.calls += 1
        yield StreamChunk(
            status=StreamStatus.START,
            content=None,
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=0,
        )
        if self.calls == 1:
            yield StreamChunk(
                status=StreamStatus.CONTENT,
                content=None,
                node_id=stream_controller.node_id,
                conversation_id=stream_controller.conversation_id,
                error=None,
                tokens_used=0,
                event_type="tool_calls_committed",
                tool_calls=[make_indexed_tool_call(index) for index in range(1, 9)],
            )
        else:
            yield StreamChunk(
                status=StreamStatus.CONTENT,
                content="done",
                node_id=stream_controller.node_id,
                conversation_id=stream_controller.conversation_id,
                error=None,
                tokens_used=0,
            )
        yield StreamChunk(
            status=StreamStatus.COMPLETE,
            content=None,
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=1,
            metadata={"finish_reason": "tool_calls" if self.calls == 1 else "stop"},
            usage_info={
                "input_tokens": 1,
                "output_tokens": 1,
                "total_tokens": 2,
                "source": "test",
            },
        )


class SequentialToolProvider:
    def __init__(self, tool_rounds):
        self.calls = 0
        self.tool_rounds = tool_rounds

    async def generate_response_stream(
        self,
        model,
        messages,
        stream_controller: StreamController = None,
        **kwargs,
    ):
        self.calls += 1
        if self.calls <= self.tool_rounds:
            yield StreamChunk(
                status=StreamStatus.CONTENT,
                content=None,
                node_id=stream_controller.node_id,
                conversation_id=stream_controller.conversation_id,
                error=None,
                tokens_used=0,
                event_type="tool_calls_committed",
                tool_calls=[make_indexed_tool_call(self.calls)],
            )
        else:
            yield StreamChunk(
                status=StreamStatus.CONTENT,
                content="done",
                node_id=stream_controller.node_id,
                conversation_id=stream_controller.conversation_id,
                error=None,
                tokens_used=0,
            )
        yield StreamChunk(
            status=StreamStatus.COMPLETE,
            content=None,
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=1,
            metadata={
                "finish_reason": "tool_calls" if self.calls <= self.tool_rounds else "stop"
            },
            usage_info={
                "input_tokens": 1,
                "output_tokens": 1,
                "total_tokens": 2,
                "source": "test",
            },
        )


class FakeModelManager:
    def __init__(self, provider=None):
        self.model_list = {"fake-provider": ["fake-model"]}
        self.provider = provider or FakeProvider()

    def get_route(self, provider, model):
        return fake_model_route(provider, model)

    def get_model(self, provider, model, is_async=False):
        return self.provider

    def get_model_metadata(self, provider, model):
        return self.get_route(provider, model)["capabilities"]


class FakeStreamingToolManager:
    def get_openai_tools(self):
        return [
            {
                "type": "function",
                "function": {
                    "name": "filesystem__read_file",
                    "description": "read a file",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]

    def capabilities_for(self, name, workspace=None):
        return {ToolCapability.READ_ONLY, ToolCapability.PARALLEL_SAFE}

    async def execute_tool(self, name, arguments, workspace=None, runtime_context=None):
        return "streaming-tool-result"


class StopAwareApprovalProvider:
    def __init__(self):
        self.calls = 0

    async def generate_response_stream(
        self,
        model,
        messages,
        stream_controller: StreamController = None,
        **kwargs,
    ):
        self.calls += 1
        if await stream_controller.is_stopped():
            yield StreamChunk(
                status=StreamStatus.STOPPED,
                content="",
                node_id=stream_controller.node_id,
                conversation_id=stream_controller.conversation_id,
                error=None,
                tokens_used=0,
            )
            return

        yield StreamChunk(
            status=StreamStatus.START,
            content=None,
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=0,
        )
        yield StreamChunk(
            status=StreamStatus.CONTENT,
            content="",
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=0,
            event_type="tool_calls_committed",
            tool_calls=[make_tool_call("filesystem__read_file", {"path": "notes.txt"})],
        )
        yield StreamChunk(
            status=StreamStatus.COMPLETE,
            content=None,
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=1,
            metadata={"finish_reason": "tool_calls"},
            usage_info={
                "input_tokens": 1,
                "output_tokens": 0,
                "total_tokens": 1,
                "source": "test",
            },
        )


class ApprovalPersistenceOrchestrator:
    async def execute_tool_call(
        self,
        tool_call,
        conversation_id,
        node_id,
        emit_event=None,
        workspace=None,
        permission_mode="default",
        run_context=None,
        tool_ref=None,
    ):
        events = [
            canonical_run_event("tool_approval", {
                "ref": tool_ref,
                "phase": "requested",
                "approval_id": "approval-42",
                "risk_level": "medium",
                "reason": "test approval",
                "suggested_actions": ["allow_once", "deny"],
                "created_at": 1,
            }),
            canonical_run_event("tool_approval", {
                "ref": tool_ref,
                "phase": "resolved",
                "approval_id": "approval-42",
                "decision": "approved",
                "scope": "once",
                "resolved_at": 2,
            }),
            canonical_run_event("tool_approval", {
                "ref": tool_ref,
                "phase": "reused",
                "scope": "session",
                "reason": "Session approval grant reused.",
                "reused_at": 3,
            }),
        ]
        for event in events:
            result = emit_event(event)
            if inspect.isawaitable(result):
                await result
        return {
            "id": str(uuid.uuid4()),
            "role": Role.TOOL,
            "content": "write ok",
            "name": tool_call["function"]["name"],
            "tool_calls": None,
            "tool_call_id": tool_call["id"],
        }


def test_build_run_event_data_preserves_canonical_tool_approval():
    data = build_run_event_data(
        StreamChunk(
            status=StreamStatus.CONTENT,
            content=None,
            node_id="node-1",
            conversation_id="conv-1",
            error=None,
            tokens_used=0,
            event_type="tool_approval",
            payload={
                "ref": 3,
                "phase": "requested",
                "approval_id": "approval-1",
                "risk_level": "medium",
                "reason": "test approval",
                "suggested_actions": ["allow_once", "deny"],
                "created_at": 1,
            },
        ),
        RunManager(),
    )

    assert data == {
        "event_type": "tool_approval",
        "ref": 3,
        "phase": "requested",
        "approval_id": "approval-1",
        "risk_level": "medium",
        "reason": "test approval",
        "suggested_actions": ["allow_once", "deny"],
        "created_at": 1,
    }


async def _execute_tool_calls_uses_orchestrator_and_keeps_events_separate():
    tool_manager = FakeToolManager()
    orchestrator = FakeOrchestrator()
    repository = FakeChatRepository()
    chat_manager = ChatManager(
        model_manager=None,
        storage=None,
        prompts=None,
        tool_manager=tool_manager,
        chat_repository=repository,
    )
    chat_manager.tool_orchestrator = orchestrator
    events = []

    tool_messages = await chat_manager._execute_tool_calls(
        [make_tool_call("web_search", {"query": "中文"})],
        node_id="node-1",
        conversation_id="conv-1",
        emit_event=events.append,
        tool_refs={"call-1": 0},
    )

    assert tool_manager.calls == []
    assert len(orchestrator.calls) == 1
    assert [event["event_type"] for event in events] == [
        "tool_approval",
        "tool_execution_started",
        "tool_result_committed",
    ]
    assert events[0]["phase"] == "requested"
    assert events[0]["approval_id"] == "approval-1"
    assert len(tool_messages) == 1
    assert tool_messages[0]["role"] == Role.TOOL
    assert tool_messages[0]["name"] == "web_search"
    assert tool_messages[0]["content"] == "raw orchestrator result"
    assert tool_messages[0]["raw_content"] == "raw orchestrator result"
    assert tool_messages[0]["model_visible_content"] == tool_messages[0]["content"]
    assert tool_messages[0]["tool_result_id"] == events[-1]["result_id"]
    assert events[-1]["output"] == "raw orchestrator result"
    assert repository.saved == []


def test_execute_tool_calls_uses_orchestrator_and_keeps_events_separate():
    asyncio.run(_execute_tool_calls_uses_orchestrator_and_keeps_events_separate())


async def _stream_emits_tool_approval_events_without_persisting_them_on_assistant_node(tmp_path):
    chat_manager = ChatManager(
        FakeModelManager(provider=ApprovalPersistenceProvider()),
        ChatStorage(storage_dir=str(tmp_path / "conversations")),
        PromptStorage(storage_dir=str(tmp_path / "prompts")),
        tool_manager=FakeStreamingToolManager(),
    )
    chat_manager.tool_orchestrator = ApprovalPersistenceOrchestrator()
    conversation = chat_manager.create_conversation("approval persistence")

    chunks = []
    async for chunk in chat_manager.send_message_stream(
        conversation.metadata["id"],
        "write notes",
        model_id="fake-model",
        parent_node_id=conversation.current_node_id,
    ):
        chunks.append(chunk)

    streamed_approval_events = [
        chunk for chunk in chunks if chunk.get("event_type") == "tool_approval"
    ]
    assert [event["payload"]["phase"] for event in streamed_approval_events] == [
        "requested",
        "resolved",
        "reused",
    ]

    assistant_messages = [
        chunk["payload"]
        for chunk in chunks
        if chunk.get("event_type") == "message_committed"
    ]
    assert assistant_messages
    assert all("approval_events" not in message for message in assistant_messages)


def test_stream_emits_tool_approval_events_without_persisting_them_on_assistant_node(tmp_path):
    asyncio.run(_stream_emits_tool_approval_events_without_persisting_them_on_assistant_node(tmp_path))


async def _stream_updates_metadata_updated_at_after_tool_completion(tmp_path, monkeypatch):
    from backend.core.chat import chat_manager as chat_manager_module
    from backend.core.chat import conversation as conversation_module

    monkeypatch.setattr(conversation_module, "time", lambda: 1000)
    monkeypatch.setattr(chat_manager_module, "time", lambda: 2000)

    chat_manager = ChatManager(
        FakeModelManager(provider=ApprovalPersistenceProvider()),
        ChatStorage(storage_dir=str(tmp_path / "conversations")),
        PromptStorage(storage_dir=str(tmp_path / "prompts")),
        tool_manager=FakeStreamingToolManager(),
    )
    chat_manager.tool_orchestrator = ApprovalPersistenceOrchestrator()
    conversation = chat_manager.create_conversation("metadata tool completion")

    chunks = [
        chunk
        async for chunk in chat_manager.send_message_stream(
            conversation.metadata["id"],
            "write notes",
            model_id="fake-model",
            parent_node_id=conversation.current_node_id,
        )
    ]

    tool_event = next(
        chunk for chunk in chunks
        if chunk.get("event_type") == "tool_approval" and chunk["payload"]["phase"] == "resolved"
    )
    saved = chat_manager.get_conversation(conversation.metadata["id"])
    assert saved is not None
    assistant_message = next(
        chunk["payload"]
        for chunk in reversed(chunks)
        if chunk.get("event_type") == "message_committed"
    )
    assert saved.metadata["updated_at"] >= assistant_message["created_at"]


def test_stream_updates_metadata_updated_at_after_tool_completion(tmp_path, monkeypatch):
    asyncio.run(_stream_updates_metadata_updated_at_after_tool_completion(tmp_path, monkeypatch))


async def _stream_updates_metadata_updated_at_after_plain_assistant_completion(tmp_path, monkeypatch):
    from backend.core.chat import chat_manager as chat_manager_module
    from backend.core.chat import conversation as conversation_module

    monkeypatch.setattr(conversation_module, "time", lambda: 1000)
    monkeypatch.setattr(chat_manager_module, "time", lambda: 2000)

    chat_manager = ChatManager(
        FakeModelManager(provider=PlainAssistantProvider()),
        ChatStorage(storage_dir=str(tmp_path / "conversations")),
        PromptStorage(storage_dir=str(tmp_path / "prompts")),
        tool_manager=None,
    )
    conversation = chat_manager.create_conversation("metadata plain completion")

    chunks = [
        chunk
        async for chunk in chat_manager.send_message_stream(
            conversation.metadata["id"],
            "hello",
            model_id="fake-model",
            parent_node_id=conversation.current_node_id,
        )
    ]

    saved = chat_manager.get_conversation(conversation.metadata["id"])
    assert saved is not None
    assistant_message = next(
        chunk["payload"]
        for chunk in chunks
        if chunk.get("event_type") == "message_committed"
    )
    assert saved.metadata["updated_at"] >= assistant_message["created_at"]


def test_stream_updates_metadata_updated_at_after_plain_assistant_completion(tmp_path, monkeypatch):
    asyncio.run(_stream_updates_metadata_updated_at_after_plain_assistant_completion(tmp_path, monkeypatch))


async def _stream_commits_parallel_tool_round_once(tmp_path):
    provider = ParallelToolSnapshotProvider()
    chat_manager = ChatManager(
        FakeModelManager(provider=provider),
        ChatStorage(storage_dir=str(tmp_path / "conversations")),
        PromptStorage(storage_dir=str(tmp_path / "prompts")),
        tool_manager=FakeStreamingToolManager(),
    )
    conversation = chat_manager.create_conversation("parallel tool round")

    chunks = [
        chunk
        async for chunk in chat_manager.send_message_stream(
            conversation.metadata["id"],
            "read many files",
            model_id="fake-model",
            parent_node_id=conversation.current_node_id,
        )
    ]

    assistant_rounds = [
        chunk["payload"]
        for chunk in chunks
        if chunk.get("event_type") == "message_committed"
        and chunk["payload"].get("tool_calls")
    ]
    assert len(assistant_rounds) == 1
    assert [call["ref"] for call in assistant_rounds[0]["tool_calls"]] == list(range(8))
    assert not any(
        chunk.get("event_type") in {
            "tool_call",
            "tool_call_declared",
            "tool_calls_committed",
        }
        for chunk in chunks
    )

    tool_events = [
        chunk for chunk in chunks
        if chunk.get("event_type") in {
            "tool_execution_started",
            "tool_progress",
            "tool_result_committed",
        }
    ]
    assert tool_events
    assert {event["payload"]["ref"] for event in tool_events} == set(range(8))

    assert "tool_results" not in assistant_rounds[0]


def test_stream_commits_parallel_tool_round_once(tmp_path):
    asyncio.run(_stream_commits_parallel_tool_round_once(tmp_path))


async def _main_chat_allows_more_than_five_tool_rounds(tmp_path):
    provider = SequentialToolProvider(tool_rounds=6)
    chat_manager = ChatManager(
        FakeModelManager(provider=provider),
        ChatStorage(storage_dir=str(tmp_path / "conversations")),
        PromptStorage(storage_dir=str(tmp_path / "prompts")),
        tool_manager=FakeStreamingToolManager(),
    )
    conversation = chat_manager.create_conversation("long tool loop")

    chunks = [
        chunk
        async for chunk in chat_manager.send_message_stream(
            conversation.metadata["id"],
            "run six tool rounds",
            model_id="fake-model",
            parent_node_id=conversation.current_node_id,
        )
    ]

    assert provider.calls == 7
    assert not any(chunk.get("status") == StreamStatus.ERROR for chunk in chunks)
    assert any(chunk.get("content") == "done" for chunk in chunks)


def test_main_chat_allows_more_than_five_tool_rounds(tmp_path):
    asyncio.run(_main_chat_allows_more_than_five_tool_rounds(tmp_path))


async def _stop_stream_cancels_pending_approval_and_stream_finishes(tmp_path):
    tool_manager = FakeStreamingToolManager()
    approval_manager = ApprovalManager(timeout_seconds=60)
    chat_manager = ChatManager(
        FakeModelManager(provider=StopAwareApprovalProvider()),
        ChatStorage(storage_dir=str(tmp_path / "conversations")),
        PromptStorage(storage_dir=str(tmp_path / "prompts")),
        tool_manager=tool_manager,
    )
    chat_manager.tool_orchestrator = ToolOrchestrator(
        tool_manager=tool_manager,
        permission_engine=PermissionEngine.default(),
        approval_manager=approval_manager,
        logical_sandbox=LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
    )
    conversation = chat_manager.create_conversation("stop pending approval")
    stream = chat_manager.send_message_stream(
        conversation.metadata["id"],
        "read notes",
        model_id="fake-model",
        parent_node_id=conversation.current_node_id,
        tool_permission_mode="ask_always",
    )

    approval_id = None
    node_id = None
    tail = []

    try:
        while True:
            chunk = await asyncio.wait_for(stream.__anext__(), timeout=1)
            if chunk.get("event_type") == "tool_approval" and chunk["payload"]["phase"] == "requested":
                approval_id = chunk["payload"]["approval_id"]
                node_id = chunk["node_id"]
                break

        assert approval_id is not None
        assert node_id is not None
        assert await chat_manager.stop_stream(node_id)

        for _ in range(8):
            try:
                chunk = await asyncio.wait_for(stream.__anext__(), timeout=1)
            except StopAsyncIteration:
                break
            tail.append(chunk)
            if chunk.get("status") in {
                StreamStatus.STOPPED,
                StreamStatus.ERROR,
                StreamStatus.COMPLETE,
            }:
                break
    finally:
        await stream.aclose()

    assert approval_manager.get(approval_id) is None
    assert any(chunk.get("status") == StreamStatus.STOPPED for chunk in tail)


def test_stop_stream_cancels_pending_approval_and_stream_finishes(tmp_path):
    asyncio.run(_stop_stream_cancels_pending_approval_and_stream_finishes(tmp_path))
