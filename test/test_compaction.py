import asyncio
import json
import os
import shutil
import sys
import tempfile
import pytest

sys.path.insert(0, ".")

from backend.core.chat.chat_manager import ChatManager
from backend.core.chat.canonical_reader import messages_by_node
from backend.core.chat.compact import COMPACT_MAX_OUTPUT_TOKENS, COMPACT_SUMMARY_MAX_TOKENS, get_auto_compact_threshold
from backend.core.chat.conversation import Conversation
from backend.core.chat.node import NodeManager
from backend.core.config.config import cfg
from backend.core.config.types import Message, Role, StreamChunk, StreamController, StreamStatus
from backend.core.storage.chat_storage import ChatStorage
from backend.core.storage.prompt_storage import PromptStorage
from backend.api.routes import conversations as conversation_routes
from backend.api.routes.run_control import stop_run_tree
from model_route_support import fake_model_route
from backend.core.persistence import SQLiteRunRepository
from backend.core.runs import RunManager, RunStatus, canonical_usage_event
from backend.tests.run_journal_support import commit_records, message_record, stream_run


class CompactProvider:
    def __init__(self):
        self.calls = []
        self.stream_calls = []

    async def generate_response_stream(
        self,
        model,
        messages,
        stream_controller: StreamController = None,
        **kwargs,
    ):
        call = {"model": model, "messages": messages, **kwargs}
        self.stream_calls.append(call)
        compact = kwargs.get("max_tokens") == COMPACT_MAX_OUTPUT_TOKENS
        if compact:
            self.calls.append(call)
        text = "<summary>Current task: continue the current task.</summary>" if compact else "streamed answer"
        total = 42 if compact else 9
        yield StreamChunk(
            status=StreamStatus.START,
            content=None,
            node_id=stream_controller.node_id,
            conversation_id=stream_controller.conversation_id,
            error=None,
            tokens_used=0,
        )
        if compact:
            yield StreamChunk(
                status=StreamStatus.CONTENT,
                event_type="reasoning_delta",
                text="临时推理",
            )
        yield StreamChunk(
            status=StreamStatus.CONTENT,
            content=None,
            event_type="content_delta",
            text=text,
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
                "input_tokens": total - 2,
                "output_tokens": 2,
                "total_tokens": total,
                "source": "api",
                "raw": {"total_tokens": total},
            },
        )


class CompactModelManager:
    def __init__(self):
        self.provider = CompactProvider()
        self.model_list = {"fake": ["fake-model"]}

    def get_route(self, provider, model):
        route = fake_model_route(provider, model)
        route["capabilities"]["context_length"] = 200000
        return route

    def get_model(self, provider, model, is_async=False):
        return self.provider

    def get_model_metadata(self, provider_id, model_name):
        return self.get_route(provider_id, model_name)["capabilities"]


def _message(role, content):
    return Message(
        {
            "id": f"{role}-{content}",
            "role": role,
            "content": content,
            "timestamp": 1,
        }
    )


async def _drain(stream):
    async for _ in stream:
        pass


def _manager(tmp):
    storage = ChatStorage(storage_dir=os.path.join(tmp, "conversations"))
    prompts = PromptStorage(storage_dir=os.path.join(tmp, "prompts"))
    manager = ChatManager(CompactModelManager(), storage, prompts)
    manager.run_manager = RunManager(repository=SQLiteRunRepository(manager.chat_repository.persistence))
    return manager


def _messages_for_node(manager, conversation_id, node_id):
    return messages_by_node(manager.chat_repository, conversation_id, [node_id]).get(node_id, [])


def _add_turn(
    manager, conv, user_content, assistant_content=None, *,
    import_files=None, image_refs=None, parent_id=None, focus=True, usage_info=None,
):
    parent_id = parent_id or conv.current_node_id
    node = NodeManager.create_node(parent_id=parent_id, model_id="fake-model")
    conv.add_node(node, parent_id, focus=focus)
    manager.chat_repository.save(conv)
    manager.chat_repository.ensure_branch(
        conv, node["id"], provider_id="fake", model_id="fake-model",
        focus_node_id=conv.current_node_id,
    )
    records = [message_record("user", user_content, **(
        {"import_files": import_files} if import_files else {}
    ), **({"image_refs": image_refs} if image_refs else {}))]
    if assistant_content is not None:
        usage = canonical_usage_event(usage_info) if usage_info else {}
        records.append(message_record("assistant", assistant_content, **(
            {"usage": {key: value for key, value in usage.items() if key != "event_type"}} if usage else {}
        )))
    asyncio.run(commit_records(
        manager.chat_repository, conv.metadata["id"], node["id"], records,
        status=RunStatus.COMPLETED if assistant_content is not None else RunStatus.CANCELLED,
    ))
    return node


def _add_compact_node(manager, conv, summary, *, trigger="manual", pre_tokens=100, messages_to_keep=0):
    parent_id = conv.current_node_id
    node = NodeManager.create_node(parent_id=parent_id, model_id="fake-model")
    conv.add_node(node, parent_id)
    manager.chat_repository.save(conv)
    boundary = message_record(
        "system", "Conversation compacted", subtype="compact_boundary", audience="internal",
        data={
            "trigger": trigger, "pre_tokens": pre_tokens,
            "messages_to_keep": messages_to_keep,
            "last_pre_compact_message_id": parent_id,
        },
    )
    asyncio.run(commit_records(manager.chat_repository, conv.metadata["id"], node["id"], [
        boundary,
        message_record("user", summary, subtype="compact_summary",
                       data={"boundary_message_id": boundary["message_id"]}),
        message_record("assistant", "上下文压缩已完成。", audience="internal"),
    ]))
    return node


def test_compact_uses_plain_node_without_embedded_messages():
    node = NodeManager.create_node(parent_id="parent-1", model_id="fake-model")

    assert node["parent_id"] == "parent-1"
    assert node["model_id"] == "fake-model"
    assert "system_message" not in node
    assert "user_message" not in node
    assert "assistant_message" not in node


def test_model_context_starts_at_latest_compact_summary():
    tmp = tempfile.mkdtemp(prefix="chattree_compact_projection_")
    try:
        manager = _manager(tmp)
        conv = manager.create_conversation("compact projection")
        conv.metadata["provider_id"] = "fake"
        conv.metadata["model_id"] = "fake-model"
        _add_turn(manager, conv, "old question", "old answer")
        _add_compact_node(manager, conv, "Summary:\nold question was answered", messages_to_keep=0)
        _add_turn(manager, conv, "new question")

        messages = manager._prepare_messages_for_api_with_conversation(conv)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    contents = [message["content"] for message in messages]
    assert any("This session is being continued" in content for content in contents)
    assert contents[-1] == "new question"
    assert "old question" not in contents
    assert "old answer" not in contents
    assert "Conversation compacted" not in contents
    sources = manager._input_token_breakdown(messages)
    assert sources["history"] > 0
    assert sources["user_input"] == manager._rough_token_count_for_messages([messages[-1]])
    assert sources["system_prompt"] == sources["dynamic_prompt"] == 0
    assert sum(sources.values()) == manager._rough_token_count_for_messages(messages)


