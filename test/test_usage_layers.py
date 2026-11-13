import asyncio
import io
import os
import shutil
import sys
import tempfile
import pytest
from PIL import Image

sys.path.insert(0, ".")

from backend.core.chat.chat_manager import ChatManager
from backend.core.chat.conversation import Conversation
from backend.core.chat.node import NodeManager
from backend.core.config.types import StreamChunk, StreamController, StreamStatus
from backend.core.storage.chat_storage import ChatStorage
from backend.core.storage.prompt_storage import PromptStorage
from model_route_support import fake_model_route
from backend.core.persistence import SQLiteRunRepository
from backend.core.runs import RunManager, canonical_usage_event
from backend.tests.run_journal_support import stream_run


class SequencedUsageProvider:
    def __init__(self, totals):
        self._totals = list(totals)

    async def generate_response_stream(
        self,
        model,
        messages,
        stream_controller: StreamController = None,
        **kwargs,
    ):
        total = self._totals.pop(0)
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
            text=f"ok {total}",
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=1,
        )
        yield StreamChunk(
            status=StreamStatus.COMPLETE,
            metadata={"finish_reason": "stop"},
            content=None,
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=total,
            usage_info={
                "input_tokens": 3,
                "output_tokens": total - 3,
                "total_tokens": total,
                "source": "api",
                "raw": {"total_tokens": total},
            },
        )


class SequencedUsageModelManager:
    def __init__(self):
        self.model_list = {"fake": ["fake-model"]}
        self._provider = SequencedUsageProvider([7, 11])

    def get_route(self, provider, model):
        return fake_model_route(provider, model)

    def get_model(self, provider, model, is_async=False):
        return self._provider

    def get_model_metadata(self, provider, model):
        return self.get_route(provider, model)["capabilities"]


async def drain(stream):
    async for _ in stream:
        pass


def test_new_nodes_start_with_layered_usage():
    root = NodeManager.create_root_node()
    child = NodeManager.create_node(
        parent_id=root["id"],
        model_id="fake-model",
    )

    for node in (root, child):
        usage = node["usage"]
        assert usage["turn_usage"]["total_tokens"] == 0
        assert usage["branch_usage"]["total_tokens"] == 0
        assert usage["active_context_usage"]["total_tokens"] == 0
        assert node["branch_usage_info"]["total_tokens"] == 0
        assert node["total_tokens"] == 0


def test_aggregate_usage_is_not_reused_as_active_context():
    node = NodeManager.create_node(parent_id="parent", model_id="fake-model")
    node["usage"] = {
        "turn_usage": {"total_tokens": 11, "source": "api"},
        "branch_usage": {"total_tokens": 18, "source": "aggregate"},
        "active_context_usage": {"total_tokens": 18, "source": "aggregate"},
        "model_context_window": 200_000,
    }

    Conversation._ensure_node_usage(node)

    assert node["usage"]["active_context_usage"] == node["usage"]["turn_usage"]
    assert "model_context_window" not in node["usage"]


