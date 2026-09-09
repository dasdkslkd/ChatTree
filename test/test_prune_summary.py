import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
import pytest

sys.path.insert(0, ".")

from backend.core.chat.chat_manager import ChatManager
from backend.core.chat.canonical_reader import prune_summaries_by_node
from backend.core.chat.conversation import Conversation
from backend.core.chat.node import NodeManager
from backend.core.chat.prune_summary import build_prune_packets
from backend.core.config.types import Message, Role, StreamStatus
from backend.core.persistence.database import SQLitePersistence
from backend.core.persistence.repository import ChatRepository
from backend.core.runs import RunKind, RunManager, RunStatus, canonical_run_record
from backend.core.persistence import SQLiteRunRepository
from backend.core.transcript import TranscriptAssembler
from backend.tests.run_journal_support import commit_records, message_record
from backend.core.storage.chat_storage import ChatStorage
from model_route_support import fake_model_route
from backend.core.storage.prompt_storage import PromptStorage
from backend.core.slash import SlashCommandDispatcher, SlashDispatchKind
from backend.api.routes.messages import (
    SendMessageRequest,
    _parse_prune_summary_args,
    _produce_prune_summary,
)
from backend.api.routes.runs import _subscribe_sse
from backend.api.routes.run_control import stop_run_tree


async def _prune_summary_stream(conversation_id, request, chat_manager):
    slash_result = SlashCommandDispatcher().dispatch(request.content)
    target_node_id, _ = _parse_prune_summary_args(slash_result.args, request.parent_node_id)
    with tempfile.TemporaryDirectory(prefix="chattree_prune_stream_") as tmp:
        persistence = SQLitePersistence(tmp)
        persistence.initialize()
        repository = ChatRepository(persistence)
        repository.create_conversation(conversation_id=conversation_id)
        repository.create_node(conversation_id, parent_id=None, node_id=target_node_id)
        run_manager = RunManager(repository=SQLiteRunRepository(persistence))
        run = await run_manager.create_run(
            conversation_id=conversation_id,
            kind=RunKind.DIRECT_RESPONSE,
            anchor_node_id=target_node_id,
            target_node_id=target_node_id,
            metadata={"permission_mode": "default", "task_context_mode": "attached"},
            initial_records=[message_record("user", request.content, audience="internal", slash_command={
                "name": slash_result.canonical_name, "args": slash_result.args,
                "tool_policy": slash_result.tool_policy.value,
                "persistence_policy": slash_result.persistence_policy.value,
                "run_kind": slash_result.run_kind,
            })],
        )
        producer = asyncio.create_task(_produce_prune_summary(
            run=run, conversation_id=conversation_id, request=request,
            slash_result=slash_result, chat_manager=chat_manager, run_manager=run_manager,
        ))
        async for event in _subscribe_sse(
            run_manager, TranscriptAssembler(persistence), run.run_id, from_revision=0,
        ):
            yield event
        await producer
        assert run_manager.get_run(run.run_id)["status"] == "completed"
        await run_manager.close()


class PruneProvider:
    def __init__(self):
        self.calls = []

    async def generate_response_stream(self, model, messages, max_tokens=None, temperature=None, tools=None, tool_choice=None, **kwargs):
        self.calls.append({
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "tools": tools,
            "tool_choice": tool_choice,
        })
        yield {"status": StreamStatus.CONTENT, "event_type": "reasoning_delta", "text": "不应注入的推理"}
        yield {"status": StreamStatus.CONTENT, "event_type": "content_delta", "text": "<summary>\n"}
        yield {"status": StreamStatus.CONTENT, "event_type": "content_delta", "text": (
            "1. Parent Context:\n"
            "   Parent work.\n\n"
            "2. Branch Results:\n"
            "   Branches found durable fact.\n\n"
            "4. Durable Context To Inject:\n"
            "   Durable fact from child branches.\n"
            "</summary>"
        )}
        yield {"status": StreamStatus.COMPLETE, "tokens_used": 17}


