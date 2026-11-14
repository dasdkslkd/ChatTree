import asyncio
import json
from time import time
from types import SimpleNamespace, MethodType
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from backend.core.agents import SubagentExecutor
from backend.core.chat.chat_manager import ChatManager
from backend.core.agents.subagent_executor import DEFAULT_MAX_TOOL_ROUNDS, DEFAULT_MAX_TURNS
from backend.core.capabilities.registry import CapabilityRegistry
from backend.core.capabilities.types import (
    AgentDefinition,
    CapabilityDefinition,
    CapabilityKind,
    CapabilitySource,
)
from backend.core.config.config import cfg
from backend.core.config.types import StreamStatus
from backend.core.persistence import SQLiteRunRepository
from backend.core.prompts import types as prompt_types
from backend.core.storage.chat_storage import ChatStorage
from backend.core.storage.prompt_storage import PromptStorage
from backend.core.runs import RunManager
from backend.core.tools.tool_manager import ToolManager
from backend.core.workspace import normalize_workspace
from model_route_support import fake_model_route


class FakeRegistry:
    def __init__(self, agent: AgentDefinition):
        self.agent = agent

    def get_agent(self, name: str):
        return self.agent if name == self.agent.name else None


class FakeToolManager:
    def get_openai_tools(self, **_kwargs):
        return [
            {"function": {"name": "read"}},
            {"function": {"name": "shell"}},
        ]

    async def execute_tool(self, _name, _arguments, **_kwargs):
        return "ok"


class FakeProvider:
    def __init__(self, rounds):
        self.rounds = list(rounds)
        self.call_count = 0
        self.calls = []

    async def generate_response_stream(self, model, messages, **kwargs):
        self.calls.append({"model": model, "messages": deepcopy(messages), **kwargs})
        self.call_count += 1
        round_items = self.rounds[min(self.call_count - 1, len(self.rounds) - 1)]
        for item in round_items:
            delay = item.pop("_delay", 0)
            if delay:
                await asyncio.sleep(delay)
            yield item


class FakeModelManager:
    def __init__(self, provider):
        self.provider = provider
        self.model_list = {"fake-provider": ["fake-model"]}
        self.model_requests = []

    def get_route(self, provider_id, model_id):
        return fake_model_route(provider_id, model_id)

    def get_model(self, provider_id, model_id, is_async=False):
        self.model_requests.append((provider_id, model_id))
        return self.provider


class FakeChatManager:
    _rough_token_count_for_messages = ChatManager._rough_token_count_for_messages
    _input_token_breakdown = ChatManager._input_token_breakdown
    _generate_compact_summary = ChatManager._generate_compact_summary

    def __init__(self, provider):
        self.model_manager = FakeModelManager(provider)
        self.tool_manager = FakeToolManager()
        self.conversation = SimpleNamespace(
            metadata={},
            current_provider="fake-provider",
            current_model="fake-model",
        )

    def _prepare_multimodal_messages(self, messages, model_route):
        return ChatManager._prepare_multimodal_messages(self, messages, model_route)

    def get_conversation(self, conversation_id):
        return self.conversation

    def _provider_for_model(self, model):
        return "fake-provider"

    async def _execute_tool_calls(self, tool_calls, **kwargs):
        results = []
        emit_event = kwargs.get("emit_event")
        tool_refs = kwargs.get("tool_refs") or {}
        for call in tool_calls:
            function = call.get("function", {})
            arguments = function.get("arguments") or {}
            if isinstance(arguments, str):
                arguments = json.loads(arguments)
            name = function.get("name", "tool")
            ref = tool_refs.get(str(call.get("id") or ""))
            if emit_event is not None and ref is not None:
                await emit_event({"event_type": "tool_execution_started", "ref": ref, "started_at": time()})
            content = await self.tool_manager.execute_tool(
                name,
                arguments,
                workspace=kwargs.get("workspace"),
                runtime_context=kwargs.get("run_context"),
            )
            if emit_event is not None and ref is not None:
                try:
                    parsed = json.loads(content)
                except (TypeError, json.JSONDecodeError):
                    parsed = {}
                await emit_event({
                    "event_type": "tool_result_committed",
                    "result_id": f"{call['id']}:result",
                    "created_at": time(),
                    "ref": ref,
                    "status": "failed" if parsed.get("error") else "completed",
                    "output": content,
                    **(
                        {"error": str(parsed["error"])}
                        if parsed.get("error")
                        else {}
                    ),
                })
            results.append({"tool_call_id": call.get("id"), "name": name, "content": content})
        return results