def test_streaming_updates_each_node_layered_usage_to_that_point():
    tmp = tempfile.mkdtemp(prefix="chattree_usage_layers_")
    try:
        storage = ChatStorage(storage_dir=os.path.join(tmp, "conversations"))
        prompts = PromptStorage(storage_dir=os.path.join(tmp, "prompts"))
        cm = ChatManager(SequencedUsageModelManager(), storage, prompts)
        cm.run_manager = RunManager(repository=SQLiteRunRepository(cm.chat_repository.persistence))
        conv = cm.create_conversation("usage layers")
        cid = conv.metadata["id"]

        async def run():
            await drain(stream_run(cm,
                cid,
                "好",
                model_id="fake-model",
                parent_node_id=conv.root_node_id,
            ))
            current = cm.get_conversation(cid)
            assert current is not None
            await drain(stream_run(cm,
                cid,
                "再",
                model_id="fake-model",
                parent_node_id=current.current_node_id,
            ))

        asyncio.run(run())

        reloaded = cm.get_conversation(cid)
        chain = reloaded.get_node_chain(reloaded.current_node_id)
        non_root = [node for node in chain if node["id"] != reloaded.root_node_id]
        assert len(non_root) == 2

        first, second = non_root
        assert first["usage"]["turn_usage"]["total_tokens"] == 7
        assert first["usage"]["branch_usage"]["total_tokens"] == 7
        assert first["usage"]["active_context_usage"]["total_tokens"] == 7
        assert first["total_tokens"] == 7
        assert first["branch_usage_info"]["total_tokens"] == 7

        assert second["usage"]["turn_usage"]["total_tokens"] == 11
        assert second["usage"]["branch_usage"]["total_tokens"] == 18
        assert second["usage"]["active_context_usage"]["total_tokens"] == 11
        assert second["total_tokens"] == 18
        assert second["branch_usage_info"]["total_tokens"] == 18

        first_sources = first["usage"]["active_context_usage"]["input_breakdown"]
        second_sources = second["usage"]["active_context_usage"]["input_breakdown"]
        assert first_sources["history"] == 0
        assert second_sources["history"] > 0
        assert first_sources["user_input"] == second_sources["user_input"] == 5
        assert first_sources["system_prompt"] > 1000
        assert first_sources["dynamic_prompt"] > 0
        for node in (first, second):
            active = node["usage"]["active_context_usage"]
            assert active["input_tokens"] == 3
            assert sum(active["input_breakdown"].values()) > active["input_tokens"]
            assert "input_breakdown" not in node["usage"]["turn_usage"]
            assert "input_breakdown" not in node["usage"]["branch_usage"]

    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class TimeoutAfterSuccessProvider:
    """首轮正常完成，次轮连接超时（未获得任何用量）。"""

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
        if self.calls > 1:
            yield StreamChunk(
                status=StreamStatus.ERROR,
                content=None,
                node_id=stream_controller.node_id,
                conversation_id=stream_controller.conversation_id,
                error="ConnectTimeout",
                tokens_used=0,
            )
            return
        yield StreamChunk(
            status=StreamStatus.CONTENT,
            content=None,
            event_type="content_delta",
            text="ok",
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=1,
        )
        yield StreamChunk(
            status=StreamStatus.COMPLETE,
            metadata={"finish_reason": "stop"},
            content=None,
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=7,
            usage_info={
                "input_tokens": 3,
                "output_tokens": 4,
                "total_tokens": 7,
                "source": "api",
                "raw": {},
            },
        )


class TimeoutAfterSuccessModelManager:
    def __init__(self):
        self.model_list = {"fake": ["fake-model"]}
        self._provider = TimeoutAfterSuccessProvider()

    def get_route(self, provider, model):
        return fake_model_route(provider, model)

    def get_model(self, provider, model, is_async=False):
        return self._provider

    def get_model_metadata(self, provider, model):
        return self.get_route(provider, model)["capabilities"]