def test_manual_compact_saves_boundary_summary_and_moves_current_node():
    tmp = tempfile.mkdtemp(prefix="chattree_compact_")
    try:
        manager = _manager(tmp)
        conv = manager.create_conversation("manual compact")
        conv.metadata["provider_id"] = "fake"
        conv.metadata["model_id"] = "fake-model"
        _add_turn(manager, conv, "old question", "old answer")

        result = asyncio.run(manager.compact_conversation(conv.metadata["id"]))

        reloaded = manager.get_conversation(conv.metadata["id"])
        current = reloaded.nodes[reloaded.current_node_id]
        assert result["node_id"] == reloaded.current_node_id
        assert current["usage"]["turn_usage"]["total_tokens"] == 42
        assert current["usage"]["branch_usage"]["total_tokens"] == 42
        assert current["usage"]["active_context_usage"]["total_tokens"] == 42
        messages = _messages_for_node(manager, conv.metadata["id"], current["id"])
        boundary = next(message for message in messages if message.get("subtype") == "compact_boundary")
        summary = next(message for message in messages if message.get("subtype") == "compact_summary")
        assert boundary["trigger"] == "manual"
        assert summary["role"] == Role.USER
        assert summary["audience"] == "both"
        assert summary["boundary_message_id"] == boundary["id"]
        assert "continue the current task" in summary["content"]
        assert "<analysis>" not in summary["content"]
        compact_run = next(run for run in manager.run_manager.list_runs(conv.metadata["id"]) if run["kind"] == "direct_response")
        assert not any(record["record_type"] == "reasoning_delta" for record in manager.run_manager.read_records(compact_run["run_id"]))

        compact_call = manager.model_manager.provider.calls[-1]
        assert compact_call["tools"] is None
        assert compact_call["tool_choice"] is None
        assert compact_call["max_tokens"] == 64_000
        assert "temperature" not in compact_call
        assert compact_call["messages"][-1]["role"] == "user"
        assert "CRITICAL: Respond with TEXT ONLY. Do NOT call any tools." in compact_call["messages"][-1]["content"]
        assert "within 6,000 tokens" in compact_call["messages"][-1]["content"]
        assert "omit lower-priority" in compact_call["messages"][-1]["content"]
        assert "Current task" in compact_call["messages"][-1]["content"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_compact_restores_recent_import_file_context_after_summary():
    tmp = tempfile.mkdtemp(prefix="chattree_compact_files_")
    try:
        manager = _manager(tmp)
        conv = manager.create_conversation("file restore")
        conv.metadata["provider_id"] = "fake"
        conv.metadata["model_id"] = "fake-model"
        manager.storage.save_import_file(conv.metadata["id"], "notes.txt", "important file facts".encode("utf-8"))
        _add_turn(
            manager,
            conv,
            "'''USER MENTIONED FILES: notes.txt '''\n\n<file>\nstale inline copy\n</file>\n\n---\n\nuse this file",
            "read it",
        )

        asyncio.run(manager.compact_conversation(conv.metadata["id"], messages_to_keep=0))

        reloaded = manager.get_conversation(conv.metadata["id"])
        compact_node = reloaded.nodes[reloaded.current_node_id]
        boundary = next(
            message for message in _messages_for_node(manager, conv.metadata["id"], compact_node["id"])
            if message.get("subtype") == "compact_boundary"
        )
        restored = boundary["restored_files"]
        assert restored == [{"filename": "notes.txt", "content": "important file facts", "truncated": False}]

        messages = manager._prepare_messages_for_api_with_conversation(reloaded)
        contents = [message["content"] for message in messages]
        summary_index = next(i for i, content in enumerate(contents) if "This session is being continued" in content)
        restored_index = next(i for i, content in enumerate(contents) if "Restored file context" in content)
        assert restored_index > summary_index
        assert "notes.txt" in contents[restored_index]
        assert "important file facts" in contents[restored_index]
        assert "stale inline copy" not in contents[restored_index]
        sources = manager._input_token_breakdown(messages)
        assert sources["history"] == manager._rough_token_count_for_messages(messages)
        assert sources["user_input"] == sources["system_prompt"] == sources["dynamic_prompt"] == 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_import_file_references_are_injected_as_model_context_without_mutating_user_text():
    tmp = tempfile.mkdtemp(prefix="chattree_import_context_")
    try:
        manager = _manager(tmp)
        conv = manager.create_conversation("file references")
        reference = manager.storage.save_import_file(conv.metadata["id"], "notes with space.txt", "important file facts".encode("utf-8"))
        _add_turn(
            manager,
            conv,
            "请根据这个文件回答",
            import_files=[reference],
        )

        messages = manager._prepare_messages_for_api_with_conversation(conv)

        assert messages[-2]["role"] == "user"
        assert messages[-2]["content"] == "请根据这个文件回答"
        assert "import_files" not in messages[-2]
        assert messages[-1]["role"] == "system"
        assert "用户附件 `notes with space.txt`" in messages[-1]["content"]
        assert "important file facts" in messages[-1]["content"]
        sources = manager._input_token_breakdown(messages)
        assert sources["user_input"] == manager._rough_token_count_for_messages(messages)
        assert sources["history"] == sources["system_prompt"] == sources["dynamic_prompt"] == 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_compact_restores_structured_import_file_references_after_summary():
    tmp = tempfile.mkdtemp(prefix="chattree_compact_structured_files_")
    try:
        manager = _manager(tmp)
        conv = manager.create_conversation("structured file restore")
        conv.metadata["provider_id"] = "fake"
        conv.metadata["model_id"] = "fake-model"
        reference = manager.storage.save_import_file(conv.metadata["id"], "notes with space.txt", "important file facts".encode("utf-8"))
        _add_turn(
            manager,
            conv,
            "use this file",
            "read it",
            import_files=[reference],
        )

        asyncio.run(manager.compact_conversation(conv.metadata["id"], messages_to_keep=0))

        reloaded = manager.get_conversation(conv.metadata["id"])
        compact_node = reloaded.nodes[reloaded.current_node_id]
        boundary = next(
            message for message in _messages_for_node(manager, conv.metadata["id"], compact_node["id"])
            if message.get("subtype") == "compact_boundary"
        )
        restored = boundary["restored_files"]
        assert restored == [{"filename": "notes with space.txt", "content": "important file facts", "truncated": False}]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_dialogue_history_compacts_retained_questions_and_keeps_attachment_references(tmp_path, monkeypatch):
    manager = _manager(str(tmp_path))
    monkeypatch.setitem(cfg.data, "experimental", {"dialogue_history_only": True})
    monkeypatch.setitem(cfg.data, "context_window", 200_000)
    conv = manager.create_conversation("长问答")
    conv.metadata.update(provider_id="fake", model_id="fake-model")
    cid = conv.metadata["id"]
    attachment = manager.storage.save_import_file(cid, "notes.txt", b"only-in-attachment")
    old = _add_turn(manager, conv, "附件有哪些问题？", "长" * 180_000, import_files=[attachment])
    asyncio.run(_drain(stream_run(manager, cid, "继续检查", model_id="fake-model", parent_node_id=old["id"])))
    summaries = manager.model_manager.provider.calls
    assert len(summaries) == 1
    summary_input = summaries[0]["messages"]
    assert any(attachment["blob"]["blob_id"] in m["content"] for m in summary_input)
    assert all("only-in-attachment" not in m["content"] for m in summary_input)
    request = manager.model_manager.provider.stream_calls[-1]["messages"]
    assert any("Current task: continue the current task." in m["content"] for m in request)
    assert [m["content"] for m in request if m.get("metadata", {}).get("input_source") == "user_input"] == ["继续检查"]
    assert all("only-in-attachment" not in m["content"] for m in request)


def test_messages_to_keep_preserves_latest_original_turn_after_summary():
    tmp = tempfile.mkdtemp(prefix="chattree_compact_keep_")
    try:
        manager = _manager(tmp)
        conv = manager.create_conversation("compact keep")
        conv.metadata["provider_id"] = "fake"
        conv.metadata["model_id"] = "fake-model"
        _add_turn(manager, conv, "first old question", "first old answer")
        _add_turn(manager, conv, "latest kept question", "latest kept answer")
        _add_compact_node(manager, conv, "Summary:\nolder work", messages_to_keep=1)
        contents = [message["content"] for message in manager._prepare_messages_for_api_with_conversation(conv)]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    assert any("This session is being continued" in content for content in contents)
    assert "latest kept question" in contents
    assert "latest kept answer" in contents
    assert "first old question" not in contents
    assert "first old answer" not in contents


@pytest.mark.parametrize("round_budget", [0, 32_000])
def test_tool_result_history_matches_live_rounds(tmp_path, monkeypatch, round_budget):
    import json
    from copy import deepcopy
    from unittest.mock import AsyncMock
    from test_stream_tool_approval import FakeStreamingToolManager, make_tool_call

    monkeypatch.setitem(cfg.data, "tools", {
        "max_result_length": 8_000, "max_round_result_length": round_budget,
    })
    manager = _manager(str(tmp_path))
    manager.tool_manager = FakeStreamingToolManager()
    raw_result = json.dumps({"content": "甲😀\n" * 5_000}, ensure_ascii=False)
    monkeypatch.setattr(manager.tool_manager, "execute_tool", AsyncMock(return_value=raw_result))
    monkeypatch.setattr(manager.tool_manager, "get_openai_tools", lambda: [
        {"type": "function", "function": {
            "name": name, "parameters": {"type": "object", "properties": {}},
        }} for name in ("grep", "read")
    ])
    batches = [
        [make_tool_call("grep", {"pattern": str(index)}) for index in range(5)],
        [make_tool_call("read", {"path": "long.txt", "line_count": 5_000})],
        [make_tool_call("grep", {"pattern": "最后一批"})],
    ]
    for round_index, batch in enumerate(batches):
        for index, call in enumerate(batch):
            call["id"] = f"call-{round_index}-{index}"
    conversation = manager.create_conversation("工具结果历史重放")
    cid = conversation.metadata["id"]

    class Provider(CompactProvider):
        def __init__(self):
            super().__init__()
            self.requests = []
            self.replays = []

        async def generate_response_stream(self, model, messages, stream_controller=None, **kwargs):
            index = len(self.requests)
            self.requests.append(deepcopy(messages))
            if index:
                self.replays.append(manager._prepare_messages_for_api_with_conversation(
                    manager.get_conversation(cid),
                ))
            async for chunk in super().generate_response_stream(
                model, messages, stream_controller=stream_controller, **kwargs,
            ):
                if chunk["status"] == StreamStatus.COMPLETE and index < len(batches):
                    yield StreamChunk(
                        status=StreamStatus.CONTENT, event_type="tool_calls_committed",
                        tool_calls=batches[index],
                    )
                    chunk["metadata"] = {"finish_reason": "tool_calls"}
                yield chunk

    provider = Provider()
    manager.model_manager.provider = provider

    async def scenario():
        try:
            chunks = [chunk async for chunk in stream_run(
                manager, cid, "用户原文" * 3_000, model_id="fake-model",
                parent_node_id=conversation.root_node_id,
            )]
            assert not [chunk for chunk in chunks if chunk.get("error")]
            assert len(provider.requests) == len(batches) + 1
            reloaded = _manager(str(tmp_path))
            try:
                provider.replays.append(reloaded._prepare_messages_for_api_with_conversation(
                    reloaded.get_conversation(cid),
                ))
                for live, replay in zip([*provider.requests[1:], provider.requests[-1]], provider.replays):
                    fields = ("role", "content", "tool_call_id", "name")
                    assert [
                        {key: message[key] for key in fields} for message in replay if message["role"] == "tool"
                    ] == [
                        {key: message[key] for key in fields} for message in live if message["role"] == "tool"
                    ]
                tools = [message for message in provider.requests[-1] if message["role"] == "tool"]
                assert tools[5]["content"] == raw_result
                assert json.loads(tools[-1]["content"])["read_more"]
                assert any(message["content"].startswith("persisted:") for message in tools) == bool(round_budget)
                assert any(message["content"] == "用户原文" * 3_000 for message in provider.replays[-1])
            finally:
                await reloaded.run_manager.close()
        finally:
            await manager.run_manager.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("focus_new_node", [True, False])
def test_send_message_auto_compacts_at_configured_window_threshold(monkeypatch, focus_new_node):
    tmp = tempfile.mkdtemp(prefix="chattree_auto_compact_")
    try:
        manager = _manager(tmp)
        monkeypatch.setitem(cfg.data, "context_window", 200_000)
        monkeypatch.setattr(
            manager.model_manager,
            "get_model_metadata",
            lambda provider_id, model_name: {"context_length": 1_000_000},
        )
        conv = manager.create_conversation("auto compact")
        conv.metadata["provider_id"] = "fake"
        conv.metadata["model_id"] = "fake-model"

        old_usage = {
            "input_tokens": 179_999,
            "output_tokens": 1,
            "total_tokens": 180_000,
            "source": "api",
        }
        old = _add_turn(
            manager,
            conv,
            "old question",
            "old answer",
            usage_info=old_usage,
        )
        old["usage"]["active_context_usage"] = {
            "input_tokens": 179_999,
            "output_tokens": 1,
            "total_tokens": 180_000,
            "source": "api",
        }
        target_parent_id = old["id"]
        _add_turn(manager, conv, "other branch", "other answer", parent_id=conv.root_node_id, focus=False)
        manager.chat_repository.save(conv)

        async def start_after_compact():
            return [chunk async for chunk in stream_run(
                manager, conv.metadata["id"], "new question",
                model_id="fake-model", parent_node_id=target_parent_id,
                focus_new_node=focus_new_node,
            )]

        chunks = asyncio.run(start_after_compact())
        run_id = chunks[-1]["run_id"]
        target_node_id = chunks[-1]["node_id"]

        reloaded = manager.get_conversation(conv.metadata["id"])
        assert reloaded.current_node_id == (target_node_id if focus_new_node else target_parent_id)
        reloaded.switch_to_node(target_node_id)
        chain = reloaded.get_node_chain(reloaded.current_node_id)
        compact_nodes = [
            node for node in chain
            if any(message.get("subtype") == "compact_boundary" for message in _messages_for_node(manager, conv.metadata["id"], node["id"]))
        ]
        assert compact_nodes
        assert compact_nodes[-1]["id"] == chain[-2]["id"]
        boundary = next(
            message for message in _messages_for_node(manager, conv.metadata["id"], chain[-2]["id"])
            if message.get("subtype") == "compact_boundary"
        )
        assert boundary["trigger"] == "auto"
        assert chain[-2]["parent_id"] == target_parent_id
        user_message = next(
            message for message in _messages_for_node(manager, conv.metadata["id"], chain[-1]["id"])
            if message.get("role") == Role.USER
        )
        assert user_message["content"] == "new question"
        assert chain[-1]["parent_id"] == chain[-2]["id"]
        child = next(record for record in manager.run_manager.read_records(run_id)
                     if record["record_type"] == "child_run_started")
        assert child["kind"] == "direct_response"
        assert child["target_node_id"] == chain[-2]["id"]
        child_records = manager.run_manager.read_records(child["child_run_id"])
        assert child_records[0]["created_by_run_id"] == run_id
        assert child_records[-1]["status"] == "completed"
        assert chain[-1]["usage"]["turn_usage"]["total_tokens"] == 9
        assert chain[-1]["usage"]["branch_usage"]["total_tokens"] == 180_051
        assert chain[-1]["usage"]["active_context_usage"]["total_tokens"] == 9
        assert len(manager.model_manager.provider.calls) == 1

        asyncio.run(_drain(stream_run(manager,
            conv.metadata["id"],
            "follow-up after compact",
            model_id="fake-model",
            parent_node_id=reloaded.current_node_id,
        )))

        reloaded = manager.get_conversation(conv.metadata["id"])
        chain = reloaded.get_node_chain(reloaded.current_node_id)
        compact_nodes = [
            node for node in chain
            if any(message.get("subtype") == "compact_boundary" for message in _messages_for_node(manager, conv.metadata["id"], node["id"]))
        ]
        assert len(compact_nodes) == 1
        assert chain[-1]["usage"]["turn_usage"]["total_tokens"] == 9
        assert chain[-1]["usage"]["branch_usage"]["total_tokens"] == 180_060
        assert chain[-1]["usage"]["active_context_usage"]["total_tokens"] == 9
        assert len(manager.model_manager.provider.calls) == 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_compact_route_delegates_to_chat_manager():
    class FakeManager:
        def __init__(self):
            self.called_with = None

        def get_conversation(self, conversation_id):
            return Conversation(conversation_id=conversation_id)

        async def compact_conversation(self, conversation_id, **kwargs):
            self.called_with = (conversation_id, kwargs)
            return {"conversation_id": conversation_id, "node_id": "compact-1"}

    async def run():
        manager = FakeManager()
        response = await conversation_routes.compact_conversation(
            "conv-1",
            conversation_routes.ConversationCompactRequest(
                custom_instructions="focus on files",
                model_id="fake-model",
                provider_id="fake",
            ),
            manager,
        )
        assert response == {"conversation_id": "conv-1", "node_id": "compact-1"}
        assert manager.called_with == (
            "conv-1",
            {
                "custom_instructions": "focus on files",
                "model_id": "fake-model",
                "provider_id": "fake",
                "trigger": "manual",
                "messages_to_keep": 1,
            },
        )

    asyncio.run(run())


def test_compact_wait_keeps_other_conversations_responsive(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()

    class WaitingProvider(CompactProvider):
        async def generate_response_stream(self, *args, **kwargs):
            async for chunk in super().generate_response_stream(*args, **kwargs):
                yield chunk
                if kwargs.get("max_tokens") == COMPACT_MAX_OUTPUT_TOKENS and chunk.get("event_type") == "content_delta":
                    entered.set()
                    await release.wait()

    manager = _manager(str(tmp_path))
    manager.model_manager.provider = WaitingProvider()
    conv = manager.create_conversation("waiting compact")
    other = manager.create_conversation("other conversation")
    for item in [conv, other]:
        item.metadata.update(provider_id="fake", model_id="fake-model")
        _add_turn(manager, item, "old question", "old answer")

    async def run():
        compact = asyncio.create_task(manager.compact_conversation(conv.metadata["id"]))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await asyncio.wait_for(_drain(stream_run(
                manager, other.metadata["id"], "new question", parent_node_id=other.current_node_id,
            )), 2)
            assert not compact.done()
            run = next(r for r in manager.run_manager.list_runs(conv.metadata["id"]) if r["kind"] == "direct_response")
            events = manager.run_manager.read_events(run["run_id"])
            assert any(event["event_type"] == "process_content_delta" for event in events)
        finally:
            release.set()
        await compact
        await manager.run_manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("stop_parent", [False, True])
def test_compact_stop_closes_stream_without_committing_boundary(tmp_path, partial, stop_parent):
    entered, closed = asyncio.Event(), asyncio.Event()

    class WaitingProvider(CompactProvider):
        async def generate_response_stream(self, *args, **kwargs):
            try:
                if partial:
                    yield {"status": StreamStatus.CONTENT, "event_type": "content_delta", "text": "unfinished summary"}
                entered.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

    manager = _manager(str(tmp_path))
    manager.model_manager.provider = WaitingProvider()
    conv = manager.create_conversation("cancel compact")
    conv.metadata.update(provider_id="fake", model_id="fake-model")
    _add_turn(manager, conv, "original evidence", "original answer")

    async def run():
        parent = None
        if stop_parent:
            parent = await manager.run_manager.create_run(
                conversation_id=conv.metadata["id"], kind="chat", target_node_id=conv.current_node_id,
                metadata={"provider_id": "fake", "model_id": "fake-model", "permission_mode": "default", "task_context_mode": "attached"},
            )
        task = asyncio.create_task(manager.compact_conversation(
            conv.metadata["id"], trigger="auto" if parent else "manual",
            created_by_run_id=parent.run_id if parent else None,
        ))
        await asyncio.wait_for(entered.wait(), 2)
        run = next(r for r in manager.run_manager.list_runs(conv.metadata["id"]) if r["kind"] == "direct_response")
        assert run["cancellation_parent_run_id"] == (parent.run_id if parent else None)
        await stop_run_tree(parent.run_id if parent else run["run_id"], run_manager=manager.run_manager, chat_manager=manager)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert closed.is_set()
        assert not manager._active_controllers
        records = manager.run_manager.read_records(run["run_id"])
        assert records[-1]["status"] == "cancelled"
        assert sum(r["record_type"] == "run_finished" for r in records) == 1
        assert not any(r.get("subtype") in {"compact_boundary", "compact_summary"} for r in records)
        assert manager.run_manager.repository.get_run(run["run_id"])["committed_at"] is not None
        assert manager.run_manager.producer_registry.task_for(run["run_id"]) is None
        context = manager._prepare_messages_for_api_with_conversation(manager.get_conversation(conv.metadata["id"]))
        assert "original evidence" in [m["content"] for m in context]
        if parent:
            await manager.run_manager.finish_run(parent.run_id, RunStatus.CANCELLED)
        await manager.run_manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("ending", ["error", "length", "eof", "empty", "oversized"])
def test_incomplete_compact_never_becomes_model_context(tmp_path, ending):
    class IncompleteProvider(CompactProvider):
        async def generate_response_stream(self, *args, **kwargs):
            self.calls.append(kwargs)
            if ending != "empty":
                text = "中" * (COMPACT_SUMMARY_MAX_TOKENS + 1) if ending == "oversized" else "unfinished summary"
                yield {"status": StreamStatus.CONTENT, "event_type": "content_delta", "text": text}
            if ending == "error":
                yield {"status": StreamStatus.ERROR, "error": "provider failed"}
            elif ending != "eof":
                yield {"status": StreamStatus.COMPLETE, "metadata": {"finish_reason": "length" if ending == "length" else "stop"}}

    manager = _manager(str(tmp_path))
    manager.model_manager.provider = IncompleteProvider()
    conv = manager.create_conversation("incomplete compact")
    conv.metadata.update(provider_id="fake", model_id="fake-model")
    _add_turn(manager, conv, "original evidence", "original answer")

    async def run():
        with pytest.raises(RuntimeError):
            await manager.compact_conversation(conv.metadata["id"])
        run = next(r for r in manager.run_manager.list_runs(conv.metadata["id"]) if r["kind"] == "direct_response")
        records = manager.run_manager.read_records(run["run_id"])
        assert records[-1]["status"] == "failed"
        assert not any(r.get("subtype") in {"compact_boundary", "compact_summary"} for r in records)
        assert len(manager.model_manager.provider.calls) == 1
        assert manager.run_manager.repository.get_run(run["run_id"])["committed_at"] is not None
        assert not manager._active_controllers
        context = manager._prepare_messages_for_api_with_conversation(manager.get_conversation(conv.metadata["id"]))
        assert "original evidence" in [m["content"] for m in context]
        assert "unfinished summary" not in [m["content"] for m in context]
        await manager.run_manager.close()

    asyncio.run(run())


def test_compact_accepts_body_within_hard_limit_above_prompt_target(tmp_path):
    class LongSummaryProvider(CompactProvider):
        async def generate_response_stream(self, *args, **kwargs):
            yield {"status": StreamStatus.CONTENT, "event_type": "content_delta", "text": "中" * 15_000}
            yield {"status": StreamStatus.COMPLETE, "metadata": {"finish_reason": "stop"}, "tokens_used": 15_000}

    manager = _manager(str(tmp_path))
    manager.model_manager.provider = LongSummaryProvider()
    conv = manager.create_conversation("long compact body")
    conv.metadata.update(provider_id="fake", model_id="fake-model")
    _add_turn(manager, conv, "original evidence", "original answer")

    result = asyncio.run(manager.compact_conversation(conv.metadata["id"]))
    summary = next(message for message in _messages_for_node(manager, conv.metadata["id"], result["node_id"])
                   if message.get("subtype") == "compact_summary")
    assert summary["content"] == "中" * 15_000


def test_auto_compact_threshold_uses_90_percent_of_current_model_window():
    assert get_auto_compact_threshold(200000) == 180000
    assert get_auto_compact_threshold(32000) == 28800


@pytest.mark.parametrize("last_usage", [9, 180_200])
def test_agent_loop_compacts_multiple_times_in_same_node(tmp_path, monkeypatch, last_usage):
    from copy import deepcopy
    from backend.core.transcript import TranscriptAssembler
    from backend.core.chat.canonical_reader import compact_metadata_by_node
    from backend.core.chat.prune_summary import build_prune_packets
    from test_stream_tool_approval import FakeStreamingToolManager, make_tool_call

    manager = _manager(str(tmp_path))
    manager.tool_manager = FakeStreamingToolManager()
    monkeypatch.setitem(cfg.data, "context_window", 200_000)
    conversation = manager.create_conversation("同一运行多次压缩")
    cid = conversation.metadata["id"]
    assembler = TranscriptAssembler(manager.chat_repository.persistence)

    class Provider(CompactProvider):
        requests = []
        summaries = []
        live_items = []

        async def generate_response_stream(self, model, messages, stream_controller=None, **kwargs):
            if kwargs.get("max_tokens") == COMPACT_MAX_OUTPUT_TOKENS:
                records = manager.run_manager.read_records(stream_controller.run_id)
                calls = {call["ref"] for record in records for call in record.get("tool_calls", [])}
                results = {record["ref"] for record in records if record["record_type"] == "tool_result_committed"}
                assert calls == results  # 压缩只发生在所有工具结果提交之后。
                self.summaries.append(deepcopy(messages))
                text = f"<summary>摘要第{len(self.summaries)}次：继续原任务。</summary>"
                yield StreamChunk(status=StreamStatus.CONTENT, event_type="content_delta", text=text)
                yield StreamChunk(status=StreamStatus.COMPLETE, tokens_used=42, metadata={"finish_reason": "stop"})
                return
            self.requests.append(deepcopy(messages))
            index = len(self.requests)
            if index > 1:
                run = manager.run_manager.get_run(stream_controller.run_id)
                self.live_items.append(assembler.run_snapshot(
                    run, manager.run_manager.read_events(stream_controller.run_id),
                )["items"])
            yield StreamChunk(status=StreamStatus.CONTENT, event_type="content_delta", text=f"第{index}轮答复")
            if index < 3:
                call = make_tool_call("filesystem__read_file", {"path": f"{index}.txt"})
                call["id"] = f"call-{index}"
                yield StreamChunk(status=StreamStatus.CONTENT, event_type="tool_calls_committed", tool_calls=[call])
            total = [180_000, 180_100, last_usage][index - 1]
            yield StreamChunk(status=StreamStatus.COMPLETE, usage_info={
                "input_tokens": total - 2, "output_tokens": 2, "total_tokens": total, "source": "api",
            }, metadata={"finish_reason": "tool_calls" if index < 3 else "stop"})

    provider = Provider()
    manager.model_manager.provider = provider

    async def scenario():
        try:
            chunks = [chunk async for chunk in stream_run(
                manager, cid, "原始用户请求", model_id="fake-model", parent_node_id=conversation.root_node_id,
            )]
            assert not [chunk for chunk in chunks if chunk.get("error")]
            run_id, node_id = chunks[-1]["run_id"], chunks[-1]["target_node_id"]
            records = manager.run_manager.read_records(run_id)
            boundaries = [record for record in records if record.get("subtype") == "compact_boundary"]
            summaries = [record for record in records if record.get("subtype") == "compact_summary"]
            count = 2 if last_usage == 9 else 3
            assert len(boundaries) == len(summaries) == len(provider.summaries) == count
            assert len(provider.requests) == 3
            for index in range(1, 3):
                contents = [message["content"] for message in provider.requests[index]]
                assert any(f"摘要第{index}次" in content for content in contents)
                assert "原始用户请求" not in contents
                assert not any(message.get("tool_calls") or message.get("role") == "tool" for message in provider.requests[index])
                compact_items = [item for item in provider.live_items[index - 1] if item["type"] == "compact"]
                assert len(compact_items) == index
            assert any(message.get("role") == "tool" for message in provider.summaries[0])
            assert any(message.get("content") == "原始用户请求" for message in provider.summaries[0])
            reloaded = manager.get_conversation(cid)
            assert reloaded.current_node_id == node_id
            assert len(reloaded.nodes) == 2
            assert all(record["messages_to_keep"] == 0 for record in (b["data"] for b in boundaries))
            assert [s["data"]["boundary_message_id"] for s in summaries] == [b["message_id"] for b in boundaries]
            context = manager._prepare_messages_for_api_with_conversation(reloaded)
            assert any(f"摘要第{count}次" in message["content"] for message in context)
            assert not any("原始用户请求" in message["content"] or "摘要第1次" in message["content"] for message in context)
            assert (context[-1]["content"] == "第3轮答复") == (last_usage == 9)
            compact_metadata = compact_metadata_by_node(manager.chat_repository, cid, [node_id])
            assert compact_metadata[node_id]["last_pre_compact_message_id"] == boundaries[-1]["data"]["last_pre_compact_message_id"]
            packets = build_prune_packets(
                reloaded, reloaded.root_node_id,
                {node_id: _messages_for_node(manager, cid, node_id)},
                compact_metadata_by_node=compact_metadata,
            )
            segments = packets["branch_packets"][0]["segments"]
            assert f"摘要第{count}次" in segments[0]["content"]
            if last_usage == 9:
                assert segments[1]["turns"][0]["assistant"]["content"] == "第3轮答复"
            else:
                assert len(segments) == 1
            usage = reloaded.nodes[node_id]["usage"]
            assert usage["turn_usage"]["total_tokens"] == 180_000 + 180_100 + last_usage + 42 * count
            expected_active = last_usage if last_usage == 9 else summaries[-1]["usage"]["total_tokens"]
            assert usage["active_context_usage"]["total_tokens"] == expected_active
            state = manager.run_manager.timeline_snapshot(run_id)["state"]
            assert state["usage_info"]["total_tokens"] == expected_active
            assert state["answer"] == "第3轮答复"
            items = assembler.snapshot(cid, node_id)["items"]
            expected_types = ["user_message", "assistant_process", "compact", "assistant_process", "compact", "assistant_answer"]
            if count == 3:
                expected_types.append("compact")
            assert [item["type"] for item in items] == expected_types
            assert len([item for item in items if item["type"] == "compact"]) == count
            assert len({item["id"] for item in items}) == len(items)
            assert [item["content"] for item in items if item["type"] == "user_message"] == ["原始用户请求"]
            assert [item["content"] for item in items if item["type"] == "assistant_answer"] == ["第3轮答复"]
            assert sum(record["record_type"] == "tool_result_committed" for record in records) == 2
            assert manager.run_manager.repository.get_run(run_id)["committed_at"] is not None
            assert not manager._active_controllers
        finally:
            await manager.run_manager.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("with_tool", [False, True])
@pytest.mark.parametrize("ending", ["error", "length", "empty"])
def test_failed_in_run_compaction_resumes_without_repeating_completed_work(tmp_path, monkeypatch, with_tool, ending):
    from backend.api.routes.messages import retry_message_run
    from backend.core.runs import ProducerRegistry
    from test_stream_tool_approval import FakeStreamingToolManager, make_tool_call

    manager = _manager(str(tmp_path))
    manager.tool_manager = FakeStreamingToolManager()
    monkeypatch.setitem(cfg.data, "context_window", 200_000)
    conversation = manager.create_conversation("压缩失败恢复原阶段")
    cid = conversation.metadata["id"]

    async def read_file(*args, **kwargs):
        # 工具结果须大于本轮移除的请求时间提示，才能把净用量推过阈值。
        return "文件正文" * 32

    monkeypatch.setattr(manager.tool_manager, "execute_tool", read_file)

    class Provider(CompactProvider):
        closed = False
        compact_succeeds = False

        async def generate_response_stream(self, model, messages, **kwargs):
            if kwargs.get("max_tokens") == COMPACT_MAX_OUTPUT_TOKENS:
                self.calls.append("compact")
                try:
                    if self.compact_succeeds:
                        yield StreamChunk(status=StreamStatus.CONTENT, event_type="content_delta", text="<summary>原始请求和已完成工作。</summary>")
                        yield StreamChunk(status=StreamStatus.COMPLETE, tokens_used=42, metadata={"finish_reason": "stop"})
                    else:
                        if ending != "empty":
                            yield StreamChunk(status=StreamStatus.CONTENT, event_type="content_delta", text="未完成的摘要")
                        if ending == "error":
                            yield StreamChunk(status=StreamStatus.ERROR, error="摘要生成失败")
                        else:
                            yield StreamChunk(status=StreamStatus.COMPLETE, metadata={"finish_reason": "length" if ending == "length" else "stop"})
                finally:
                    self.closed = True
                return
            self.calls.append("response")
            first = self.calls.count("response") == 1
            yield StreamChunk(status=StreamStatus.CONTENT, event_type="content_delta", text="原始答复" if first else "工具执行后的答复")
            if first and with_tool:
                yield StreamChunk(status=StreamStatus.CONTENT, event_type="tool_calls_committed",
                                  tool_calls=[make_tool_call("filesystem__read_file", {"path": "1.txt"})])
            # 工具轮次的已确认用量尚未越线；新增工具结果使上下文达到阈值。
            total = (179_999 if with_tool else 180_000) if first else 9
            yield StreamChunk(status=StreamStatus.COMPLETE,
                              usage_info={"input_tokens": total - 2, "output_tokens": 2, "total_tokens": total, "source": "api"},
                              metadata={"finish_reason": "tool_calls" if first and with_tool else "stop"})

    provider = Provider()
    manager.model_manager.provider = provider

    async def scenario():
        try:
            chunks = [chunk async for chunk in stream_run(manager, cid, "原始请求", model_id="fake-model", parent_node_id=conversation.root_node_id)]
            terminals = [chunk for chunk in chunks if chunk["status"] in {StreamStatus.COMPLETE, StreamStatus.ERROR, StreamStatus.STOPPED}]
            assert len(terminals) == 1 and terminals[0]["status"] == StreamStatus.ERROR
            run_id = terminals[0]["run_id"]
            node_id = terminals[0]["target_node_id"]
            records = manager.run_manager.read_records(run_id)
            assert not any(record.get("subtype") in {"compact_boundary", "compact_summary"} for record in records)
            assert sum(record["record_type"] == "tool_result_committed" for record in records) == int(with_tool)
            assert records[-1]["status"] == "failed"
            assert manager.run_manager.repository.get_run(run_id)["committed_at"] is not None
            context = manager._prepare_messages_for_api_with_conversation(manager.get_conversation(cid))
            assert "原始请求" in [message["content"] for message in context]
            assert provider.closed and not manager._active_controllers
            assert provider.calls == ["response", "compact"]

            # 连续失败仍只重试摘要；重试必须沿真实入口复用原运行和原节点。
            for succeeds in (False, True):
                provider.compact_succeeds = succeeds
                before = manager.run_manager.read_records(run_id)
                call_count = len(provider.calls)
                started = await retry_message_run(run_id, manager.run_manager, manager)
                body = json.loads(started.body)
                assert body["run_id"] == run_id and body["target_node_id"] == node_id
                await ProducerRegistry.for_run_manager(manager.run_manager).task_for(run_id)
                records = manager.run_manager.read_records(run_id)
                assert records[:len(before) - 1] == before[:-1]
                assert provider.calls[call_count:] == ["compact"] + (["response"] if succeeds and with_tool else [])
                assert records[-1]["status"] == ("completed" if succeeds else "failed")
                assert not manager._active_controllers and not manager.run_manager.list_active()

            assert sum(record.get("role") == "assistant" for record in records) == 1 + int(with_tool)
            assert sum(record.get("role") == "user" and not record.get("subtype") for record in records) == 1
            assert sum(record.get("subtype") == "compact_boundary" for record in records) == 1
            assert sum(record["record_type"] == "tool_result_committed" for record in records) == int(with_tool)
            assert len(manager.run_manager.list_runs(cid)) == 1
            assert manager.run_manager.repository.get_run(run_id)["committed_at"] is not None
        finally:
            await manager.run_manager.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("initial_state", ["history", "large_input", "stopped_output"])
def test_retry_compacts_before_generating_unfinished_answer(tmp_path, monkeypatch, initial_state):
    from uuid import uuid4
    from backend.api.routes.messages import SendMessageRequest, _produce_chat_run, retry_message_run
    from backend.core.runs import ProducerRegistry

    manager = _manager(str(tmp_path))
    monkeypatch.setitem(cfg.data, "context_window", 200_000)
    conversation = manager.create_conversation("首次请求和中断回复的压缩恢复")
    if initial_state == "history":
        _add_turn(manager, conversation, "历史请求", "历史答复", usage_info={
            "input_tokens": 179_998, "output_tokens": 2, "total_tokens": 180_000, "source": "api",
        })

    class Provider(CompactProvider):
        resuming = False

        async def generate_response_stream(self, model, messages, **kwargs):
            compact = kwargs.get("max_tokens") == COMPACT_MAX_OUTPUT_TOKENS
            self.stream_calls.append("compact" if compact else "response")
            if not self.resuming:
                if initial_state != "stopped_output":
                    assert compact  # 历史或当前输入越过阈值，都必须在回答前压缩。
                    yield StreamChunk(status=StreamStatus.ERROR, error="摘要生成失败")
                else:
                    assert not compact
                    yield StreamChunk(status=StreamStatus.CONTENT, event_type="content_delta", text="未完成的答复")
                    yield StreamChunk(status=StreamStatus.STOPPED, usage_info={
                        "input_tokens": 179_998, "output_tokens": 2, "total_tokens": 180_000, "source": "api",
                    })
                return
            text = "<summary>保留原始请求。</summary>" if compact else "完成的答复"
            yield StreamChunk(status=StreamStatus.CONTENT, event_type="content_delta", text=text)
            yield StreamChunk(status=StreamStatus.COMPLETE, tokens_used=9, usage_info={
                "input_tokens": 7, "output_tokens": 2, "total_tokens": 9, "source": "api",
            }, metadata={"finish_reason": "stop"})

    provider = Provider()
    manager.model_manager.provider = provider

    async def scenario():
        try:
            request = SendMessageRequest(
                content="长" * 200_000 if initial_state == "large_input" else "原始请求",
                parent_node_id=conversation.current_node_id, model_id="fake-model", provider_id="fake",
            )
            run = await manager.run_manager.create_run(
                conversation_id=conversation.metadata["id"], kind="chat",
                anchor_node_id=request.parent_node_id, target_node_id=str(uuid4()), create_target_node=True,
                metadata={"provider_id": "fake", "model_id": "fake-model", "permission_mode": "default", "task_context_mode": "attached"},
                initial_records=[message_record("user", request.content)],
            )
            await _produce_chat_run(
                run=run, conversation_id=conversation.metadata["id"], request=request,
                chat_manager=manager, run_manager=manager.run_manager,
            )
            run_id = run.run_id
            records = manager.run_manager.read_records(run_id)
            assert records[-1]["status"] == ("cancelled" if initial_state == "stopped_output" else "failed")
            if initial_state == "stopped_output":
                assert next(record for record in records if record.get("role") == "assistant")["interrupted"]
            provider.resuming = True
            provider.stream_calls.clear()
            await retry_message_run(run_id, manager.run_manager, manager)
            await ProducerRegistry.for_run_manager(manager.run_manager).task_for(run_id)
            assert provider.stream_calls == ["compact", "response"]
            records = manager.run_manager.read_records(run_id)
            assert records[-1]["status"] == "completed"
            answers = [record for record in records if record.get("role") == "assistant" and not record.get("interrupted")]
            assert len(answers) == 1 and manager.run_manager.resolved_text(answers[0]["content"]) == "完成的答复"
        finally:
            await manager.run_manager.close()

    asyncio.run(scenario())


def test_stop_during_in_run_compaction_closes_parent_producer(tmp_path, monkeypatch):
    from uuid import uuid4
    from backend.api.routes.messages import SendMessageRequest, _produce_chat_run
    from backend.core.runs.producer_registry import ProducerRegistry

    entered, closed = asyncio.Event(), asyncio.Event()
    manager = _manager(str(tmp_path))
    monkeypatch.setitem(cfg.data, "context_window", 200_000)
    conversation = manager.create_conversation("压缩期间停止原运行")
    cid = conversation.metadata["id"]

    class Provider(CompactProvider):
        async def generate_response_stream(self, model, messages, **kwargs):
            if kwargs.get("max_tokens") == COMPACT_MAX_OUTPUT_TOKENS:
                try:
                    yield StreamChunk(status=StreamStatus.CONTENT, event_type="content_delta", text="未完成的摘要")
                    entered.set()
                    await asyncio.Event().wait()
                finally:
                    closed.set()
                return
            yield StreamChunk(status=StreamStatus.CONTENT, event_type="content_delta", text="原始答复")
            yield StreamChunk(status=StreamStatus.COMPLETE,
                              usage_info={"input_tokens": 179_998, "output_tokens": 2, "total_tokens": 180_000, "source": "api"},
                              metadata={"finish_reason": "stop"})

    manager.model_manager.provider = Provider()

    async def scenario():
        try:
            run = await manager.run_manager.create_run(
                conversation_id=cid, kind="chat", anchor_node_id=conversation.root_node_id,
                target_node_id=str(uuid4()), create_target_node=True, focus_target_node=True,
                metadata={"provider_id": "fake", "model_id": "fake-model", "permission_mode": "default", "task_context_mode": "attached"},
                initial_records=[message_record("user", "原始请求")],
            )
            producer = ProducerRegistry.for_run_manager(manager.run_manager).create(run.run_id, _produce_chat_run(
                run=run, conversation_id=cid,
                request=SendMessageRequest(content="原始请求", model_id="fake-model", provider_id="fake", parent_node_id=conversation.root_node_id),
                chat_manager=manager, run_manager=manager.run_manager,
            ), name="test-stop-compact")
            await asyncio.wait_for(entered.wait(), 2)
            assert manager._active_controllers[run.target_node_id].run_id == run.run_id
            await stop_run_tree(run.run_id, run_manager=manager.run_manager, chat_manager=manager)
            await asyncio.wait_for(producer, 2)
            records = manager.run_manager.read_records(run.run_id)
            assert records[-1]["status"] == "cancelled"
            assert sum(record["record_type"] == "run_finished" for record in records) == 1
            assert not any(record.get("subtype") in {"compact_boundary", "compact_summary"} for record in records)
            assert manager.run_manager.repository.get_run(run.run_id)["committed_at"] is not None
            assert manager.run_manager.producer_registry.task_for(run.run_id) is None
            assert closed.is_set() and not manager._active_controllers
        finally:
            await manager.run_manager.close()

    asyncio.run(scenario())


def test_context_window_setting_caps_model_limit(monkeypatch):
    tmp = tempfile.mkdtemp(prefix="chattree_context_window_")
    try:
        manager = _manager(tmp)
        monkeypatch.setitem(cfg.data, "context_window", 400_000)
        assert manager._effective_context_window(1_000_000) == 400_000

        monkeypatch.setitem(cfg.data, "context_window", None)
        assert manager._effective_context_window(1_000_000) == 1_000_000

        monkeypatch.setitem(cfg.data, "context_window", 600_000)
        assert manager._effective_context_window(320_000) == 320_000
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_sidebar_guidance_during_compaction_survives_context_rebuild(tmp_path, monkeypatch):
    manager = _manager(str(tmp_path))
    monkeypatch.setitem(cfg.data, "context_window", 200_000)
    conversation = manager.create_conversation("压缩期间接收引导")
    cid = conversation.metadata["id"]
    sidebar = manager.create_conversation("侧边对话", sidebar_parent_id=cid)
    from backend.core.chat.execution import ConversationExecution
    execution = ConversationExecution(manager, manager.run_manager, None)
    guidance = "先查日志，不修改文件"

    class Provider(CompactProvider):
        turns = 0

        async def generate_response_stream(self, model, messages, **kwargs):
            compact = kwargs.get("max_tokens") == COMPACT_MAX_OUTPUT_TOKENS
            if compact:
                assert not any(guidance in str(message.get("content")) for message in messages)
                receipt = await execution.notify_main_conversation(
                    sidebar.metadata["id"], "sidebar-turn", guidance, manager.run_manager.list_active(cid)[0]["run_id"],
                )
                assert receipt["status"] == "accepted"
                text, total = "<summary>已核对原始请求，接下来继续调查。</summary>", 42
            else:
                self.turns += 1
                if self.turns == 1:
                    text, total = "原始答复", 180_000
                else:
                    assert self.turns == 2
                    assert sum(guidance in str(message.get("content")) for message in messages) == 1
                    text, total = "按照引导检查日志。", 9
            yield StreamChunk(status=StreamStatus.CONTENT, event_type="content_delta", text=text)
            yield StreamChunk(
                status=StreamStatus.COMPLETE,
                usage_info={"input_tokens": total - 2, "output_tokens": 2, "total_tokens": total, "source": "api"},
                metadata={"finish_reason": "stop"},
            )

    manager.model_manager.provider = Provider()

    async def scenario():
        try:
            chunks = [chunk async for chunk in stream_run(
                manager, cid, "原始请求", model_id="fake-model", parent_node_id=conversation.root_node_id,
            )]
            assert chunks[-1]["status"] == StreamStatus.COMPLETE
            records = manager.run_manager.read_records(chunks[-1]["run_id"])
            assert sum(record.get("subtype") == "delegation" for record in records) == 1
            assert sum(record.get("subtype") == "compact_summary" for record in records) == 1
            context = manager._prepare_messages_for_api_with_conversation(manager.get_conversation(cid))
            assert sum(guidance in str(message.get("content")) for message in context) == 1
            assert any(message.get("content") == "按照引导检查日志。" for message in context)
        finally:
            await manager.run_manager.close()

    asyncio.run(scenario())


def test_image_compaction_keeps_latest_batch_and_original_references(tmp_path, monkeypatch):
    from copy import deepcopy
    from io import BytesIO
    from PIL import Image
    from backend.core.chat.compact import image_payload_size
    from backend.core.chat import chat_manager as module

    manager = _manager(str(tmp_path))
    route = fake_model_route()
    route["capabilities"]["supports_vision"] = True
    monkeypatch.setattr(manager.model_manager, "get_route", lambda *args: route)
    conv = manager.create_conversation("图片体积压缩")
    conv.metadata.update(provider_id="fake", model_id="fake-model")
    originals, refs = [], []
    for index in range(3):
        output = BytesIO()
        Image.new("RGB", (7, 5), (index, 34, 51)).save(output, format="PNG")
        originals.append(output.getvalue())
        refs.append(manager.storage.save_import_file(conv.metadata["id"], f"{index}.png", originals[-1], "image/png"))
    _add_turn(manager, conv, "历史图片", "旧图检查完成", image_refs=refs[:1])
    _add_turn(manager, conv, "最新一批图片", "保留细节", image_refs=refs[1:])
    before = manager._prepare_messages_for_api_with_conversation(conv, model_route=route)
    snapshot = deepcopy(before)
    size = image_payload_size(before)
    monkeypatch.setattr(module, "CONTEXT_IMAGE_BYTES", size)

    async def scenario():
        try:
            # 图片体积不再触发摘要；手动压缩仍只向摘要模型附送最新批次。
            automatic = await manager._auto_compact_if_needed(
                conv.metadata["id"], parent_node_id=conv.current_node_id,
                target_model="fake-model", target_provider="fake", context_window=1_000_000,
                context_tokens=100, created_by_run_id=None, context_messages=before,
            )
            assert not automatic["was_compacted"]
            assert not manager.model_manager.provider.calls
            result = await manager.compact_conversation(conv.metadata["id"], messages_to_keep=0)
            summary_messages = manager.model_manager.provider.calls[-1]["messages"]
            images = lambda messages: [block for message in messages if isinstance(message.get("content"), list)
                                       for block in message["content"] if block["type"] == "image_url"]
            assert images(summary_messages) == images(before)[1:]
            assert image_payload_size(summary_messages) < size
            summary_text = str(summary_messages)
            assert all(ref["blob"]["blob_id"] in summary_text for ref in refs)
            assert "历史图片" in summary_text and "旧图检查完成" in summary_text
            assert before == snapshot
            for ref, original in zip(refs, originals):
                assert manager.storage.read_attachment(conv.metadata["id"], ref["blob"]["blob_id"])[0] == original
            reloaded = manager.get_conversation(conv.metadata["id"])
            reloaded.switch_to_node(result["node_id"])
            assert image_payload_size(manager._prepare_messages_for_api_with_conversation(reloaded)) == 0
        finally:
            await manager.run_manager.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("budget,retained", [(501, 5), (500, 4), (301, 3), (200, 2), (0, 2)])
def test_image_budget_preserves_newest_batch_and_only_removes_required_images(budget, retained):
    from copy import deepcopy
    from backend.core.chat.compact import prepare_image_messages, image_payload_size

    images = [{"type": "image_url", "image_url": {"url": str(index) * 100}} for index in range(5)]
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "旧图及附件编号"}, *images[:2]]},
        {"role": "assistant", "content": "旧图分析"},
        {"role": "user", "content": [{"type": "text", "text": "中间图片"}, images[2]]},
        {"role": "assistant", "content": "继续读取最新批次"},
        {"role": "tool", "content": [images[3]]},
        {"role": "tool", "content": [images[4]]},
    ]
    snapshot = deepcopy(messages)
    prepared = prepare_image_messages(messages, budget)
    actual = [block for message in prepared if isinstance(message["content"], list)
              for block in message["content"] if block["type"] == "image_url"]
    assert actual == images[-retained:]
    assert image_payload_size(prepared) == retained * 100
    assert prepared[-2:] == messages[-2:]
    assert all(text in str(prepared) for text in ("旧图及附件编号", "旧图分析", "中间图片"))
    assert (prepared is messages) == (retained == 5)
    assert prepare_image_messages(prepared, budget) is prepared
    assert messages == snapshot