class PruneModelManager:
    def __init__(self):
        self.provider = PruneProvider()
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
    return Message({
        "id": f"{role}-{content}",
        "role": role,
        "content": content,
        "timestamp": 1,
    })


def _node(content, assistant=None):
    node = NodeManager.create_node(model_id="fake-model")
    node["_test_user_content"] = content
    node["_test_assistant_content"] = assistant
    return node


def _make_manager():
    tmp = tempfile.mkdtemp(prefix="chattree_prune_")
    storage = ChatStorage(storage_dir=os.path.join(tmp, "conversations"))
    prompts = PromptStorage(storage_dir=os.path.join(tmp, "prompts"))
    persistence = SQLitePersistence(os.path.join(tmp, "sqlite"))
    persistence.initialize()
    repository = ChatRepository(persistence)
    return tmp, ChatManager(PruneModelManager(), storage, prompts, chat_repository=repository,
                            run_manager=RunManager(repository=SQLiteRunRepository(persistence)))


def _pop_test_turn(node):
    user = node.pop("_test_user_content", None)
    assistant = node.pop("_test_assistant_content", None)
    return user, assistant


def _persist_test_turn(manager, conversation_id, node, user, assistant):
    records = [message_record("user", user)] if user is not None else []
    if assistant is not None:
        records.append(message_record("assistant", assistant))
    asyncio.run(commit_records(
        manager.chat_repository, conversation_id, node["id"], records,
        status=RunStatus.COMPLETED if assistant is not None else RunStatus.CANCELLED,
    ))


def _make_tree(manager):
    conv = manager.create_conversation("prune")
    root_id = conv.current_node_id
    parent = _node("parent task", "parent answer")
    conv.add_node(parent, root_id)
    child_a = _node("branch a", "result a")
    conv.add_node(child_a, parent["id"], focus=False)
    child_b = _node("branch b", "result b")
    conv.add_node(child_b, parent["id"], focus=False)
    conv.switch_to_node(parent["id"])
    turns = [(node, *_pop_test_turn(node)) for node in (parent, child_a, child_b)]
    manager.chat_repository.save(conv)
    for node, _user, _assistant in turns:
        manager.chat_repository.ensure_branch(
            conv,
            node["id"],
            provider_id="fake",
            model_id="fake-model",
            focus_node_id=parent["id"],
        )
    for node, user, assistant in turns:
        _persist_test_turn(manager, conv.metadata["id"], node, user, assistant)
    return conv, parent, child_a, child_b


def test_build_prune_packets_preserves_branch_boundaries_and_compact_summary():
    conv = Conversation(title="packets")
    conv.initialize_with_system_message("system")
    root_id = conv.current_node_id
    parent = _node("parent", "parent answer")
    conv.add_node(parent, root_id)
    child = _node("child before compact", "old result")
    conv.add_node(child, parent["id"])
    compact = NodeManager.create_node(
        parent_id=child["id"],
        model_id="fake-model",
    )
    conv.add_node(compact, child["id"])
    after = _node("after compact", "new result")
    conv.add_node(after, compact["id"])
    messages_by_node = {}
    for node in (parent, child, after):
        user, assistant = _pop_test_turn(node)
        messages_by_node[node["id"]] = [
            {"id": f"{node['id']}:user", "role": Role.USER, "content": user, "timestamp": 1},
            {"id": f"{node['id']}:assistant", "role": Role.ASSISTANT, "content": assistant, "timestamp": 1},
        ]
    messages_by_node[compact["id"]] = [
        {"id": f"{compact['id']}:summary", "role": Role.USER, "content": "Summary:\nfolded history", "subtype": "compact_summary", "timestamp": 1},
    ]
    compact_metadata_by_node = {
        compact["id"]: {
            "trigger": "manual",
            "messages_to_keep": 1,
            "last_pre_compact_message_id": child["id"],
        }
    }

    bundle = build_prune_packets(
        conv,
        parent["id"],
        messages_by_node,
        compact_metadata_by_node=compact_metadata_by_node,
    )
    packets = bundle["branch_packets"]

    assert len(packets) == 1
    segments = packets[0]["segments"]
    assert [segment["type"] for segment in segments] == ["compact_summary", "raw_turns"]
    assert compact["id"] in bundle["coverage"]["compact_node_ids"]
    assert child["id"] in packets[0]["coverage"]["included_node_ids"]
    assert child["id"] in packets[0]["coverage"]["folded_node_ids"]
    assert child["id"] not in segments[0].get("node_ids", [])
    assert after["id"] in packets[0]["coverage"]["included_node_ids"]


