import asyncio
import json
from time import time
from types import SimpleNamespace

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
from backend.core.config.types import StreamStatus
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

    async def generate_response_stream(self, **kwargs):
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

    def get_route(self, provider_id, model_id):
        return fake_model_route(provider_id, model_id)

    def get_model(self, provider_id, model_id, is_async=False):
        return self.provider


class FakeChatManager:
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
