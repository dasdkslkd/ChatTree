import asyncio
import os
import sys
from uuid import uuid4

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from backend.core.chat.chat_manager import ChatManager
from backend.core.chat.canonical_reader import messages_by_node
from backend.core.config.types import StreamChunk, StreamController, StreamStatus
from backend.core.storage.chat_storage import ChatStorage
from backend.core.storage.prompt_storage import PromptStorage
from model_route_support import fake_model_route
from backend.core.persistence import ChatRepository, SQLiteRunRepository
from backend.core.runs import RunManager
from backend.tests.run_journal_support import message_record, stream_run


class RaisingProvider:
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
        raise RuntimeError("upstream quota exceeded")


class FailThenSucceedProvider:
    """首轮抛错（模拟上游 400），次轮正常返回。"""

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
            raise RuntimeError("HTTP 400: reasoning_content missing")
        yield StreamChunk(
            status=StreamStatus.CONTENT,
            content=None,
            event_type="content_delta",
            text="retry answer",
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=1,
        )
        yield StreamChunk(
            status=StreamStatus.COMPLETE,
            content=None,
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=1,
            metadata={"finish_reason": "stop"},
        )


class FakeModelManager:
    model_list = {"fake-provider": ["fake-model"]}

    def __init__(self, provider=None):
        self._provider = provider or RaisingProvider()

    def get_route(self, provider, model):
        return fake_model_route(provider, model)

    def get_model(self, provider, model, is_async=False):
        return self._provider

    def get_model_metadata(self, provider, model):
        return self.get_route(provider, model)["capabilities"]


async def _provider_exception_streams_and_persists_real_error(tmp_path):
    chat_manager = ChatManager(
        FakeModelManager(),
        ChatStorage(storage_dir=str(tmp_path / "conversations")),
        PromptStorage(storage_dir=str(tmp_path / "prompts")),
    )
    chat_manager.run_manager = RunManager(repository=SQLiteRunRepository(chat_manager.chat_repository.persistence))
    conversation = chat_manager.create_conversation("provider error")

    chunks = [
        chunk
        async for chunk in stream_run(chat_manager,
            conversation.metadata["id"],
            "hello",
            model_id="fake-model",
            parent_node_id=conversation.current_node_id,
        )
    ]

    error_chunk = next(chunk for chunk in chunks if chunk.get("status") == StreamStatus.ERROR)
    assert error_chunk["error"] == "upstream quota exceeded"
    assert error_chunk["node_id"]

    messages = messages_by_node(
        chat_manager.chat_repository,
        conversation.metadata["id"],
        [error_chunk["node_id"]],
    ).get(error_chunk["node_id"], [])
    assert not [
        message for message in messages
        if message.get("role") == "assistant"
    ]


def test_provider_exception_streams_and_persists_real_error(tmp_path):
    asyncio.run(_provider_exception_streams_and_persists_real_error(tmp_path))