def test_failed_turn_records_estimated_input_and_inherits_active_context():
    """连接超时记录本轮输入粗估，活动上下文仍继承最近成功轮次。"""
    tmp = tempfile.mkdtemp(prefix="chattree_usage_timeout_")
    try:
        storage = ChatStorage(storage_dir=os.path.join(tmp, "conversations"))
        prompts = PromptStorage(storage_dir=os.path.join(tmp, "prompts"))
        cm = ChatManager(TimeoutAfterSuccessModelManager(), storage, prompts)
        cm.run_manager = RunManager(repository=SQLiteRunRepository(cm.chat_repository.persistence))
        conv = cm.create_conversation("timeout inheritance")
        cid = conv.metadata["id"]

        async def run():
            await drain(stream_run(cm,
                cid,
                "first",
                model_id="fake-model",
                parent_node_id=conv.root_node_id,
            ))
            current = cm.get_conversation(cid)
            assert current is not None
            return [chunk async for chunk in stream_run(cm,
                cid,
                "second",
                model_id="fake-model",
                parent_node_id=current.current_node_id,
            )]

        chunks = asyncio.run(run())

        reloaded = cm.get_conversation(cid)
        chain = reloaded.get_node_chain(reloaded.current_node_id)
        non_root = [node for node in chain if node["id"] != reloaded.root_node_id]
        assert len(non_root) == 2

        first, second = non_root
        assert first["usage"]["active_context_usage"]["total_tokens"] == 7
        failed_usage = next(
            record["usage"] for record in cm.run_manager.read_records(chunks[-1]["run_id"])
            if record["record_type"] == "usage_committed"
        )
        live_usage = next(chunk["usage_info"] for chunk in chunks if chunk.get("event_type") == "usage_updated")
        assert live_usage["source"] == "estimate"
        assert failed_usage["output_tokens"] == 0
        assert failed_usage["total_tokens"] == failed_usage["input_tokens"] == sum(failed_usage["input_breakdown"].values()) > 0
        assert second["usage"]["turn_usage"]["total_tokens"] == failed_usage["total_tokens"]
        assert second["usage"]["branch_usage"]["total_tokens"] == 7 + failed_usage["total_tokens"]
        assert second["usage"]["active_context_usage"] == first["usage"]["active_context_usage"]

    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_live_usage_and_rate_follow_model_rounds(tmp_path, monkeypatch):
    from backend.core.chat import chat_manager as chat_module
    from test_stream_tool_approval import FakeOrchestrator, FakeStreamingToolManager, make_tool_call

    clock = [100.0]
    monkeypatch.setattr(chat_module, "perf_counter", lambda: clock[0])

    class Provider:
        calls = 0

        async def generate_response_stream(self, model, messages, stream_controller=None, **kwargs):
            self.calls += 1
            clock[0] += 10  # 首包等待不计入生成采样。
            yield StreamChunk(status=StreamStatus.CONTENT, event_type="content_delta", text="首")
            clock[0] += 1
            yield StreamChunk(
                status=StreamStatus.CONTENT,
                event_type="content_delta" if self.calls == 1 else "reasoning_delta",
                text="字" * (30 if self.calls == 1 else 60),
            )
            if self.calls == 1:
                yield StreamChunk(status=StreamStatus.CONTENT, event_type="tool_calls_committed",
                                  tool_calls=[make_tool_call("filesystem__read_file", {"path": "notes.txt"})])
            clock[0] += 0.001  # 最终接口用量大幅校正，也不能制造速度尖峰。
            yield StreamChunk(
                status=StreamStatus.COMPLETE,
                metadata={"finish_reason": "tool_calls" if self.calls == 1 else "stop"},
                usage_info={"input_tokens": 1000, "output_tokens": 3000 if self.calls == 1 else 60,
                            "total_tokens": 4000 if self.calls == 1 else 1060, "source": "api"},
            )

    class Orchestrator(FakeOrchestrator):
        async def execute_tool_call(self, *args, **kwargs):
            clock[0] += 60  # 工具执行不计入下一轮采样。
            return await super().execute_tool_call(*args, **kwargs)

    models = SequencedUsageModelManager()
    models._provider = Provider()
    manager = ChatManager(models, ChatStorage(storage_dir=str(tmp_path / "conversations")),
                          PromptStorage(storage_dir=str(tmp_path / "prompts")), tool_manager=FakeStreamingToolManager())
    manager.tool_orchestrator = Orchestrator()
    manager.run_manager = RunManager(repository=SQLiteRunRepository(manager.chat_repository.persistence))
    conversation = manager.create_conversation("流式用量")
    image = io.BytesIO()
    Image.new("RGB", (33, 65)).save(image, format="PNG")
    reference = manager.storage.save_import_file(conversation.metadata["id"], "diagram.png", image.getvalue(), mime_type="image/png")
    def vision_route(provider, model):
        route = fake_model_route(provider, model)
        route["capabilities"]["supports_vision"] = True
        return route
    monkeypatch.setattr(models, "get_route", vision_route)
    user_input_tokens = manager._rough_token_count_for_messages(manager._prepare_multimodal_messages([
        {"role": "user", "content": "读", "image_refs": [reference]},
    ]))

    async def scenario():
        try:
            chunks = [chunk async for chunk in stream_run(manager, conversation.metadata["id"], "读", model_id="fake-model",
                                                         parent_node_id=conversation.root_node_id,
                                                         image_refs=[reference])]
            assert not [chunk for chunk in chunks if chunk.get("error")]
            usage_events = [chunk for chunk in chunks if chunk.get("event_type") == "usage_updated"]
            reported = [chunk["usage_info"]["total_tokens"] for chunk in usage_events if chunk["usage_info"]["source"] == "api"]
            assert reported == [4000, 1060]
            rates = [chunk["generation_rate"] for chunk in usage_events if chunk.get("generation_rate")]
            assert rates[-1] == {"instant": 0.0, "low": 30.0, "peak": 60.0, "avg": 45.0}
            assert any(rate["instant"] == 60.0 for rate in rates)
            assert max(rate["peak"] for rate in rates) == 60
            assert usage_events[0]["usage_info"]["input_tokens"] > 0
            assert usage_events[0]["usage_info"]["output_tokens"] == 1
            restored = manager.get_conversation(conversation.metadata["id"])
            usage = restored.nodes[restored.current_node_id]["usage"]
            assert usage["active_context_usage"]["total_tokens"] == 1060
            assert usage["turn_usage"]["total_tokens"] == 5060
            first_sources = usage_events[0]["usage_info"]["input_breakdown"]
            last_sources = usage_events[-1]["usage_info"]["input_breakdown"]
            assert first_sources["history"] == 0
            assert last_sources["history"] > 0
            assert first_sources["user_input"] == last_sources["user_input"] == user_input_tokens
            assert first_sources["tool_schema"] == last_sources["tool_schema"] > 0
            assert usage["active_context_usage"]["input_breakdown"] == last_sources
            assert "input_breakdown" not in usage["turn_usage"]
            committed_usage = [
                chunk["payload"]["usage"] for chunk in chunks
                if chunk.get("event_type") == "message_committed" and chunk["payload"].get("usage")
            ]
            assert [item["input_breakdown"] for item in committed_usage] == [first_sources, last_sources]
            # 来源拆分仍是统一粗估；真实用量到达后，总量按真实上下文加增量校准。
            assert sum(first_sources.values()) == usage_events[0]["usage_info"]["input_tokens"]
            second_live = usage_events[-2]["usage_info"]
            assert second_live["total_tokens"] > 4000
        finally:
            await manager.run_manager.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("content", [None, "正文", [{"type": "text", "text": "正文"}]])