def test_prune_summary_saves_parent_attachment_and_uses_clean_no_tool_call():
    tmp, manager = _make_manager()
    try:
        conv, parent, child_a, _ = _make_tree(manager)

        result = asyncio.run(manager.prune_summary(conv.metadata["id"], parent["id"], custom_instructions="focus facts"))
        summaries = prune_summaries_by_node(
            manager.chat_repository,
            conv.metadata["id"],
            [parent["id"]],
        )[parent["id"]]
        provider_call = manager.model_manager.provider.calls[-1]

        assert result["parent_node_id"] == parent["id"]
        assert summaries[0]["type"] == "prune_summary"
        assert child_a["id"] in summaries[0]["covered_node_ids"]
        assert "Durable fact from child branches" in summaries[0]["summary"]
        assert "不应注入的推理" not in summaries[0]["summary"]
        assert provider_call["tools"] is None
        assert provider_call["tool_choice"] is None
        assert provider_call["messages"][0]["role"] == "system"
        assert "Do NOT call any tools" in provider_call["messages"][0]["content"]
        assert "focus facts" in provider_call["messages"][1]["content"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_prune_summary_packet_uses_canonical_sqlite_tool_history():
    tmp = tempfile.mkdtemp(prefix="chattree_prune_sqlite_")
    try:
        persistence = SQLitePersistence(os.path.join(tmp, "sqlite"))
        persistence.initialize()
        repository = ChatRepository(persistence)
        storage = ChatStorage(storage_dir=os.path.join(tmp, "conversations"))
        prompts = PromptStorage(storage_dir=os.path.join(tmp, "prompts"))
        manager = ChatManager(
            PruneModelManager(),
            storage,
            prompts,
            chat_repository=repository,
            run_manager=RunManager(repository=SQLiteRunRepository(persistence)),
        )
        conv, parent, child_a, _ = _make_tree(manager)
        manager.chat_repository.save(conv)
        manager.chat_repository.ensure_branch(
            conv,
            child_a["id"],
            provider_id="fake",
            model_id="fake-model",
            focus_node_id=parent["id"],
        )
        asyncio.run(commit_records(repository, conv.metadata["id"], child_a["id"], [
            message_record("assistant", "", tool_calls=[{
                "ref": 0, "tool_call_id": "call-canonical", "name": "shell_command",
                "arguments": {"inline": '{"command":"pytest -q"}'},
            }]),
            canonical_run_record("tool_result_committed", {
                "ref": 0, "result_id": "result-canonical", "status": "completed",
                "output": "canonical sqlite result", "created_at": time.time(),
            }),
            message_record("assistant", "已检查工具结果"),
        ]))

        asyncio.run(manager.prune_summary(conv.metadata["id"], parent["id"]))

        packet_text = manager.model_manager.provider.calls[-1]["messages"][1]["content"]
        assert "call-canonical" in packet_text
        assert "shell_command" in packet_text
        assert "canonical sqlite result" in packet_text
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_prune_summary_keeps_previous_parent_summaries(monkeypatch):
    tmp, manager = _make_manager()
    try:
        conv, parent, _, _ = _make_tree(manager)

        monkeypatch.setattr("backend.core.chat.chat_manager.time", lambda: 1000.1)
        first = asyncio.run(manager.prune_summary(conv.metadata["id"], parent["id"], custom_instructions="first"))
        monkeypatch.setattr("backend.core.chat.chat_manager.time", lambda: 999.9)
        second = asyncio.run(manager.prune_summary(conv.metadata["id"], parent["id"], custom_instructions="second"))
        summaries = prune_summaries_by_node(
            manager.chat_repository,
            conv.metadata["id"],
            [parent["id"]],
        )[parent["id"]]

        assert [summary["id"] for summary in summaries] == [second["summary_id"], first["summary_id"]]
        assert [summary["created_at"] for summary in summaries] == [999.9, 1000.1]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_prune_summary_uses_branch_digests_when_packet_exceeds_budget(monkeypatch):
    tmp, manager = _make_manager()
    try:
        conv, parent, _, _ = _make_tree(manager)
        monkeypatch.setattr("backend.core.chat.chat_manager.PRUNE_PACKET_BUDGET_CHARS", 1)

        result = asyncio.run(manager.prune_summary(conv.metadata["id"], parent["id"]))
        summary = prune_summaries_by_node(
            manager.chat_repository,
            conv.metadata["id"],
            [parent["id"]],
        )[parent["id"]][0]

        assert len(manager.model_manager.provider.calls) == 3
        assert len(summary["branch_digests"]) == 2
        assert "超过全局预算" in "\n".join(summary["coverage_notes"])
        assert result["summary_id"] == summary["id"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_prune_summary_async_provider_does_not_block_event_loop():
    entered, release = asyncio.Event(), asyncio.Event()

    class BlockingProvider(PruneProvider):
        async def generate_response_stream(self, *args, **kwargs):
            entered.set()
            await release.wait()
            async for chunk in super().generate_response_stream(*args, **kwargs):
                yield chunk

    tmp = tempfile.mkdtemp(prefix="chattree_prune_nonblocking_")
    try:
        storage = ChatStorage(storage_dir=os.path.join(tmp, "conversations"))
        prompts = PromptStorage(storage_dir=os.path.join(tmp, "prompts"))
        persistence = SQLitePersistence(os.path.join(tmp, "sqlite"))
        persistence.initialize()
        manager = ChatManager(
            PruneModelManager(),
            storage,
            prompts,
            chat_repository=ChatRepository(persistence),
            run_manager=RunManager(repository=SQLiteRunRepository(persistence)),
        )
        manager.model_manager.provider = BlockingProvider()
        conv, parent, _, _ = _make_tree(manager)

        async def probe():
            task = asyncio.create_task(manager.prune_summary(conv.metadata["id"], parent["id"]))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                assert not task.done()
            finally:
                release.set()
            return await task

        result = asyncio.run(probe())
        assert result["summary_id"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@pytest.mark.parametrize("stop_at", [1, 2, 3])
def test_prune_summary_direct_stop_cancels_branch_and_final_generation(monkeypatch, stop_at):
    entered, closed = asyncio.Event(), asyncio.Event()

    class WaitingProvider(PruneProvider):
        async def generate_response_stream(self, *args, **kwargs):
            try:
                async for chunk in super().generate_response_stream(*args, **kwargs):
                    if len(self.calls) == stop_at:
                        closed.clear()
                        entered.set()
                        await asyncio.Event().wait()
                    yield chunk
            finally:
                closed.set()

    tmp, manager = _make_manager()
    try:
        conv, parent, _, _ = _make_tree(manager)
        manager.model_manager.provider = WaitingProvider()
        monkeypatch.setattr("backend.core.chat.chat_manager.PRUNE_PACKET_BUDGET_CHARS", 1)

        async def stop():
            task = asyncio.create_task(manager.prune_summary(conv.metadata["id"], parent["id"]))
            await asyncio.wait_for(entered.wait(), 2)
            run = next(run for run in manager.run_manager.list_runs(conv.metadata["id"])
                       if run["kind"] == "direct_response")
            await stop_run_tree(run["run_id"], run_manager=manager.run_manager)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            assert closed.is_set()
            assert len(manager.model_manager.provider.calls) == stop_at
            records = manager.run_manager.read_records(run["run_id"], 0)
            assert not any(record.get("subtype") == "prune_summary" for record in records)
            assert records[-1]["status"] == "cancelled"
            assert sum(record["record_type"] == "run_finished" for record in records) == 1
            assert manager.run_manager.repository.get_run(run["run_id"])["committed_at"] is not None
            assert manager.run_manager.producer_registry.task_for(run["run_id"]) is None
            await manager.run_manager.close()

        asyncio.run(stop())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_prune_summary_provider_error_does_not_commit_partial_summary():
    class FailedProvider(PruneProvider):
        async def generate_response_stream(self, *args, **kwargs):
            yield {"status": StreamStatus.CONTENT, "event_type": "content_delta", "text": "未完成摘要"}
            yield {"status": StreamStatus.ERROR, "error": "供应商失败"}

    tmp, manager = _make_manager()
    try:
        conv, parent, _, _ = _make_tree(manager)
        manager.model_manager.provider = FailedProvider()
        with pytest.raises(RuntimeError, match="供应商失败"):
            asyncio.run(manager.prune_summary(conv.metadata["id"], parent["id"]))
        run = next(run for run in manager.run_manager.list_runs(conv.metadata["id"])
                   if run["kind"] == "direct_response")
        records = manager.run_manager.read_records(run["run_id"], 0)
        assert records[-1]["status"] == "failed"
        assert not any(record.get("subtype") == "prune_summary" for record in records)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_prune_summary_injects_for_new_and_covered_branches():
    tmp, manager = _make_manager()
    try:
        conv, parent, child_a, _ = _make_tree(manager)
        asyncio.run(manager.prune_summary(conv.metadata["id"], parent["id"]))

        reloaded = manager.get_conversation(conv.metadata["id"])
        new_child = _node("new branch after summary", "new answer")
        reloaded.add_node(new_child, parent["id"])
        reloaded.switch_to_node(new_child["id"])
        messages = manager._prepare_messages_for_api_with_conversation(reloaded)
        contents = [str(message.get("content") or "") for message in messages]
        assert any("Durable fact from child branches" in content for content in contents)
        sources = manager._input_token_breakdown(messages)
        assert sources["history"] == manager._rough_token_count_for_messages(messages)
        assert sources["system_prompt"] == sources["dynamic_prompt"] == sources["user_input"] == 0

        reloaded.switch_to_node(child_a["id"])
        covered_messages = manager._prepare_messages_for_api_with_conversation(reloaded)
        covered_contents = [str(message.get("content") or "") for message in covered_messages]
        assert any("Durable fact from child branches" in content for content in covered_contents)
        assert "branch a" in covered_contents and "result a" in covered_contents

        continued_old_branch = _node("continue covered branch", "covered continuation")
        reloaded.add_node(continued_old_branch, child_a["id"])
        reloaded.switch_to_node(continued_old_branch["id"])
        continued_messages = manager._prepare_messages_for_api_with_conversation(reloaded)
        continued_contents = [str(message.get("content") or "") for message in continued_messages]
        assert any("Durable fact from child branches" in content for content in continued_contents)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_prune_summary_slash_command_is_registered_as_direct_response():
    result = SlashCommandDispatcher().dispatch("/prune-summary node:abc focus storage")
    assert result.kind == SlashDispatchKind.DIRECT_RESPONSE
    assert result.canonical_name == "prune-summary"
    assert result.args == "node:abc focus storage"
    assert result.disable_tools is True


def test_prune_summary_slash_runtime_calls_special_handler():
    class FakeChatManager:
        def __init__(self):
            self.calls = []

        async def prune_summary(self, conversation_id, parent_node_id, **kwargs):
            self.calls.append((conversation_id, parent_node_id, kwargs))
            return {
                "conversation_id": conversation_id,
                "parent_node_id": parent_node_id,
                "summary_id": "summary-1",
                "branch_digests": [],
                "covered_node_count": 3,
                "covered_direct_child_count": 2,
                "compact_node_ids": [],
                "truncated_node_ids": [],
                "coverage_notes": [],
                "summary_preview": "preview text",
                "summary": "完整摘要正文",
            }

    async def collect():
        manager = FakeChatManager()
        events = []
        async for event in _prune_summary_stream(
            "conv-1",
            SendMessageRequest(content="/prune-summary node:target focus storage", parent_node_id="parent-1"),
            manager,
        ):
            events.append(event)
        return manager, events

    manager, events = asyncio.run(collect())

    assert manager.calls == [("conv-1", "target", {"custom_instructions": "focus storage", "model_id": None, "provider_id": None, "persist_records": False})]
    assert any('"type": "prune_summary"' in event and "完整摘要正文" in event for event in events)
    assert not any('"type": "assistant_answer"' in event or '"type": "user_message"' in event for event in events)
    assert not any("剪枝摘要已生成" in event or "preview text" in event for event in events)


def test_prune_summary_slash_stream_yields_only_semantic_content():
    async def collect():
        entered, release = asyncio.Event(), asyncio.Event()

        class WaitingChatManager:
            async def prune_summary(self, conversation_id, parent_node_id, **kwargs):
                entered.set()
                await release.wait()
                return {
                    "conversation_id": conversation_id, "parent_node_id": parent_node_id,
                    "summary_id": "summary-1", "covered_node_count": 3,
                    "covered_direct_child_count": 2, "compact_node_ids": [],
                    "truncated_node_ids": [], "coverage_notes": [],
                    "branch_digests": [],
                    "summary_preview": "preview text",
                    "summary": "完整摘要正文",
                }

        generator = _prune_summary_stream(
            "conv-1",
            SendMessageRequest(content="/prune-summary node:target", parent_node_id="parent-1"),
            WaitingChatManager(),
        )
        first = asyncio.create_task(anext(generator))
        await asyncio.wait_for(entered.wait(), timeout=5)
        initial_snapshot = await asyncio.wait_for(first, timeout=5)
        assert json.loads(initial_snapshot.removeprefix("data: "))["operations"] == []
        next_event = asyncio.create_task(anext(generator))
        await asyncio.sleep(0)
        assert not next_event.done()
        release.set()
        first_event = await asyncio.wait_for(next_event, timeout=5)
        assert '"type": "transcript_patch"' in first_event
        return [initial_snapshot, first_event, *[event async for event in generator]]

    events = asyncio.run(collect())
    assert any('"type": "prune_summary"' in event and "完整摘要正文" in event for event in events)
    assert not any('"type": "assistant_answer"' in event or '"type": "user_message"' in event for event in events)
    assert events[-1] == 'data: [DONE]\n\n'


def test_prune_summary_context_keeps_run_order_and_branch_isolation():
    tmp, manager = _make_manager()
    try:
        conv, parent, child_a, _ = _make_tree(manager)
        root_id = parent["parent_id"]
        first = asyncio.run(manager.prune_summary(conv.metadata["id"], parent["id"]))
        _persist_test_turn(manager, conv.metadata["id"], parent, "继续当前节点", "第一段续写")
        second = asyncio.run(manager.prune_summary(conv.metadata["id"], parent["id"]))
        _persist_test_turn(manager, conv.metadata["id"], parent, "再次继续", "第二段续写")
        reloaded = manager.get_conversation(conv.metadata["id"])
        reloaded.switch_to_node(child_a["id"])
        messages = manager._prepare_messages_for_api_with_conversation(reloaded)
        contents = [message.get("content") for message in messages]
        summaries = [content for content in contents if "Durable fact from child branches" in str(content)]
        assert len(summaries) == 1
        assert contents.index("第一段续写") < contents.index(summaries[0]) < contents.index("再次继续")
        assert contents.index("第二段续写") < contents.index("branch a") < contents.index("result a")
        assert not any("/prune-summary" in str(content) or "剪枝摘要已生成" in str(content) for content in contents)
        reloaded.switch_to_node(root_id)
        assert not any("Durable fact from child branches" in str(message.get("content")) for message in manager._prepare_messages_for_api_with_conversation(reloaded))
        items = TranscriptAssembler(manager.chat_repository.persistence).snapshot(conv.metadata["id"], parent["id"])["items"]
        assert [item["message_id"] for item in items if item["type"] == "prune_summary"] == [first["summary_id"], second["summary_id"]]
        assert [item["type"] for item in items] == ["user_message", "assistant_answer", "prune_summary", "user_message", "assistant_answer", "prune_summary", "user_message", "assistant_answer"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