@pytest.mark.parametrize("finish_reason, expected_error", [
    ("tool_calls", "上游声明工具调用结束，但没有返回可执行的工具调用"),
    ("stop", "模型未返回回答、工具调用或模型状态"),
])
@pytest.mark.parametrize("content, reasoning", [("", ""), ("\n\n", ""), ("", "等待两个子任务结果")])
def test_empty_assistant_round_finishes_with_real_error(tmp_path, finish_reason, expected_error, content, reasoning):
    class Provider:
        async def generate_response_stream(self, model, messages, stream_controller=None, **kwargs):
            if content:
                yield StreamChunk(status=StreamStatus.CONTENT, content=None, event_type="content_delta", text=content)
            if reasoning:
                yield StreamChunk(status=StreamStatus.CONTENT, content=None, event_type="reasoning_delta", text=reasoning)
            yield StreamChunk(status=StreamStatus.COMPLETE, content=None, metadata={"finish_reason": finish_reason})

    async def scenario():
        manager = ChatManager(
            FakeModelManager(Provider()),
            ChatStorage(storage_dir=str(tmp_path / "conversations")),
            PromptStorage(storage_dir=str(tmp_path / "prompts")),
        )
        manager.run_manager = RunManager(repository=SQLiteRunRepository(manager.chat_repository.persistence))
        conversation = manager.create_conversation("empty round")
        chunks = [chunk async for chunk in stream_run(
            manager, conversation.metadata["id"], "等待子任务结果",
            model_id="fake-model", parent_node_id=conversation.current_node_id,
        )]
        error = next(chunk for chunk in chunks if chunk["status"] == StreamStatus.ERROR)
        assert expected_error in error["error"]
        run = manager.run_manager.list_runs(conversation.metadata["id"])[0]
        assert run["status"] == "failed"
        records = manager.run_manager.read_records(run["run_id"])
        assert records[-1]["record_type"] == "run_finished"
        assert expected_error in records[-1]["error"]
        assert not [r for r in records if r["record_type"] == "message_committed" and r["role"] == "assistant"]
        assert not manager._active_controllers
        reloaded = RunManager(repository=SQLiteRunRepository(manager.chat_repository.persistence))
        assert reloaded.get_run(run["run_id"])["status"] == "failed"
        await reloaded.close()
        await manager.run_manager.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("finish_reason", ["tool_calls", "stop", None])
def test_normalized_tool_finish_executes_and_persists_result(tmp_path, finish_reason):
    from backend.core.config.config import DEFAULT_MODEL_TRANSPORT
    from backend.core.model.providers.openai_compatible import OpenAICompatibleProvider
    from backend.core.tools.tool_manager import ToolManager

    class Provider(OpenAICompatibleProvider):
        async def _iter_sse_events(self, _path, body, *, stream_controller=None):
            results = [message for message in body["messages"] if message["role"] == "tool"]
            if results:
                assert len(results) == 1
                assert "81" in results[0]["content"]
                yield {"choices": [{"delta": {"content": "81"}, "finish_reason": "stop"}]}
            else:
                yield {"choices": [{"delta": {"tool_calls": [{
                    "index": 0, "id": "call_read", "type": "function",
                    "function": {"name": "read", "arguments": '{"path":"value.txt"}'},
                }]}, "finish_reason": finish_reason}]}

    async def scenario():
        (tmp_path / "value.txt").write_text("81\n", encoding="utf-8", newline="\n")
        tools = ToolManager({"tools": {"enabled": True, "enabled_tools": ["read"],
            "builtin": {"code": {"enabled": True}, "command": {"enabled": False},
                        "web_search": {"enabled": False}}}})
        provider = Provider(
            {"api_key": "test", "model_transport": DEFAULT_MODEL_TRANSPORT},
            fake_model_route("fake-provider", "fake-model"),
        )
        manager = ChatManager(
            FakeModelManager(provider),
            ChatStorage(storage_dir=str(tmp_path / "conversations")),
            PromptStorage(storage_dir=str(tmp_path / "prompts")),
            tool_manager=tools,
        )
        manager.run_manager = RunManager(repository=SQLiteRunRepository(manager.chat_repository.persistence))
        conversation = manager.create_conversation("工具批次交付", workspace={
            "cwd": str(tmp_path), "workspace_roots": [str(tmp_path)],
        })
        await tools.init()
        chunks = [chunk async for chunk in stream_run(
            manager, conversation.metadata["id"], "读取 value.txt",
            model_id="fake-model", parent_node_id=conversation.current_node_id,
            tool_permission_mode="auto_approve",
        )]
        assert not any(chunk["status"] == StreamStatus.ERROR for chunk in chunks)
        run = manager.run_manager.list_runs(conversation.metadata["id"])[0]
        records = manager.run_manager.read_records(run["run_id"])
        receipts = [record for record in records if record["record_type"] == "tool_result_committed"]
        assert len(receipts) == 1
        assert receipts[0]["status"] == "completed"
        assert [record["content"]["inline"] for record in records
                if record["record_type"] == "message_committed" and record["role"] == "assistant"][-1] == "81"
        assert records[-1]["record_type"] == "run_finished"
        assert records[-1]["status"] == "completed"
        assert not manager._active_controllers
        reloaded = RunManager(repository=SQLiteRunRepository(manager.chat_repository.persistence))
        assert reloaded.get_run(run["run_id"])["status"] == "completed"
        await reloaded.close()
        await tools.close()
        await manager.run_manager.close()

    asyncio.run(scenario())