def make_executor(agent, provider):
    run_manager = RunManager()
    executor = SubagentExecutor(
        chat_manager=FakeChatManager(provider),
        run_manager=run_manager,
        capability_registry=FakeRegistry(agent),
    )
    executor.chat_manager.run_manager = run_manager
    return executor, run_manager


async def wait_terminal(run_manager, conversation_id, run_id):
    for _ in range(100):
        state = run_manager.get_run(run_id)
        if state["status"] in {"completed", "failed", "cancelled"}:
            events = run_manager.read_records(run_id)
            return state, events
        await asyncio.sleep(0.02)
    raise AssertionError("run did not finish")


def test_empty_agent_tools_means_no_tools_and_star_allows_all_tools():
    agent = AgentDefinition(name="a", tools=[])
    executor, _ = make_executor(agent, FakeProvider([]))

    assert executor._filter_tools(agent.tools) == []
    assert [tool["function"]["name"] for tool in executor._filter_tools(None)] == [
        "read",
        "shell",
    ]
    assert [tool["function"]["name"] for tool in executor._filter_tools(["*"])] == [
        "read",
        "shell",
    ]
    assert [tool["function"]["name"] for tool in executor._filter_tools(["*"], disallowed_names=["shell"])] == [
        "read",
    ]


@pytest.mark.parametrize("allowed_tools", [None, ["*"], ["shell", "wait_command"]])
def test_subagent_tools_exclude_background_command_waiting(tmp_path, allowed_tools):
    executor, _ = make_executor(AgentDefinition(name="worker"), FakeProvider([]))
    manager = ToolManager({
        "tools": {"builtin": {"code": {"enabled": True, "workspace_roots": [str(tmp_path)]}}},
    })
    executor.chat_manager.tool_manager = manager

    names = {tool["function"]["name"] for tool in executor._filter_tools(allowed_tools)}

    assert "shell" in names
    assert "wait_command" not in names
    assert "wait_command" in manager.list_tools()


def test_subagent_build_messages_uses_prompt_builder_for_agent_skills(tmp_path):
    skill_path = tmp_path / "review" / "SKILL.md"
    skill_path.parent.mkdir()
    skill_path.write_text("# Review\n\n检查代码。", encoding="utf-8")
    registry = CapabilityRegistry()
    registry.add_agents([AgentDefinition(name="a", system_prompt="Agent base", skills=["review"])])
    registry.add_capabilities(
        [
            CapabilityDefinition(
                name="review",
                kind=CapabilityKind.SKILL,
                source=CapabilitySource.PROJECT,
                description="Review skill",
                path=skill_path,
            )
        ]
    )
    executor = SubagentExecutor(
        chat_manager=FakeChatManager(FakeProvider([])),
        run_manager=RunManager(),
        capability_registry=registry,
    )

    messages = executor._build_messages("a", "inspect", parent_node_id="node-1")

    assert "ChatTree Worker Fork Prompt" in messages[0]["content"]
    assert "Agent base" in messages[0]["content"]
    assert "Parent conversation node: node-1" in messages[0]["content"]
    assert "# ChatTree Core Prompt" not in messages[0]["content"]
    assert "Runtime mode: subagent worker" in messages[1]["content"]
    assert "<name>review</name>" in messages[2]["content"]
    assert "## Available Capabilities" not in messages[2]["content"]
    assert messages[3]["content"] == "inspect"