def test_context_estimate_includes_reasoning_and_tool_arguments(content):
    from copy import deepcopy
    from test_stream_tool_approval import make_tool_call

    manager = ChatManager.__new__(ChatManager)
    calls = [make_tool_call(arguments={"query": "参数" * 100}) for _ in range(2)]
    message = {"content": content, "reasoning": "推理" * 100, "tool_calls": calls}
    original = deepcopy(message)
    baseline = manager._rough_token_count_for_messages([{"content": content}])

    assert manager._rough_token_count_for_messages([message]) >= baseline + 600
    assert manager._input_token_breakdown([message])["history"] >= baseline + 600
    assert message == original


@pytest.mark.parametrize("with_tools", [False, True])
def test_missing_provider_usage_preserves_prompt_context(tmp_path, with_tools):
    from backend.core.model.usage import estimated_usage
    from test_stream_tool_approval import FakeStreamingToolManager, make_tool_call

    class Provider:
        calls = 0

        async def generate_response_stream(self, model, messages, **kwargs):
            self.calls += 1
            tool_round = with_tools and self.calls == 1
            if tool_round:
                for _ in range(2):
                    yield StreamChunk(status=StreamStatus.CONTENT, event_type="reasoning_delta", text="推理" * 100)
                calls = [make_tool_call("filesystem__read_file", {"path": "文件" * 100}) for _ in range(2)]
                for index, call in enumerate(calls):
                    call["id"] = f"call-{index}"
                yield StreamChunk(status=StreamStatus.CONTENT, event_type="tool_calls_committed", tool_calls=calls)
            else:
                yield StreamChunk(status=StreamStatus.CONTENT, event_type="content_delta", text="好")
            yield StreamChunk(status=StreamStatus.COMPLETE, usage_info=estimated_usage(1),
                              metadata={"finish_reason": "tool_calls" if tool_round else "stop"})

    models = SequencedUsageModelManager()
    models._provider = Provider()
    manager = ChatManager(models, ChatStorage(storage_dir=str(tmp_path / "conversations")),
                          PromptStorage(storage_dir=str(tmp_path / "prompts")), tool_manager=FakeStreamingToolManager())
    manager.run_manager = RunManager(repository=SQLiteRunRepository(manager.chat_repository.persistence))
    conversation = manager.create_conversation("估算上下文")

    async def scenario():
        try:
            chunks = [chunk async for chunk in stream_run(manager, conversation.metadata["id"], "短", model_id="fake-model",
                                                         parent_node_id=conversation.root_node_id)]
            assert not [chunk for chunk in chunks if chunk.get("error")]
            events = [chunk["usage_info"] for chunk in chunks if chunk.get("event_type") == "usage_updated"]
            rounds = [chunk["payload"]["usage"] for chunk in chunks
                      if chunk.get("event_type") == "message_committed" and chunk["payload"].get("usage")]
            assert rounds[0]["input_tokens"] == events[0]["input_tokens"] > 1000
            assert events[-1]["total_tokens"] > events[-1]["output_tokens"]
            assert events[0]["input_breakdown"]["history"] == 0
            assert events[-1]["input_breakdown"]["user_input"] == 5
            if with_tools:
                assert rounds[0]["reasoning_tokens"] == 400
                assert rounds[0]["output_tokens"] >= 800
                assert events[-1]["input_tokens"] > rounds[0]["total_tokens"]
                assert events[-1]["input_breakdown"]["history"] >= 800
            else:
                assert events[-1]["input_tokens"] == events[0]["input_tokens"]
                assert events[-1]["input_breakdown"] == events[0]["input_breakdown"]
            restored = manager.get_conversation(conversation.metadata["id"])
            usage = restored.nodes[restored.current_node_id]["usage"]
            for key in ("input_tokens", "output_tokens", "total_tokens", "reasoning_tokens", "input_breakdown"):
                assert usage["active_context_usage"][key] == events[-1][key]
            assert usage["turn_usage"]["total_tokens"] == sum(item["total_tokens"] for item in rounds)
        finally:
            await manager.run_manager.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("cache_usage", [
    {"cached_tokens": 30_000},
    {"cache_creation_input_tokens": 5_000, "cache_read_input_tokens": 25_000},
])
def test_unconfirmed_rounds_extend_last_reported_context(tmp_path, cache_usage):
    from copy import deepcopy
    from test_stream_tool_approval import FakeStreamingToolManager, make_tool_call

    class Provider:
        requests = []

        async def generate_response_stream(self, model, messages, **kwargs):
            self.requests.append(deepcopy(messages))
            index = len(self.requests)
            yield StreamChunk(status=StreamStatus.CONTENT, event_type="content_delta", text="字" * 10)
            if index < 4:
                call = make_tool_call("filesystem__read_file", {"path": f"{index}.txt"})
                call["id"] = f"call-{index}"
                yield StreamChunk(status=StreamStatus.CONTENT, event_type="tool_calls_committed",
                                  tool_calls=[call])
            usage = None
            if index in {1, 4}:
                extra_cache = sum(cache_usage.get(key, 0) for key in (
                    "cache_creation_input_tokens", "cache_read_input_tokens",
                ))
                usage = {"input_tokens": 39_000 - extra_cache, "output_tokens": 1_000,
                         "total_tokens": 40_000, "source": "api", **cache_usage}
            yield StreamChunk(status=StreamStatus.COMPLETE, usage_info=usage,
                              metadata={"finish_reason": "tool_calls" if index < 4 else "stop"})

    models = SequencedUsageModelManager()
    models._provider = Provider()
    manager = ChatManager(models, ChatStorage(storage_dir=str(tmp_path / "conversations")),
                          PromptStorage(storage_dir=str(tmp_path / "prompts")), tool_manager=FakeStreamingToolManager())
    manager.run_manager = RunManager(repository=SQLiteRunRepository(manager.chat_repository.persistence))
    conversation = manager.create_conversation("真实用量加未确认增量")

    async def scenario():
        try:
            chunks = [chunk async for chunk in stream_run(
                manager, conversation.metadata["id"], "读文件", model_id="fake-model",
                parent_node_id=conversation.root_node_id,
            )]
            assert not [chunk for chunk in chunks if chunk.get("error")]
            usage_events = [chunk["usage_info"] for chunk in chunks if chunk.get("event_type") == "usage_updated"]
            assert len(usage_events) == 8
            for index in range(1, 4):
                previous_messages = [
                    *models._provider.requests[index - 1],
                    next(message for message in reversed(models._provider.requests[index])
                         if message.get("role") == "assistant"),
                ]
                added = manager._rough_token_count_for_messages(models._provider.requests[index]) - manager._rough_token_count_for_messages(previous_messages)
                live = usage_events[index * 2]
                assert live["total_tokens"] == usage_events[index * 2 - 1]["total_tokens"] + added + 10
                assert all(live[key] == value for key, value in cache_usage.items())
                assert live["total_tokens"] == sum(live.get(key, 0) for key in (
                    "input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
                ))
            assert usage_events[-2]["total_tokens"] > 40_000
            assert usage_events[-1]["total_tokens"] == 40_000
            restored = manager.get_conversation(conversation.metadata["id"])
            usage = restored.nodes[restored.current_node_id]["usage"]
            assert usage["active_context_usage"]["total_tokens"] == 40_000
            assert usage["turn_usage"]["total_tokens"] == sum(event["total_tokens"] for event in usage_events[1::2])
        finally:
            await manager.run_manager.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("change", [{"history": -1}, {"history": 1.5}, {"unknown": 1}])
def test_usage_rejects_invalid_input_sources(change):
    sources = {"history": 0, "user_input": 5, "system_prompt": 1000, "dynamic_prompt": 20, "tool_schema": 0}
    with pytest.raises(ValueError):
        canonical_usage_event({"input_breakdown": {**sources, **change}})


def test_usage_rejects_incomplete_input_sources():
    with pytest.raises(ValueError):
        canonical_usage_event({"input_breakdown": {"history": 0}})
