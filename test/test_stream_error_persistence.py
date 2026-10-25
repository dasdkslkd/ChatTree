import asyncio
import json
import os
import sys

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
from backend.tests.run_journal_support import stream_run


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
    assert node["usage"]["branch_usage"]["total_tokens"] == 120
    assert node["usage"]["active_context_usage"] == conversation.nodes[conversation.current_node_id]["usage"]["active_context_usage"]
    reloaded_repository = ChatRepository(chat_manager.chat_repository.persistence)
    messages = messages_by_node(reloaded_repository, conversation.metadata["id"], [node_id])[node_id]
    assert [message["role"] for message in messages] == ["user"]
    records = chat_manager.run_manager.read_records(messages[0]["run_id"])
    failed_usage = next(record["usage"] for record in records if record["record_type"] == "usage_committed")
    assert failed_usage["total_tokens"] == 120
    assert failed_usage["cache_read_input_tokens"] == 40
    assert records[-1]["record_type"] == "run_finished"
    assert records[-1]["status"] == "failed"
    assert records[-1]["error"] == "connection lost"


def test_abnormal_termination_persists_usage(tmp_path):
    asyncio.run(_abnormal_termination_persists_usage(tmp_path))


@pytest.mark.parametrize("finish_reason", ["length", "max_output_tokens"])
@pytest.mark.parametrize("content, reasoning", [("尚未完成的正文", "已收到的思考"), ("", "已收到的思考"), ("", "")])
def test_truncated_output_survives_reload_without_becoming_continuation_state(
    tmp_path, finish_reason, content, reasoning,
):
    from backend.core.chat.canonical_reader import model_state_items_by_node
    from backend.core.transcript import TranscriptAssembler

    class Provider:
        def __init__(self):
            self.calls = []

        async def generate_response_stream(self, model, messages, stream_controller=None, **kwargs):
            self.calls.append(messages.copy())
            if len(self.calls) == 2:
                yield StreamChunk(status=StreamStatus.CONTENT, event_type="content_delta", text="完整回答")
                yield StreamChunk(status=StreamStatus.COMPLETE, metadata={"finish_reason": "stop"})
                return
            yield StreamChunk(status=StreamStatus.CONTENT, event_type="content_delta", text=content)
            yield StreamChunk(status=StreamStatus.CONTENT, event_type="reasoning_delta", text=reasoning)
            yield StreamChunk(status=StreamStatus.CONTENT, event_type="tool_calls_committed", tool_calls=[{
                "id": "incomplete-call", "type": "function",
                "function": {"name": "write", "arguments": '{"path":'},
            }])
            yield StreamChunk(status=StreamStatus.CONTENT, event_type="model_output_item", output_item={
                "id": "incomplete-state", "kind": "assistant_message",
                "route_id": fake_model_route("fake-provider", "fake-model")["route_id"],
                "native_payload": {"signature": "incomplete-signature"},
            })
            yield StreamChunk(status=StreamStatus.COMPLETE, metadata={"finish_reason": finish_reason},
                              usage_info={"input_tokens": 100, "output_tokens": 4096, "total_tokens": 4196})

    async def scenario():
        provider = Provider()
        manager = ChatManager(
            FakeModelManager(provider),
            ChatStorage(storage_dir=str(tmp_path / "conversations")),
            PromptStorage(storage_dir=str(tmp_path / "prompts")),
        )
        manager.run_manager = RunManager(repository=SQLiteRunRepository(manager.chat_repository.persistence))
        conversation = manager.create_conversation("输出上限")
        cid = conversation.metadata["id"]
        chunks = [chunk async for chunk in stream_run(
            manager, cid, "回答问题", model_id="fake-model", parent_node_id=conversation.current_node_id,
        )]
        error = next(chunk for chunk in chunks if chunk["status"] == StreamStatus.ERROR)
        assert error["error"] == "达到模型输出上限，回答未完成"
        assert not (error.get("metadata") or {}).get("retryable")
        assert len(provider.calls) == 1
        node_id = error["target_node_id"]
        run = manager.run_manager.list_runs(cid)[0]
        await manager.run_manager.close()
        manager.run_manager = RunManager(repository=SQLiteRunRepository(manager.chat_repository.persistence))
        records = manager.run_manager.read_records(run["run_id"])
        partials = [r for r in records if r["record_type"] == "message_committed" and r["role"] == "assistant"]
        assert len(partials) == bool(content or reasoning)
        if partials:
            partial = partials[0]
            assert partial["content"]["inline"] == content
            assert partial["reasoning"]["inline"] == reasoning
            assert partial["audience"] == "transcript" and partial["interrupted"]
            assert not partial.get("tool_calls") and not partial.get("model_state_items")
        assert not any(r["record_type"] in {"tool_execution_started", "tool_result_committed"} for r in records)
        assert records[-1]["status"] == "failed"
        assert model_state_items_by_node(manager.chat_repository, cid, [node_id]) == {}
        node = manager.get_conversation(cid).nodes[node_id]
        assert node["usage"]["turn_usage"]["total_tokens"] == 4196
        items = TranscriptAssembler(manager.chat_repository.persistence).snapshot(cid)["items"]
        assert not any(item["type"] == "assistant_answer" for item in items)
        saved = json.dumps(items, ensure_ascii=False)
        assert "达到模型输出上限，回答未完成" in saved
        if content:
            assert content in saved
        if reasoning:
            assert reasoning in saved
        async for _ in stream_run(manager, cid, "继续", model_id="fake-model", parent_node_id=node_id):
            pass
        assert not any(message["role"] == "assistant" for message in provider.calls[1])
        items = TranscriptAssembler(manager.chat_repository.persistence).snapshot(cid)["items"]
        assert [item["content"] for item in items if item["type"] == "assistant_answer"] == ["完整回答"]
        await manager.run_manager.close()

    asyncio.run(scenario())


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