def test_subagent_rejects_invalid_input_schema_before_creating_run():
    agent = AgentDefinition(
        name="schema-agent",
        input_schema={
            "type": "object",
            "required": ["task"],
            "properties": {"task": {"type": "string"}},
        },
    )
    executor, run_manager = make_executor(agent, FakeProvider([]))

    async def run():
        with pytest.raises(ValueError, match="input_schema"):
            await executor.start(
                conversation_id="conv",
                agent_name="schema-agent",
                input_data={"task": 123},
            )
        assert run_manager.list_runs("conv") == []

    asyncio.run(run())


def test_subagent_timeout_seconds_fails_run():
    agent = AgentDefinition(name="slow", timeout_seconds=1)
    provider = FakeProvider([
        [{"status": "content", "event_type": "content_delta", "text": "late", "_delay": 2}],
    ])
    executor, run_manager = make_executor(agent, provider)

    async def run():
        record = await executor.start(
            conversation_id="conv",
            agent_name="slow",
            input_data="hello",
        )
        state, events = await wait_terminal(run_manager, "conv", record["run_id"])
        assert state["status"] == "failed"
        assert "timeout" in state["metadata"]["error"].lower()
        assert [event.get("record_type") for event in events].count("run_finished") == 1
        assert events[-1]["record_type"] == "run_finished"
        assert events[-1]["status"] == "failed"

    asyncio.run(run())


def test_subagent_records_provider_status_without_including_it_in_answer():
    status = {"phase": "waiting", "started_at": 123.0, "retry_count": 2, "error_code": "503"}
    provider = FakeProvider([[
        {"status": "content", "event_type": "provider_status", "payload": status},
        {"status": "content", "event_type": "provider_status", "payload": {**status, "phase": "active", "error_code": None}},
        {"status": "content", "event_type": "content_delta", "text": "继续输出"},
        {"status": "complete"},
    ]])
    executor, run_manager = make_executor(AgentDefinition(name="worker"), provider)

    async def scenario():
        run = await executor.start(conversation_id="conv", agent_name="worker", input_data="继续")
        state, records = await wait_terminal(run_manager, "conv", run["run_id"])
        assert state["status"] == "completed"
        statuses = [record for record in records if record["record_type"] == "provider_status"]
        assert [record["phase"] for record in statuses] == ["waiting", "active"]
        assert statuses[0]["retry_count"] == 2
        assert statuses[0]["error_code"] == "503"
        snapshot = run_manager.timeline_snapshot(run["run_id"])["state"]
        assert snapshot["answer"] == "继续输出"
        assert snapshot["provider_status"] is None

    asyncio.run(scenario())


def test_subagent_max_turns_limits_model_rounds():
    agent = AgentDefinition(name="limited", max_turns=1, tools=["read"])
    provider = FakeProvider([
        [
            {
                "status": StreamStatus.COMPLETE,
                "event_type": "tool_calls_committed",
                "tool_calls": [
                    {"id": "call-1", "function": {"name": "read"}},
                ],
            }
        ],
        [{"status": StreamStatus.COMPLETE, "content": "should not run"}],
    ])
    executor, run_manager = make_executor(agent, provider)
    # 轻量 ChatManager 可以只提供执行能力，不强制配置持久化仓库。
    assert not hasattr(executor.chat_manager, "chat_repository")

    async def run():
        record = await executor.start(
            conversation_id="conv",
            agent_name="limited",
            input_data="hello",
        )
        state, _ = await wait_terminal(run_manager, "conv", record["run_id"])
        assert state["status"] == "failed"
        assert provider.call_count == 1
        assert "max_turns" in state["metadata"]["error"]

    asyncio.run(run())