class ErrorWithUsageProvider:
    """模拟流中途异常中断：终结 ERROR 块携带上游已报告的用量。"""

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
            content=None,
            event_type="content_delta",
            text="partial",
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=5,
        )
        yield StreamChunk(
            status=StreamStatus.ERROR,
            content=None,
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error="connection lost",
            tokens_used=120,
            usage_info={
                "input_tokens": 100,
                "output_tokens": 20,
                "total_tokens": 120,
                "cache_read_input_tokens": 40,
                "source": "api",
                "raw": {},
            },
        )


async def _abnormal_termination_persists_usage(tmp_path):
    """流式输出非正常结束时，节点用量不得丢失为 0。"""
    chat_manager = ChatManager(
        FakeModelManager(ErrorWithUsageProvider()),
        ChatStorage(storage_dir=str(tmp_path / "conversations")),
        PromptStorage(storage_dir=str(tmp_path / "prompts")),
    )
    chat_manager.run_manager = RunManager(repository=SQLiteRunRepository(chat_manager.chat_repository.persistence))
    conversation = chat_manager.create_conversation("usage on error")

    node_id = None
    async for chunk in stream_run(chat_manager,
        conversation.metadata["id"],
        "hello",
        model_id="fake-model",
        parent_node_id=conversation.current_node_id,
    ):
        if chunk.get("node_id"):
            node_id = chunk["node_id"]
    assert node_id

    node = chat_manager.get_conversation(conversation.metadata["id"]).nodes[node_id]
    turn_usage = node["usage"]["turn_usage"]
    assert turn_usage["total_tokens"] == 120
    assert turn_usage.get("cache_read_input_tokens") == 40
    assert node["usage"]["active_context_usage"]["total_tokens"] == 120
    reloaded_repository = ChatRepository(chat_manager.chat_repository.persistence)
    messages = messages_by_node(reloaded_repository, conversation.metadata["id"], [node_id])[node_id]
    partial = next(message for message in messages if message["role"] == "assistant")
    assert partial["content"] == "partial"
    assert partial["generation_info"]["usage_info"]["total_tokens"] == 120
    records = chat_manager.run_manager.read_records(partial["run_id"])
    assert records[-1]["record_type"] == "run_finished"
    assert records[-1]["status"] == "failed"
    assert records[-1]["error"] == "connection lost"


def test_abnormal_termination_persists_usage(tmp_path):
    asyncio.run(_abnormal_termination_persists_usage(tmp_path))


async def _continue_after_error_keeps_user_message_before_retry_answer(tmp_path):
    """出错后续发“继续”：用户消息必须位于错误节点与重试回答之间。"""
    from backend.core.transcript import TranscriptAssembler

    chat_manager = ChatManager(
        FakeModelManager(FailThenSucceedProvider()),
        ChatStorage(storage_dir=str(tmp_path / "conversations")),
        PromptStorage(storage_dir=str(tmp_path / "prompts")),
    )
    chat_manager.run_manager = RunManager(repository=SQLiteRunRepository(chat_manager.chat_repository.persistence))
    conversation = chat_manager.create_conversation("continue after error")

    errored_node = None
    async for chunk in stream_run(chat_manager,
        conversation.metadata["id"],
        "first question",
        model_id="fake-model",
        parent_node_id=conversation.current_node_id,
    ):
        if chunk.get("node_id"):
            errored_node = chunk["node_id"]
    assert errored_node

    async for _chunk in stream_run(chat_manager,
        conversation.metadata["id"],
        "继续",
        model_id="fake-model",
        parent_node_id=errored_node,
    ):
        pass

    assembler = TranscriptAssembler(chat_manager.chat_repository.persistence)
    items = assembler.snapshot(conversation.metadata["id"])["items"]
    sequence = [
        (item["type"], item.get("content") or "")
        for item in items
        if item["type"] in {"user_message", "assistant_answer"}
    ]
    assert sequence == [
        ("user_message", "first question"),
        ("user_message", "继续"),
        ("assistant_answer", "retry answer"),
    ]