def test_tool_loop_limits_images_without_compaction_and_replays_same_context(tmp_path, monkeypatch):
    from copy import deepcopy
    from io import BytesIO
    from PIL import Image
    from backend.core.chat import chat_manager as module
    from backend.core.chat.compact import image_payload_size
    from backend.core.model.providers.multimodal import image_content
    from test_stream_tool_approval import FakeStreamingToolManager, make_tool_call

    originals, images = [], []
    for color in ((17, 34, 51), (50, 60, 70), (80, 90, 100)):
        output = BytesIO()
        Image.new("RGB", (2048, 2048), color).save(output, format="PNG")
        originals.append(output.getvalue())
        images.append(image_content(originals[-1], "image/png"))
    # 可容纳任意 2 张，累计 3 张时必须按时间替换最旧图片。
    budget = sum(sorted(len(image["image_url"]["url"]) for image in images)[-2:]) + 1
    monkeypatch.setattr(module, "CONTEXT_IMAGE_BYTES", budget)
    monkeypatch.setitem(cfg.data, "context_window", 200_000)
    manager = _manager(str(tmp_path))
    route = fake_model_route()
    route["capabilities"]["supports_vision"] = True
    monkeypatch.setattr(manager.model_manager, "get_route", lambda *args: route)

    class ImageTools(FakeStreamingToolManager):
        async def execute_tool(self, name, arguments, workspace=None, runtime_context=None):
            if "attachment_id" in arguments:
                data, mime_type = manager.storage.read_attachment(runtime_context["conversation_id"], arguments["attachment_id"])
                image = image_content(data, mime_type)
            else:
                image = images[int(arguments["path"].split(".")[0])]
            return [{"type": "text", "text": "图片读取记录"}, image]

    class Provider(CompactProvider):
        def __init__(self):
            super().__init__()
            self.requests = []

        async def generate_response_stream(self, model, messages, stream_controller=None, **kwargs):
            if kwargs.get("max_tokens") == COMPACT_MAX_OUTPUT_TOKENS:
                async for chunk in super().generate_response_stream(model, messages, stream_controller, **kwargs):
                    yield chunk
                return
            self.requests.append(deepcopy(messages))
            index = len(self.requests)
            yield StreamChunk(status=StreamStatus.CONTENT, event_type="content_delta", text=f"检查第{index}轮")
            if index < 5:
                if index < 4:
                    arguments = {"path": f"{index - 1}.png"}
                else:
                    records = manager.run_manager.read_records(stream_controller.run_id)
                    reference = next(record["image_refs"][0] for record in records if record.get("image_refs"))
                    assert reference["blob"]["blob_id"] in str(messages)
                    arguments = {"attachment_id": reference["blob"]["blob_id"]}
                call = make_tool_call("filesystem__read_file", arguments)
                call["id"] = f"call-{index}"
                yield StreamChunk(status=StreamStatus.CONTENT, event_type="tool_calls_committed", tool_calls=[call])
            # 第 3 轮已有用量接近词元阈值；替换图片后不能继续沿用旧请求用量。
            total = 179_999 if index == 3 else 101
            yield StreamChunk(status=StreamStatus.COMPLETE, usage_info={
                "input_tokens": total - 1, "output_tokens": 1, "total_tokens": total, "source": "api",
            }, metadata={"finish_reason": "tool_calls" if index < 5 else "stop"})

    manager.tool_manager = ImageTools()
    manager.model_manager.provider = provider = Provider()
    conv = manager.create_conversation("连续读图")

    async def scenario():
        try:
            chunks = [chunk async for chunk in stream_run(
                manager, conv.metadata["id"], "检查图片", model_id="fake-model", parent_node_id=conv.root_node_id,
            )]
            assert not [chunk for chunk in chunks if chunk.get("error")]
            assert not provider.calls and len(provider.requests) == 5
            actual_images = lambda messages: [block for message in messages if isinstance(message.get("content"), list)
                                               for block in message["content"] if block["type"] == "image_url"]
            assert [actual_images(request) for request in provider.requests] == [
                [], images[:1], images[:2], images[1:], [images[2], images[0]],
            ]
            assert all(image_payload_size(request) < budget for request in provider.requests)
            assert all(f"检查第{index}轮" in str(provider.requests[-1]) for index in range(1, 5))
            records = manager.run_manager.read_records(chunks[-1]["run_id"])
            assert not any(record.get("subtype") == "compact_boundary" for record in records)
            references = [record["image_refs"][0] for record in records if record.get("image_refs")]
            assert len(references) == 4
            for reference, original in zip(references, [*originals, originals[0]]):
                assert manager.storage.read_attachment(conv.metadata["id"], reference["blob"]["blob_id"])[0] == original
                assert reference["blob"]["blob_id"] in str(provider.requests[-1])
            estimates = [chunk["usage_info"] for chunk in chunks if chunk.get("event_type") == "usage_updated"
                         and chunk["usage_info"].get("source") == "estimate"]
            assert estimates and max(item["total_tokens"] for item in estimates) < 180_000
            assert records[-1]["status"] == "completed"
            reloaded = manager.get_conversation(conv.metadata["id"])
            assert len(reloaded.nodes) == 2
            assert reloaded.nodes[reloaded.current_node_id]["usage"]["active_context_usage"]["total_tokens"] == 101
            followup = [chunk async for chunk in stream_run(
                manager, conv.metadata["id"], "继续", model_id="fake-model", parent_node_id=reloaded.current_node_id,
            )]
            assert not [chunk for chunk in followup if chunk.get("error")]
            assert not provider.calls and len(provider.requests) == 6
            assert actual_images(provider.requests[-1]) == actual_images(provider.requests[-2])
        finally:
            await manager.run_manager.close()

    asyncio.run(scenario())