@pytest.mark.parametrize("runtime", [None, "workflow"])
def test_subagent_refreshes_request_time_after_tools(monkeypatch, runtime):
    now = datetime(2026, 11, 13, 23, 59, 59, tzinfo=timezone(timedelta(hours=8)))
    monkeypatch.setattr(prompt_types, "datetime", SimpleNamespace(now=lambda: SimpleNamespace(astimezone=lambda: now)))
    agent = AgentDefinition(name="worker", tools=["read"], metadata={"runtime": runtime})
    provider = FakeProvider([
        [{
            "status": StreamStatus.COMPLETE,
            "event_type": "tool_calls_committed",
            "tool_calls": [{"id": "read-1", "function": {"name": "read"}}],
        }],
        [{"status": "content", "event_type": "content_delta", "text": "完成"}, {"status": StreamStatus.COMPLETE}],
    ])
    executor, run_manager = make_executor(agent, provider)

    async def execute_tool(*_args, **_kwargs):
        nonlocal now
        now += timedelta(seconds=1)
        return "ok"

    monkeypatch.setattr(executor.chat_manager.tool_manager, "execute_tool", execute_tool)

    async def run():
        record = await executor.start(conversation_id="conv", agent_name="worker", input_data="读取文件")
        state, _ = await wait_terminal(run_manager, "conv", record["run_id"])
        assert state["status"] == "completed", state["metadata"]

    asyncio.run(run())
    assert provider.call_count == 2
    for call, expected in zip(provider.calls, ("2026-11-13 23:59:59", "2026-11-14 00:00:00")):
        lines = [
            line for message in call["messages"]
            for line in str(message.get("content") or "").splitlines()
            if line.startswith("本次请求发送时间：")
        ]
        assert lines == [f"本次请求发送时间：{expected} UTC+8"]
        assert call["messages"][-1]["content"] == lines[0]
    first, second = [call["messages"] for call in provider.calls]
    assert second[:len(first) - 1] == first[:-1]
    assert second[-2]["tool_call_id"] == "read-1"