def test_continue_after_error_keeps_user_message_before_retry_answer(tmp_path):
    asyncio.run(_continue_after_error_keeps_user_message_before_retry_answer(tmp_path))


def test_auto_retry_continues_same_node_without_error_card_or_new_user_message(tmp_path):
    from backend.api.routes.conversations import get_conversation_transcript
    from backend.api.routes.messages import SendMessageRequest, _produce_chat_run
    from backend.core.config.config import DEFAULT_MODEL_TRANSPORT
    from backend.core.model.providers.openai_compatible import OpenAICompatibleProvider, ProviderHTTPError
    from backend.core.transcript import TranscriptAssembler

    async def scenario():
        calls = []
        before_continuation = []

        class Provider(OpenAICompatibleProvider):
            async def _iter_sse_events(self, _path, _body, *, stream_controller=None):
                calls.append(stream_controller.retry_count)
                if len(calls) == 1:
                    yield {"choices": [{"delta": {"content": "前半句"}, "finish_reason": None}]}
                    raise ProviderHTTPError(503, "供应商暂时不可用")
                before_continuation.append(await get_conversation_transcript(
                    conversation_id, node_id, assembler, run_manager,
                ))
                yield {"choices": [{"delta": {"content": "后半句"}, "finish_reason": "stop"}]}

        provider = Provider(
            {"api_key": "test", "model_transport": DEFAULT_MODEL_TRANSPORT},
            fake_model_route("fake-provider", "fake-model"),
        )
        chat_manager = ChatManager(
            FakeModelManager(provider),
            ChatStorage(storage_dir=str(tmp_path / "conversations")),
            PromptStorage(storage_dir=str(tmp_path / "prompts")),
        )
        persistence = chat_manager.chat_repository.persistence
        run_manager = RunManager(repository=SQLiteRunRepository(persistence))
        chat_manager.run_manager = run_manager
        assembler = TranscriptAssembler(persistence)
        conversation = chat_manager.create_conversation("自动续写")
        conversation_id = conversation.metadata["id"]
        node_id = str(uuid4())
        run = await run_manager.create_run(
            conversation_id=conversation_id, kind="chat", anchor_node_id=conversation.current_node_id,
            target_node_id=node_id, create_target_node=True,
            metadata={"provider_id": "fake-provider", "model_id": "fake-model", "permission_mode": "default", "task_context_mode": "attached"},
            initial_records=[message_record("user", "继续回答")],
        )
        await _produce_chat_run(
            run=run, conversation_id=conversation_id,
            request=SendMessageRequest(content="继续回答", parent_node_id=conversation.current_node_id, provider_id="fake-provider", model_id="fake-model"),
            chat_manager=chat_manager, run_manager=run_manager,
        )
        assert calls == [0, 1]
        assert before_continuation
        assert not any(item["type"] == "run_status" for item in before_continuation[0]["items"])
        assert any(item.get("content") == "前半句" for item in before_continuation[0]["items"])
        items = TranscriptAssembler(persistence).snapshot(conversation_id, node_id)["items"]
        assert [item["content"] for item in items if item["type"] == "user_message"] == ["继续回答"]
        assert [item["content"] for item in items if item["type"] == "assistant_answer"] == ["前半句后半句"]
        assert not any(item["type"] == "run_status" for item in items)
        assert all(item["node_id"] == node_id for item in items)
        await run_manager.close()

    asyncio.run(scenario())