def test_subagent_observations_persist_across_rounds_but_not_runs(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    target = project / "file.txt"
    target.write_text("old\n", encoding="utf-8")
    workspace = normalize_workspace({"cwd": str(project)})
    provider = FakeProvider([
        [{
            "status": StreamStatus.COMPLETE,
            "event_type": "tool_calls_committed",
            "tool_calls": [{
                "id": "read-1",
                "function": {"name": "read", "arguments": json.dumps({"path": "file.txt"})},
            }],
        }],
        [{
            "status": StreamStatus.COMPLETE,
            "event_type": "tool_calls_committed",
            "tool_calls": [{
                "id": "write-1",
                "function": {
                    "name": "edit",
                    "arguments": json.dumps({
                        "operation": "overwrite",
                        "path": "file.txt",
                        "content": "first\n",
                    }),
                },
            }],
        }],
        [{"status": StreamStatus.CONTENT, "event_type": "content_delta", "text": "first done"}, {"status": StreamStatus.COMPLETE}],
        [{
            "status": StreamStatus.COMPLETE,
            "event_type": "tool_calls_committed",
            "tool_calls": [{
                "id": "write-2",
                "function": {
                    "name": "edit",
                    "arguments": json.dumps({
                        "operation": "overwrite",
                        "path": "file.txt",
                        "content": "second\n",
                    }),
                },
            }],
        }],
        [{"status": StreamStatus.CONTENT, "event_type": "content_delta", "text": "second done"}, {"status": StreamStatus.COMPLETE}],
    ])
    chat_manager = FakeChatManager(provider)
    chat_manager.tool_manager = ToolManager({
        "tools": {
            "builtin": {
                "enabled": True,
                "code": {"enabled": True, "workspace_roots": [str(tmp_path)]},
                "web_search": {"enabled": False},
            }
        }
    })
    executor = SubagentExecutor(
        chat_manager=chat_manager,
        run_manager=RunManager(),
        capability_registry=FakeRegistry(AgentDefinition(name="writer", tools=["read", "edit"])),
    )

    async def run():
        first = await executor.start(
            conversation_id="conv",
            agent_name="writer",
            input_data="first",
            workspace=workspace,
        )
        first_state, first_events = await wait_terminal(executor.run_manager, "conv", first["run_id"])
        second = await executor.start(
            conversation_id="conv",
            agent_name="writer",
            input_data="second",
            workspace=workspace,
        )
        second_state, second_events = await wait_terminal(executor.run_manager, "conv", second["run_id"])

        assert first_state["status"] == second_state["status"] == "completed"
        first_results = [json.loads(event["output"]) for event in first_events if event.get("record_type") == "tool_result_committed"]
        second_results = [json.loads(event["output"]) for event in second_events if event.get("record_type") == "tool_result_committed"]
        assert "error" not in first_results[-1]
        assert second_results[0]["error"]["type"] == "stale_file"
        assert target.read_text(encoding="utf-8") == "first\n"

    asyncio.run(run())


def test_default_subagent_tool_round_limit_is_500():
    assert DEFAULT_MAX_TOOL_ROUNDS == 500


def test_default_subagent_max_turns_is_1000():
    assert DEFAULT_MAX_TURNS == 1000


def test_subagent_output_schema_validates_json_result():
    agent = AgentDefinition(
        name="output-schema",
        output_schema={
            "type": "object",
            "required": ["ok"],
            "properties": {"ok": {"type": "boolean"}},
        },
    )
    provider = FakeProvider([
        [
            {"status": "content", "event_type": "content_delta", "text": "{\"ok\":\"yes\"}"},
            {"status": StreamStatus.COMPLETE},
        ],
    ])
    executor, run_manager = make_executor(agent, provider)

    async def run():
        record = await executor.start(
            conversation_id="conv",
            agent_name="output-schema",
            input_data="hello",
        )
        state, events = await wait_terminal(run_manager, "conv", record["run_id"])
        assert state["status"] == "failed"
        assert "output_schema" in state["metadata"]["error"]
        assert [event.get("record_type") for event in events].count("run_finished") == 1
        assert events[-1]["record_type"] == "run_finished"
        assert events[-1]["status"] == "failed"

    asyncio.run(run())


@pytest.mark.parametrize("settings, expected", [
    ({}, ("parent-provider", "parent-model")),
    ({"provider_id": "other-provider", "model_id": "other-model"}, ("other-provider", "other-model")),
    ({"provider_id": "parent-provider", "model_id": "other-model"}, ("parent-provider", "other-model")),
])
def test_global_subagent_model_is_resolved_before_run_creation(monkeypatch, settings, expected):
    monkeypatch.setitem(cfg.data, "subagent", settings)
    provider = FakeProvider([[{"status": "content", "event_type": "content_delta", "text": "完成"}]])
    executor, runs = make_executor(AgentDefinition(name="worker", model_id="role-model"), provider)

    async def scenario():
        record = await executor.start(
            conversation_id="conv", agent_name="worker", input_data="检查",
            provider_id="parent-provider", model_id="parent-model",
        )
        # 排队后更改全局选择，不能改变已创建运行的路由。
        monkeypatch.setitem(cfg.data, "subagent", {"provider_id": "changed", "model_id": "changed"})
        state, _ = await wait_terminal(runs, "conv", record["run_id"])
        assert state["status"] == "completed"
        assert (state["metadata"]["provider_id"], state["metadata"]["model_id"]) == expected
        assert executor.chat_manager.model_manager.model_requests == [expected]
        assert provider.calls[0]["model"] == expected[1]
        assert executor.chat_manager.conversation.current_model == "fake-model"

    asyncio.run(scenario())


@pytest.mark.parametrize("threshold", [None, 3000])
@pytest.mark.parametrize("summary_finish", ["stop", "length", "stopped"])
def test_subagent_compaction_is_persistent_and_isolated(tmp_path, monkeypatch, threshold, summary_finish):
    from unittest.mock import AsyncMock
    from backend.core.chat.compact import COMPACT_MAX_OUTPUT_TOKENS

    monkeypatch.setitem(cfg.data, "subagent", {"compact_threshold": threshold})
    monkeypatch.setitem(cfg.data, "context_window", 200_000)
    task = "整理资料并给出结论"

    def tool_round(index):
        return [{
            "status": StreamStatus.COMPLETE,
            "event_type": "tool_calls_committed",
            "tool_calls": [{"id": f"read-{index}", "function": {"name": "read", "arguments": "{}"}}],
        }]

    summary_round = [
        {"status": "content", "event_type": "content_delta", "text": "<summary>已读资料，继续整理。</summary>"},
        {"status": "stopped" if summary_finish == "stopped" else "complete",
         "metadata": {"finish_reason": summary_finish}, "tokens_used": 42},
    ]
    provider = FakeProvider([
        tool_round(1), deepcopy(summary_round), tool_round(2), deepcopy(summary_round),
        [{"status": "content", "event_type": "content_delta", "text": "最终结论"}],
    ])
    manager = ChatManager(
        FakeModelManager(provider), ChatStorage(str(tmp_path / "conversations")),
        PromptStorage(str(tmp_path / "prompts")), FakeToolManager(),
    )
    manager._execute_tool_calls = MethodType(FakeChatManager._execute_tool_calls, manager)
    manager.tool_manager.execute_tool = AsyncMock(return_value="历史事实" * 1500)
    route = fake_model_route("fake-provider", "fake-model")
    route["capabilities"]["context_length"] = 5000
    monkeypatch.setattr(manager.model_manager, "get_route", lambda *_: route)
    runs = RunManager(repository=SQLiteRunRepository(manager.chat_repository.persistence))
    manager.run_manager = runs
    conversation = manager.create_conversation("主对话保持不变")
    before = manager.get_conversation(conversation.metadata["id"]).to_dict()
    executor = SubagentExecutor(
        chat_manager=manager, run_manager=runs,
        capability_registry=FakeRegistry(AgentDefinition(name="worker", tools=["read"])),
    )

    async def scenario():
        record = await executor.start(
            conversation_id=conversation.metadata["id"], agent_name="worker", input_data=task,
            provider_id="fake-provider", model_id="fake-model", parent_node_id=conversation.current_node_id,
        )
        state, records = await wait_terminal(runs, conversation.metadata["id"], record["run_id"])
        boundaries = [item for item in records if item.get("subtype") == "compact_boundary"]
        summaries = [item for item in records if item.get("subtype") == "compact_summary"]
        if summary_finish == "stop":
            assert state["status"] == "completed"
            assert len(boundaries) == len(summaries) == 2
            assert [call.get("max_tokens") for call in provider.calls] == [None, COMPACT_MAX_OUTPUT_TOKENS, None, COMPACT_MAX_OUTPUT_TOKENS, None]
            for index in (1, 3):
                assert provider.calls[index]["tools"] is None
            for index in (2, 4):
                messages = provider.calls[index]["messages"]
                assert sum(message["content"] == task for message in messages) == 1
                assert any("已读资料" in str(message["content"]) for message in messages)
                assert any("ChatTree Worker Fork Prompt" in str(message["content"]) for message in messages)
                assert not any(message.get("tool_calls") or message.get("model_state_items") for message in messages)
                assert "历史事实" not in json.dumps(messages, ensure_ascii=False)
            snapshot = runs.timeline_snapshot(record["run_id"])
            assert snapshot["state"]["answer"] == "最终结论"
            assert len([item for item in snapshot["state"]["entries"] if item["type"] == "compact"]) == 2
            reloaded_runs = RunManager(repository=SQLiteRunRepository(manager.chat_repository.persistence))
            assert reloaded_runs.timeline_snapshot(record["run_id"])["state"]["answer"] == "最终结论"
        else:
            assert state["status"] == ("cancelled" if summary_finish == "stopped" else "failed")
            assert not boundaries and not summaries
            assert len(provider.calls) == 2
        assert manager.get_conversation(conversation.metadata["id"]).to_dict() == before
        assert manager.canonical_messages_by_node(conversation.metadata["id"], list(conversation.nodes)) == {}

    asyncio.run(scenario())
