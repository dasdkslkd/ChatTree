import unittest
import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from backend.api.dependencies import get_chat_manager, get_run_manager, get_subagent_executor, get_workflow_manager
from backend.api.routes import messages as messages_route
from backend.api.routes import runs as runs_route
from backend.api.routes.messages import SendMessageRequest
from backend.core.agents.mailbox import AgentMailbox
from backend.core.agents.runtime import AgentRuntime
from backend.core.agents.subagent_executor import SubagentExecutor
from backend.core.agents.types import AgentSource
from backend.core.capabilities.agent_loader import load_agent_roots
from backend.core.capabilities.registry import CapabilityRegistry
from backend.core.capabilities.types import (
    AgentDefinition,
    CapabilityDefinition,
    CapabilityKind,
    CapabilitySource,
)
from backend.core.chat.chat_manager import ChatManager
from backend.core.chat.node import NodeManager
from backend.core.config.types import Message, ModelRoute, Role, StreamStatus
from backend.core.prompts import PromptBuilder
from backend.core.prompts import types as prompt_types
from backend.core.prompts.runtime_context import (
    format_task_turn_context_for_prompt,
    runtime_prompt_context,
)
from backend.core.prompts.catalog import (
    PROMPT_SOURCES,
    load_prompt_template,
    validate_prompt_catalog,
)
from backend.core.prompts.types import PromptBuildRequest
from backend.core.runs import (
    RunKind,
    RunManager,
    RunRecord,
    RunStartResult,
    RunStatus,
    canonical_run_record,
)


def _subagent_metadata(agent_name="implementer", task="test"):
    return {
        "agent_name": agent_name,
        "provider_id": "provider",
        "model_id": "model",
        "context_mode": "fresh",
        "task_context_mode": "detached",
        "delivery_policy": "notify",
        "permission_mode": "default",
    }


def _command_metadata(**extra):
    return {
        "command": "echo test",
        "cwd": ".",
        "shell": "powershell",
        **extra,
    }


def _workflow_metadata():
    return {
        "script": "export default () => null",
        "args": {},
        "budget": {},
        "permission_mode": "default",
    }


def _chat_metadata():
    return {
        "provider_id": "provider",
        "model_id": "model",
        "permission_mode": "default",
        "task_context_mode": "attached",
    }


async def _append_final_assistant(run_manager, run_id, message_id="assistant-final"):
    await run_manager.append_event(run_id, canonical_run_record(
        "message_committed",
        {
            "message_id": message_id,
            "role": "assistant",
            "content": run_manager.stored_text("完成"),
            "audience": "both",
            "created_at": 1.0,
            "round_index": 0,
        },
    ))
from backend.core.runs.journal import RunJournal
from backend.core.plans import PlanLedger
from backend.core.persistence.database import SQLitePersistence
from backend.core.persistence.plan_repository import SQLitePlanRepository
from backend.core.persistence.run_repository import SQLiteRunRepository
from backend.core.tasks import ActiveTaskService, TaskContextMode, TaskOutcome, TaskTurnContext
from backend.core.workflows.workflow_manager import WorkflowManager
from backend.core.slash.dispatcher import SlashCommandDispatcher
from backend.core.slash.registry import SlashCommandRegistry
from backend.core.workflows.js_runner import WorkflowJsRunner, WorkflowScriptError
from backend.core.workflows.runtime_bridge import WorkflowRuntimeBridge


class _TestTranscriptPatchSession:
    def __init__(self):
        self.revision = 0
        self.snapshot = None

    def feed(self, payload, *, emit=True):
        if not emit:
            return None
        conversation_id = payload.get("conversation_id") or "conversation-1"
        node_id = payload.get("target_node_id") or payload.get("node_id") or "node-1"
        self.revision += 1
        return {
            "type": "transcript_patch",
            "conversation_id": conversation_id,
            "node_id": node_id,
            "revision": self.revision,
            "operations": [],
        }

    def restore(self, snapshot):
        self.snapshot = snapshot

    def restored_patch(self):
        self.revision += 1
        return {
            "type": "transcript_patch",
            "conversation_id": self.snapshot.get("conversation_id") or "conversation-1",
            "node_id": self.snapshot.get("node_id") or "node-1",
            "revision": self.revision,
            "operations": [],
        }


class _TestTranscriptAssembler:
    def patch_session(self, run_id, from_event=0):
        return _TestTranscriptPatchSession()


def _run_start_request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/conversations/conversation-1/messages/runs",
            "headers": [],
            "query_string": b"",
            "server": ("test", 80),
            "client": ("test", 123),
            "scheme": "http",
            "root_path": "",
            "http_version": "1.1",
            "state": {"request_id": "request-slash-test"},
        }
    )


async def _produce_message_events(request, chat_manager, run_manager):
    slash_result = SlashCommandDispatcher().dispatch(request.content)
    run = await run_manager.create_run(
        conversation_id="conversation-1",
        kind=RunKind(str(slash_result.run_kind or RunKind.CHAT.value)),
        anchor_node_id=request.parent_node_id,
        summary=request.content[:80],
        metadata={
            "provider_id": request.provider_id or "provider",
            "model_id": request.model_id or "model",
            "permission_mode": request.tool_permission_mode or "default",
            "task_context_mode": request.task_context_mode or "attached",
        },
    )
    if slash_result.kind.value == "direct_response":
        await messages_route._produce_direct_response(
            run=run,
            conversation_id="conversation-1",
            request=request,
            slash_result=slash_result,
            chat_manager=chat_manager,
            run_manager=run_manager,
        )
    else:
        await messages_route._produce_chat_run(
            run=run,
            conversation_id="conversation-1",
            request=request,
            chat_manager=chat_manager,
            run_manager=run_manager,
        )
    return [
        event
        async for event in runs_route._subscribe_sse(
            run_manager,
            _TestTranscriptAssembler(),
            run.run_id,
        )
    ]


def _system_text(messages):
    return "\n\n".join(
        str(message.get("content") or "")
        for message in messages
        if message.get("role") == "system"
    )


def _append_canonical_turn(manager, conversation, user_content, assistant_content=None):
    parent_id = conversation.current_node_id
    node = NodeManager.create_node(parent_id=parent_id)
    conversation.add_node(node, parent_id=parent_id)
    manager.chat_repository.save(conversation)
    run_manager = manager.run_manager or RunManager(
        repository=SQLiteRunRepository(manager.chat_repository.persistence)
    )
    manager.run_manager = run_manager

    async def commit_turn():
        records = [canonical_run_record("message_committed", {
            "message_id": f"user:{node['id']}",
            "role": Role.USER.value,
            "content": run_manager.stored_text(user_content),
            "audience": "both",
            "created_at": 1.0,
        })]
        records.append(canonical_run_record("message_committed", {
            "message_id": f"assistant:{node['id']}",
            "role": Role.ASSISTANT.value,
            "content": run_manager.stored_text(assistant_content or "已记录"),
            "audience": "both",
            "created_at": 2.0,
            "round_index": 0,
        }))
        run = await run_manager.create_run(
            conversation_id=conversation.metadata["id"],
            kind=RunKind.CHAT,
            anchor_node_id=parent_id,
            target_node_id=node["id"],
            metadata=_chat_metadata(),
            initial_records=records,
        )
        await run_manager.finish_run(run.run_id, RunStatus.COMPLETED)

    asyncio.run(commit_turn())
    return node


def _add_canonical_user_message(manager, conversation, content):
    run_manager = manager.run_manager or RunManager(
        repository=SQLiteRunRepository(manager.chat_repository.persistence)
    )
    manager.run_manager = run_manager

    async def commit_message():
        run = await run_manager.create_run(
            conversation_id=conversation.metadata["id"],
            kind=RunKind.CHAT,
            target_node_id=conversation.current_node_id,
            metadata=_chat_metadata(),
            initial_records=[canonical_run_record("message_committed", {
                "message_id": f"user:{conversation.current_node_id}",
                "role": Role.USER.value,
                "content": run_manager.stored_text(content),
                "audience": "both",
                "created_at": 1.0,
            }), canonical_run_record("message_committed", {
                "message_id": f"assistant:{conversation.current_node_id}",
                "role": Role.ASSISTANT.value,
                "content": run_manager.stored_text("已记录"),
                "audience": "both",
                "created_at": 2.0,
                "round_index": 0,
            })],
        )
        await run_manager.finish_run(run.run_id, RunStatus.COMPLETED)

    asyncio.run(commit_message())


def _plan_ledger_for_storage(storage):
    persistence = SQLitePersistence(Path(storage.storage_dir).parent)
    persistence.initialize()
    return PlanLedger(repository=SQLitePlanRepository(persistence))


class PromptCatalogTests(unittest.TestCase):
    def test_core_prompt_loads_as_chattree_prompt(self):
        text = load_prompt_template("core")
        self.assertIn("ChatTree", text)
        self.assertNotIn("Claude Code", text)
        self.assertNotIn("Codex", text)
        self.assertGreaterEqual(len(text), 3000)

    def test_core_prompt_defines_command_tool_boundaries(self):
        text = load_prompt_template("core")
        self.assertIn("shell", text)
        self.assertIn("Use `shell` for command execution that should start foreground", text)
        self.assertIn("auto-background", text)
        self.assertIn("active shell declared by the command tool description", text)
        self.assertNotIn("start_background_command", text)
        self.assertIn("wait_command", text)
        self.assertNotIn("run_command", text)
        self.assertIn("its timeout applies only to that wait call", text)
        self.assertIn("`wait_agent`", text)
        self.assertIn("Plan the complete tool wave before emitting it", text)
        self.assertIn("use one batched `read` without a preceding `glob`", text)
        self.assertIn("run one consolidated validation", text)
        self.assertNotIn("file versions", text)
        self.assertNotIn("expected_version", text)

    def test_core_prompt_distinguishes_fresh_subagents_from_forks(self):
        text = load_prompt_template("core")
        self.assertIn("Fresh subagents start without the current conversation context", text)
        self.assertIn("A fork inherits the current conversation context", text)

    def test_side_prompt_is_not_registered(self):
        self.assertNotIn("side", PROMPT_SOURCES)
        self.assertNotIn("btw", PROMPT_SOURCES)

    def test_required_templates_have_source_mappings(self):
        for name in ["core", "fork", "workflow", "review", "init"]:
            self.assertIn(name, PROMPT_SOURCES)
            self.assertTrue(PROMPT_SOURCES[name])

    def test_prompt_catalog_validation_can_skip_local_reference_files(self):
        with patch.dict(PROMPT_SOURCES, {"core": ("reference/does-not-exist.md",)}, clear=False):
            validate_prompt_catalog(require_source_files=False)

    def test_templates_are_not_short_summaries(self):
        minimums = {
            "core": 3000,
            "fork": 1200,
            "workflow": 9000,
            "review": 3000,
            "init": 8000,
            "agent:explorer": 600,
            "agent:planner": 600,
            "agent:implementer": 600,
            "agent:reviewer": 600,
            "agent:verifier": 600,
            "agent:workflow-worker": 600,
        }
        for name, minimum in minimums.items():
            with self.subTest(name=name):
                self.assertGreaterEqual(len(load_prompt_template(name)), minimum)

    def test_no_legacy_side_conversation_prompt_text_remains(self):
        forbidden = ["side conversation"]
        for name in PROMPT_SOURCES:
            text = load_prompt_template(name).lower()
            for phrase in forbidden:
                self.assertNotIn(phrase, text, name)

    def test_templates_have_no_unrendered_source_variables(self):
        forbidden_terms = ["AskUserQuestion", "SYSTEM_TAG_NAME", "AGENT_TOOL_NAME", "WORKFLOW_TOOL_NAME"]
        for name in PROMPT_SOURCES:
            text = load_prompt_template(name)
            with self.subTest(name=name):
                self.assertNotIn("<!--", text)
                self.assertNotRegex(text.lower(), r"(?m)^source:\s*$")
                self.assertNotIn("reference/claude", text.lower())
                self.assertNotIn("reference/codex", text.lower())
                for term in forbidden_terms:
                    self.assertNotIn(term, text)
                self.assertNotRegex(text, r"\$\{[A-Z0-9_]+\}")
                if name != "review":
                    self.assertNotIn("{{", text)
                    self.assertNotIn("}}", text)
                self.assertNotRegex(text, r"(?m)^\s*import\s+")

    def test_agent_templates_strip_frontmatter_for_prompt_consumers(self):
        for name in PROMPT_SOURCES:
            if not name.startswith("agent:"):
                continue
            with self.subTest(name=name):
                text = load_prompt_template(name)
                self.assertTrue(text.startswith("# ChatTree"))
                self.assertNotIn("permission_mode:", text)
                self.assertNotIn("timeout_seconds:", text)


class PromptBuilderFrameworkTests(unittest.TestCase):
    def test_default_core_prompt_injected_when_no_custom_system_prompt(self):
        messages = PromptBuilder().build(
            PromptBuildRequest(
                base_messages=[
                    {"role": "user", "content": "hello"},
                ],
                include_core_prompt=True,
            )
        )
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("ChatTree", messages[0]["content"])
        self.assertEqual(messages[1]["role"], "user")

    def test_core_prompt_injected_after_existing_system_messages(self):
        messages = PromptBuilder().build(
            PromptBuildRequest(
                base_messages=[
                    {"role": "system", "content": "user selected system"},
                    {"role": "user", "content": "hello"},
                ],
                include_core_prompt=True,
            )
        )
        self.assertEqual(messages[0]["content"], "user selected system")
        self.assertEqual(messages[1]["role"], "system")
        self.assertIn("ChatTree", messages[1]["content"])
        self.assertEqual(messages[2]["role"], "user")

    def test_custom_system_prompt_override_replaces_core_prompt(self):
        messages = PromptBuilder().build(
            PromptBuildRequest(
                base_messages=[
                    {"role": "user", "content": "hello"},
                ],
                include_core_prompt=True,
                custom_system_prompt="user selected system",
                custom_system_prompt_mode="override",
            )
        )
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[0]["content"], "user selected system")
        self.assertEqual(messages[1]["role"], "user")
        self.assertFalse(any("ChatTree" in message.get("content", "") for message in messages))

    def test_custom_system_prompt_append_keeps_core_prompt_then_custom_prompt(self):
        messages = PromptBuilder().build(
            PromptBuildRequest(
                base_messages=[
                    {"role": "user", "content": "hello"},
                ],
                include_core_prompt=True,
                custom_system_prompt="user selected system",
                custom_system_prompt_mode="append",
            )
        )
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("ChatTree", messages[0]["content"])
        self.assertEqual(messages[1]["role"], "system")
        self.assertEqual(messages[1]["content"], "user selected system")
        self.assertEqual(messages[2]["role"], "user")

    def test_runtime_context_order_with_override_capabilities_skills_and_history(self):
        self.assertTrue(hasattr(prompt_types, "RuntimePromptContext"))
        runtime_context = prompt_types.RuntimePromptContext(
            name="main",
            content="Runtime mode: main chat",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            skill_path = Path(temp_dir) / "review" / "SKILL.md"
            skill_path.parent.mkdir()
            skill_path.write_text("# Review\n\n检查代码。", encoding="utf-8")
            registry = CapabilityRegistry()
            registry.add_capabilities([
                CapabilityDefinition(
                    name="review",
                    kind=CapabilityKind.SKILL,
                    source=CapabilitySource.PROJECT,
                    description="Review skill",
                    path=skill_path,
                )
            ])

            messages = PromptBuilder(registry).build(
                PromptBuildRequest(
                    base_messages=[{"role": "user", "content": "hello"}],
                    active_skill_names=["review"],
                    custom_system_prompt="override prompt",
                    custom_system_prompt_mode="override",
                    runtime_context=runtime_context,
                )
            )

        self.assertEqual(messages[0]["content"], "override prompt")
        self.assertIn("Runtime mode: main chat", messages[1]["content"])
        self.assertIn("## Available Capabilities", messages[2]["content"])
        self.assertIn("<name>review</name>", messages[3]["content"])
        self.assertEqual(messages[4]["content"], "hello")
        self.assertFalse(any("# ChatTree Core Prompt" in message.get("content", "") for message in messages))

    def test_runtime_context_order_with_append_custom_prompt(self):
        self.assertTrue(hasattr(prompt_types, "RuntimePromptContext"))
        messages = PromptBuilder().build(
            PromptBuildRequest(
                base_messages=[{"role": "user", "content": "hello"}],
                custom_system_prompt="append prompt",
                custom_system_prompt_mode="append",
                runtime_context=prompt_types.RuntimePromptContext(
                    name="main",
                    content="Runtime mode: main chat",
                ),
            )
        )

        self.assertIn("# ChatTree Core Prompt", messages[0]["content"])
        self.assertIn("Runtime mode: main chat", messages[1]["content"])
        self.assertEqual(messages[2]["content"], "append prompt")
        self.assertEqual(messages[3]["content"], "hello")


class ChatManagerPromptSelectionTests(unittest.TestCase):
    class FakeStorage:
        def __init__(self):
            self.tmp = tempfile.TemporaryDirectory()
            self.storage_dir = str(Path(self.tmp.name) / "conversations")

    class FakePromptStorage:
        def load(self, prompt_id):
            self.loaded_id = prompt_id
            return "snapshot prompt body"

    def test_create_conversation_snapshots_selected_prompt_metadata_without_root_system_message(self):
        storage = self.FakeStorage()
        prompts = self.FakePromptStorage()
        manager = ChatManager(model_manager=None, storage=storage, prompts=prompts)

        conversation = manager.create_conversation(
            "title",
            prompt_id="prompt-1",
            prompt_mode="append",
        )

        self.assertEqual(prompts.loaded_id, "prompt-1")
        self.assertEqual(
            conversation.metadata["selected_system_prompt"],
            {
                "id": "prompt-1",
                "mode": "append",
                "content": "snapshot prompt body",
            },
        )
        root = conversation.nodes[conversation.root_node_id]
        self.assertNotIn("system_message", root)


class ChatManagerRuntimeContextTests(unittest.IsolatedAsyncioTestCase):
    class FakeStorage:
        def __init__(self):
            self.tmp = tempfile.TemporaryDirectory()
            self.storage_dir = str(Path(self.tmp.name) / "conversations")

    class FakePromptStorage:
        def load(self, prompt_id):
            return None

    class CapturingProvider:
        def __init__(self):
            self.messages = None

        async def generate_response_stream(self, **kwargs):
            self.messages = kwargs["messages"]
            yield {
                "status": StreamStatus.COMPLETE,
                "content": "",
                "tokens_used": 0,
                "metadata": {"finish_reason": "stop"},
            }

    def test_main_chat_builds_main_runtime_context(self):
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
        )
        conversation = manager.create_conversation("title")

        messages = manager._build_prompt_messages(conversation, [])

        self.assertIn("# ChatTree Core Prompt", messages[0]["content"])
        self.assertIn("do not stop at a proposal or defer action", messages[0]["content"])
        runtime_prompt = _system_text(messages)
        self.assertIn("Runtime mode: main chat", runtime_prompt)
        self.assertNotIn("start_subagent", runtime_prompt)
        self.assertNotIn("spawn_agent", runtime_prompt)

    def test_main_runtime_context_includes_plan_mode_rules_when_enabled(self):
        storage = self.FakeStorage()
        manager = ChatManager(
            model_manager=None,
            storage=storage,
            prompts=self.FakePromptStorage(),
            plan_ledger=_plan_ledger_for_storage(storage),
        )
        conversation = manager.create_conversation("title")

        messages = manager._build_prompt_messages(conversation, [])

        runtime_prompt = _system_text(messages)
        self.assertIn("Plan mode rules:", runtime_prompt)
        self.assertIn("Use `enter_plan_mode` only when", runtime_prompt)
        self.assertIn("genuine ambiguity", runtime_prompt)
        self.assertIn("Do not enter plan mode merely because the task is large", runtime_prompt)
        self.assertIn("When the user asks you to implement now", runtime_prompt)
        self.assertIn("Use `ask_user_question` in plan mode only for genuine user decisions", runtime_prompt)

    def test_active_plan_mode_prompt_stays_read_only_and_allows_questions(self):
        storage = self.FakeStorage()
        manager = ChatManager(
            model_manager=None,
            storage=storage,
            prompts=self.FakePromptStorage(),
            plan_ledger=_plan_ledger_for_storage(storage),
        )
        conversation = manager.create_conversation("title")
        root = conversation.nodes[conversation.current_node_id]
        root["tool_permission_mode"] = "plan"

        messages = manager._build_prompt_messages(conversation, [])

        runtime_prompt = _system_text(messages)
        self.assertIn("Plan mode is active:", runtime_prompt)
        self.assertIn("read-only planning phase", runtime_prompt)
        self.assertIn("Use `ask_user_question` only when a genuine user decision is required", runtime_prompt)

    def test_plan_control_tools_are_visible_only_in_plan_mode(self):
        manager = ChatManager.__new__(ChatManager)
        tools = [
            {"type": "function", "function": {"name": "enter_plan_mode"}},
            {"type": "function", "function": {"name": "ask_user_question"}},
            {"type": "function", "function": {"name": "exit_plan_mode"}},
            {"type": "function", "function": {"name": "read"}},
            {"type": "function", "function": {"name": "edit"}},
            {"type": "function", "function": {"name": "shell"}},
        ]

        normal_names = {
            tool["function"]["name"]
            for tool in manager._filter_plan_tools_for_mode(tools, "modify_only")
        }
        plan_names = {
            tool["function"]["name"]
            for tool in manager._filter_plan_tools_for_mode(tools, "plan")
        }

        self.assertEqual(normal_names, {"enter_plan_mode", "read", "edit", "shell"})
        self.assertEqual(plan_names, {"ask_user_question", "exit_plan_mode", "read"})

    async def test_attached_runtime_context_lists_active_task_without_internal_ids(self):
        task_service = ActiveTaskService()
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
            task_service=task_service,
        )
        conversation = manager.create_conversation("title")
        await task_service.create_task(
            conversation_id=conversation.metadata["id"],
            title="检查 reference 中的 plan 模式",
            detail="x" * 260,
            steps=[
                {"title": "读取实现", "detail": "核对任务持久化与分支注入"},
                {"title": "验证行为"},
            ],
            created_by_run_id="run-1",
        )

        messages = manager._build_prompt_messages(conversation, [])

        runtime_prompt = _system_text(messages)
        self.assertIn("Active Conversation Task", runtime_prompt)
        self.assertIn("Task detail:", runtime_prompt)
        self.assertIn("x" * 120, runtime_prompt)
        self.assertIn("1. [pending] 读取实现", runtime_prompt)
        self.assertIn("核对任务持久化与分支注入", runtime_prompt)
        self.assertIn("2. [pending] 验证行为", runtime_prompt)
        self.assertIn("pass `step`", runtime_prompt)
        self.assertNotIn("taskgen_", runtime_prompt)
        self.assertNotIn("task_id", runtime_prompt)
        self.assertNotIn("x" * 200, runtime_prompt)

    async def test_terminal_task_outcome_preserves_sibling_progress_for_final_model_round(self):
        task_service = ActiveTaskService()

        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
            task_service=task_service,
        )
        conversation = manager.create_conversation("title")
        task = await task_service.create_task(
            conversation_id=conversation.metadata["id"],
            title="三步任务",
            steps=[{"title": "第一步"}, {"title": "第二步"}, {"title": "第三步"}],
        )
        first = await task_service.set_step_result(
            conversation_id=conversation.metadata["id"],
            step=1,
            status="completed",
            evidence_summary="branch one",
            expected_generation=task.generation_id,
            expected_revision=task.revision,
        )
        second = await task_service.set_step_result(
            conversation_id=conversation.metadata["id"],
            step=2,
            status="completed",
            evidence_summary="sibling branch",
            expected_generation=task.generation_id,
            expected_revision=first.task.revision,
        )
        turn_context = manager._start_task_turn_context(conversation)
        messages = manager._build_prompt_messages(
            conversation,
            [],
            task_turn_context=turn_context,
        )
        run_context = {
            "task_generation_id": second.task.generation_id,
            "task_revision": second.task.revision,
        }
        final = await task_service.set_step_result(
            conversation_id=conversation.metadata["id"],
            step=3,
            status="completed",
            evidence_summary="current branch",
            expected_generation=task.generation_id,
            expected_revision=second.task.revision,
        )

        manager._refresh_task_turn_context(
            run_context=run_context,
            turn_context=turn_context,
            conversation_id=conversation.metadata["id"],
            tool_call={
                "function": {
                    "name": "shell",
                    "arguments": json.dumps({"command": "echo 3", "step": 3}),
                }
            },
            tool_message=Message({
                "role": Role.TOOL,
                "content": json.dumps({
                    "run_id": "run-step-3",
                    "status": "completed",
                    "task_outcome": {
                        "kind": "run_finished",
                        "task_status": "completed",
                        "step": 3,
                        "step_status": "completed",
                        "run_status": "completed",
                        "task_snapshot": final.task_snapshot.public_dict(),
                    },
                }),
                "tool_call_id": "call-step-3",
            }),
        )
        runtime = runtime_prompt_context(
            "main",
            conversation,
            task_turn_context=turn_context,
        )
        manager._replace_main_runtime_context_message(messages, runtime)
        runtime_messages = [
            message
            for message in messages
            if (message.get("metadata") or {}).get("runtime_context") == "main"
        ]

        self.assertIn("2. [completed] 第二步", runtime.content)
        self.assertIn("step 3 -> completed", runtime.content)
        self.assertIn("task -> completed", runtime.content)
        self.assertIn("sibling branches", runtime.content)
        self.assertEqual(len(runtime_messages), 1)
        self.assertEqual(runtime_messages[0]["content"], runtime.content)
        self.assertIsNone(run_context["task_generation_id"])
        self.assertIsNone(run_context["task_revision"])

    async def test_chat_tool_loop_reprojects_authoritative_task_state_before_final_round(self):
        task_service = ActiveTaskService()

        class TwoRoundProvider:
            def __init__(self):
                self.calls = []

            async def generate_response_stream(self, **kwargs):
                self.calls.append(list(kwargs["messages"]))
                if len(self.calls) == 1:
                    yield {
                        "status": StreamStatus.COMPLETE,
                        "content": "",
                        "event_type": "tool_calls_committed",
                        "tool_calls": [{
                            "id": "call-step-3",
                            "type": "function",
                            "function": {
                                "name": "shell",
                                "arguments": json.dumps({"command": "echo 3", "step": 3}),
                            },
                        }],
                        "tokens_used": 0,
                        "metadata": {"finish_reason": "tool_calls"},
                    }
                    return
                yield {"status": StreamStatus.CONTENT, "content": "全部完成", "tokens_used": 1}
                yield {
                    "status": StreamStatus.COMPLETE,
                    "content": "",
                    "tokens_used": 1,
                    "metadata": {"finish_reason": "stop"},
                }

        class ModelManager:
            def __init__(self, provider):
                self.provider = provider
                self.model_list = {"fake": ["model"]}

            def get_route(self, provider_id, model_id):
                return ModelRoute(
                    route_id=f"{provider_id}:{model_id}:chat",
                    provider_id=provider_id,
                    model_id=model_id,
                    protocol="openai_chat_completions",
                    endpoint="/chat/completions",
                    capabilities={"context_length": 1_000_000},
                    reasoning_profile={
                        "name": "generic_chat",
                        "carrier": "none",
                        "history_policy": "drop",
                        "strict": False,
                        "controls": {},
                    },
                )

            def get_model(self, provider_id, model_id, is_async=False):
                return self.provider

            def get_model_info(self, provider_id, model_id):
                return {}

            def get_model_metadata(self, provider_id, model_id):
                return self.get_route(provider_id, model_id)["capabilities"]

        class ToolManager:
            def get_openai_tools(self):
                return [{
                    "type": "function",
                    "function": {
                        "name": "shell",
                        "parameters": {"type": "object", "properties": {"step": {"type": "integer"}}},
                    },
                }]

            async def execute_tool(self, name, arguments, **kwargs):
                current = await task_service.get_active_task(conversation.metadata["id"])
                final = await task_service.set_step_result(
                    conversation_id=conversation.metadata["id"],
                    step=3,
                    status="completed",
                    evidence_summary="current branch",
                    expected_generation=current.generation_id,
                    expected_revision=current.revision,
                )
                return json.dumps({
                    "run_id": "run-step-3",
                    "status": "completed",
                    "task_outcome": {
                        "kind": "run_finished",
                        "task_status": "completed",
                        "step": 3,
                        "step_status": "completed",
                        "run_status": "completed",
                        "task_snapshot": final.task_snapshot.public_dict(),
                    },
                })

        provider = TwoRoundProvider()
        tool_manager = ToolManager()
        manager = ChatManager(
            model_manager=ModelManager(provider),
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
            tool_manager=tool_manager,
            task_service=task_service,
        )
        conversation = manager.create_conversation("title")
        task = await task_service.create_task(
            conversation_id=conversation.metadata["id"],
            title="三步任务",
            steps=[{"title": "第一步"}, {"title": "第二步"}, {"title": "第三步"}],
        )
        first = await task_service.set_step_result(
            conversation_id=conversation.metadata["id"],
            step=1,
            status="completed",
            evidence_summary="ancestor branch",
            expected_generation=task.generation_id,
            expected_revision=task.revision,
        )
        await task_service.set_step_result(
            conversation_id=conversation.metadata["id"],
            step=2,
            status="completed",
            evidence_summary="sibling branch",
            expected_generation=task.generation_id,
            expected_revision=first.task.revision,
        )

        chunks = [
            chunk
            async for chunk in manager.send_message_stream(
                conversation.metadata["id"],
                "现在执行第三步",
                model_id="model",
                provider_id="fake",
                parent_node_id=conversation.current_node_id,
            )
        ]

        self.assertEqual(chunks[-1]["status"], StreamStatus.COMPLETE)
        self.assertEqual(len(provider.calls), 2)
        first_runtime = next(
            message["content"]
            for message in provider.calls[0]
            if (message.get("metadata") or {}).get("runtime_context") == "main"
        )
        final_runtime = next(
            message["content"]
            for message in provider.calls[1]
            if (message.get("metadata") or {}).get("runtime_context") == "main"
        )
        self.assertIn("2. [completed] 第二步", first_runtime)
        self.assertIn("3. [pending] 第三步", first_runtime)
        self.assertIn("2. [completed] 第二步", final_runtime)
        self.assertIn("step 3 -> completed", final_runtime)
        self.assertIn("task -> completed", final_runtime)

    async def test_direct_final_step_produces_terminal_turn_outcome_without_a_run(self):
        task_service = ActiveTaskService()
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
            task_service=task_service,
        )
        conversation = manager.create_conversation("title")
        task = await task_service.create_task(
            conversation_id=conversation.metadata["id"],
            title="直接任务",
            steps=[{"title": "完成"}],
        )
        turn_context = manager._start_task_turn_context(conversation)
        run_context = {
            "task_generation_id": task.generation_id,
            "task_revision": task.revision,
        }
        result = await task_service.set_step_result(
            conversation_id=conversation.metadata["id"],
            step=1,
            status="completed",
            evidence_summary="direct work",
            expected_generation=task.generation_id,
            expected_revision=task.revision,
        )

        manager._refresh_task_turn_context(
            run_context=run_context,
            turn_context=turn_context,
            conversation_id=conversation.metadata["id"],
            tool_call={
                "function": {
                    "name": "set_task_step",
                    "arguments": json.dumps({"step": 1, "status": "completed"}),
                }
            },
            tool_message=Message({
                "role": Role.TOOL,
                "content": json.dumps(result.public_dict()),
                "tool_call_id": "call-direct-step",
            }),
        )
        runtime = runtime_prompt_context(
            "main",
            conversation,
            task_turn_context=turn_context,
        )

        self.assertIn("step 1 -> completed", runtime.content)
        self.assertIn("task -> completed", runtime.content)
        self.assertIsNone(run_context["task_generation_id"])

    @patch("backend.core.chat.tool_result_format.tool_result_preview_chars", return_value=1)
    async def test_persisted_task_tool_results_use_raw_payload_for_runtime_outcomes(self, _preview_chars):
        task_service = ActiveTaskService()
        class FakeChatRepository:
            persistence = None
            calls = []

            def ensure_conversation(self, *args, **kwargs):
                return None

            def ensure_node(self, *args, **kwargs):
                return None

            def save(self, conversation):
                return None

            def tool_call_exists(self, conversation_id, tool_call_id, *, run_id=None):
                return any(call.get("tool_call_id") == tool_call_id for call in self.calls)

            def add_tool_call(self, *args, **kwargs):
                self.calls.append(kwargs)
                return kwargs.get("tool_call_id")

            def add_tool_result(self, *args, **kwargs):
                return "result-persisted-step"

        with tempfile.TemporaryDirectory():
            manager = ChatManager(
                model_manager=None,
                storage=self.FakeStorage(),
                prompts=self.FakePromptStorage(),
                task_service=task_service,
                chat_repository=FakeChatRepository(),
            )
            conversation = manager.create_conversation("title")
            conversation_id = conversation.metadata["id"]
            task = await task_service.create_task(
                conversation_id=conversation_id,
                title="持久化工具结果任务",
                steps=[{"title": "完成"}],
            )
            turn_context = manager._start_task_turn_context(conversation)
            result = await task_service.set_step_result(
                conversation_id=conversation_id,
                step=1,
                status="completed",
                evidence_summary="direct work",
                expected_generation=task.generation_id,
                expected_revision=task.revision,
            )
            visible_message = manager._model_visible_tool_message(
                Message({
                    "role": Role.TOOL,
                    "content": json.dumps(result.public_dict()),
                    "tool_call_id": "call-persisted-step",
                }),
                name="set_task_step",
                conversation_id=conversation_id,
                node_id=conversation.current_node_id,
                tool_call_id="call-persisted-step",
            )

            manager._refresh_task_turn_context(
                run_context={
                    "task_generation_id": task.generation_id,
                    "task_revision": task.revision,
                },
                turn_context=turn_context,
                conversation_id=conversation_id,
                tool_call={
                    "function": {
                        "name": "set_task_step",
                        "arguments": json.dumps({"step": 1, "status": "completed"}),
                    }
                },
                tool_message=visible_message,
            )
            completed_runtime = runtime_prompt_context(
                "main",
                conversation,
                task_turn_context=turn_context,
            )

            self.assertNotEqual(visible_message["content"], visible_message["raw_content"])
            self.assertIn("task -> completed", completed_runtime.content)
            self.assertIn("Authoritative Task State After Outcome", completed_runtime.content)
            self.assertIn("1. [completed] 完成", completed_runtime.content)

            cancel_task = await task_service.create_task(
                conversation_id=conversation_id,
                title="取消任务",
                steps=[{"title": "等待"}],
            )
            cancel_context = manager._start_task_turn_context(conversation)
            cancelled = await task_service.cancel_task(
                conversation_id=conversation_id,
                reason="用户取消",
                expected_generation=cancel_task.generation_id,
                expected_revision=cancel_task.revision,
            )
            cancel_message = manager._model_visible_tool_message(
                Message({
                    "role": Role.TOOL,
                    "content": json.dumps({
                        "cancelled": cancelled,
                        "task": None,
                        "task_outcome": {
                            "kind": "task_cancelled",
                            "task_status": "cancelled",
                        },
                    }),
                    "tool_call_id": "call-persisted-cancel",
                }),
                name="cancel_task",
                conversation_id=conversation_id,
                node_id=conversation.current_node_id,
                tool_call_id="call-persisted-cancel",
            )

            manager._refresh_task_turn_context(
                run_context={
                    "task_generation_id": cancel_task.generation_id,
                    "task_revision": cancel_task.revision,
                },
                turn_context=cancel_context,
                conversation_id=conversation_id,
                tool_call={
                    "function": {
                        "name": "cancel_task",
                        "arguments": json.dumps({"reason": "用户取消"}),
                    }
                },
                tool_message=cancel_message,
            )
            cancelled_runtime = runtime_prompt_context(
                "main",
                conversation,
                task_turn_context=cancel_context,
            )

            self.assertNotEqual(cancel_message["content"], cancel_message["raw_content"])
            self.assertIn("task -> cancelled", cancelled_runtime.content)

    def test_background_launch_does_not_consume_fast_terminal_run_outcome(self):
        class CompletedRunManager:
            def get_run(self, run_id):
                return {
                    "run_id": run_id,
                    "metadata": {
                        "task_outcome": {
                            "kind": "run_finished",
                            "task_status": "completed",
                            "step": 1,
                            "step_status": "completed",
                            "run_status": "completed",
                        }
                    },
                }

        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
            task_service=ActiveTaskService(),
        )
        manager.run_manager = CompletedRunManager()

        outcome = manager._task_outcome_from_tool_execution(
            {
                "function": {
                    "name": "shell",
                    "arguments": json.dumps({"command": "echo 1", "step": 1}),
                }
            },
            Message({
                "role": Role.TOOL,
                "content": json.dumps({
                    "status": "running",
                    "run_id": "run-fast",
                    "command_run_id": "run-fast",
                    "result_observed": False,
                }),
                "tool_call_id": "call-fast",
            }),
        )

        self.assertIsNone(outcome)

    def test_task_outcome_parser_uses_only_top_level_tool_result_contract(self):
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
            task_service=ActiveTaskService(),
        )

        outcome = manager._task_outcome_from_tool_execution(
            {
                "function": {
                    "name": "shell",
                    "arguments": json.dumps({"command": "echo 1", "step": 1}),
                }
            },
            Message({
                "role": Role.TOOL,
                "content": json.dumps({
                    "run_id": "run-nested",
                    "status": "completed",
                    "metadata": {
                        "task_outcome": {
                            "kind": "run_finished",
                            "task_status": "completed",
                            "step": 1,
                        },
                    },
                }),
                "tool_call_id": "call-nested",
            }),
        )

        self.assertIsNone(outcome)

    async def test_turn_start_task_snapshot_survives_task_replacement_in_same_turn(self):
        task_service = ActiveTaskService()
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
            task_service=task_service,
        )
        conversation = manager.create_conversation("title")
        conversation_id = conversation.metadata["id"]
        first_task = await task_service.create_task(
            conversation_id=conversation_id,
            title="任务 A",
            steps=[{"title": "完成 A"}],
        )
        turn_context = manager._start_task_turn_context(conversation)
        result = await task_service.set_step_result(
            conversation_id=conversation_id,
            step=1,
            status="completed",
            evidence_summary="A complete",
            expected_generation=first_task.generation_id,
            expected_revision=first_task.revision,
        )
        manager._refresh_task_turn_context(
            run_context={
                "task_generation_id": first_task.generation_id,
                "task_revision": first_task.revision,
            },
            turn_context=turn_context,
            conversation_id=conversation_id,
            tool_call={
                "function": {
                    "name": "set_task_step",
                    "arguments": json.dumps({"step": 1, "status": "completed"}),
                }
            },
            tool_message=Message({
                "role": Role.TOOL,
                "content": json.dumps(result.public_dict()),
                "tool_call_id": "call-task-a",
            }),
        )
        second_task = await task_service.create_task(
            conversation_id=conversation_id,
            title="任务 B",
            steps=[{"title": "开始 B"}],
        )

        turn_context.refresh(second_task)
        runtime = runtime_prompt_context(
            "main",
            conversation,
            task_turn_context=turn_context,
        )

        self.assertEqual(turn_context.baseline_task.title, "任务 A")
        self.assertEqual(turn_context.current_task.title, "任务 B")
        self.assertIn("任务 A", runtime.content)
        self.assertIn("step 1 -> completed", runtime.content)
        self.assertIn("任务 B", runtime.content)

    def test_terminal_outcome_snapshot_keeps_all_conversation_wide_step_facts(self):
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
            task_service=ActiveTaskService(),
        )
        outcome = TaskOutcome.from_dict({
            "kind": "run_finished",
            "task_status": "completed",
            "step": 3,
            "step_status": "completed",
            "run_status": "completed",
            "task_snapshot": {
                "title": "三步任务",
                "detail": "",
                "steps": [
                    {"position": 1, "title": "第一步", "status": "completed"},
                    {"position": 2, "title": "第二步", "status": "completed"},
                    {"position": 3, "title": "第三步", "status": "completed"},
                ],
            },
        })
        context = TaskTurnContext.start(TaskContextMode.ATTACHED, None)
        context.refresh(None, outcome)

        prompt = "\n".join(format_task_turn_context_for_prompt(context))

        self.assertIn("Authoritative Task State After Outcome", prompt)
        self.assertIn("2. [completed] 第二步", prompt)
        self.assertIn("never relabel a completed step as skipped or unexecuted", prompt)

    async def test_terminal_outcome_snapshot_supersedes_same_task_turn_start_copy(self):
        task_service = ActiveTaskService()
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
            task_service=task_service,
        )
        conversation = manager.create_conversation("title")
        conversation_id = conversation.metadata["id"]
        task = await task_service.create_task(
            conversation_id=conversation_id,
            title="三步任务",
            steps=[{"title": "第一步"}, {"title": "第二步"}, {"title": "第三步"}],
        )
        first = await task_service.set_step_result(
            conversation_id=conversation_id,
            step=1,
            status="completed",
            evidence_summary="one",
            expected_generation=task.generation_id,
            expected_revision=task.revision,
        )
        second = await task_service.set_step_result(
            conversation_id=conversation_id,
            step=2,
            status="completed",
            evidence_summary="two",
            expected_generation=task.generation_id,
            expected_revision=first.task.revision,
        )
        context = TaskTurnContext.start(TaskContextMode.ATTACHED, second.task)
        final = await task_service.set_step_result(
            conversation_id=conversation_id,
            step=3,
            status="completed",
            evidence_summary="three",
            expected_generation=task.generation_id,
            expected_revision=second.task.revision,
        )
        context.refresh(None, TaskOutcome.from_dict({
            "kind": "step_updated",
            "task_status": "completed",
            "step": 3,
            "step_status": "completed",
            "task_snapshot": final.task_snapshot.public_dict(),
        }))

        prompt = "\n".join(format_task_turn_context_for_prompt(context))

        self.assertNotIn("Authoritative Task Snapshot At Turn Start", prompt)
        self.assertEqual(prompt.count("2. [completed] 第二步"), 1)

    def test_attached_runtime_context_without_task_still_explains_step_ownership(self):
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
            task_service=ActiveTaskService(),
        )
        conversation = manager.create_conversation("title")

        messages = manager._build_prompt_messages(conversation, [])
        runtime_prompt = _system_text(messages)

        self.assertIn("there is no active conversation task", runtime_prompt)
        self.assertNotIn("pass `step`", runtime_prompt)
        self.assertNotIn("Task rules:", runtime_prompt)

    async def test_task_tool_schema_tracks_current_active_task(self):
        task_service = ActiveTaskService()
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
            task_service=task_service,
        )
        conversation = manager.create_conversation("title")
        tools = [
            {"type": "function", "function": {"name": "create_task", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "set_task_step", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "cancel_task", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "shell", "parameters": {"type": "object", "properties": {"step": {"type": "integer"}, "command": {"type": "string"}}}}},
        ]

        without_task = manager._filter_tools_for_runtime(
            tools,
            multi_agent_mode="proactive",
            permission_mode="default",
            task_turn_context=manager._start_task_turn_context(conversation),
        )

        self.assertEqual(
            [tool["function"]["name"] for tool in without_task],
            ["create_task", "shell"],
        )
        self.assertNotIn(
            "step",
            without_task[-1]["function"]["parameters"]["properties"],
        )

        await task_service.create_task(
            conversation_id=conversation.metadata["id"],
            title="检查实现",
            steps=[{"title": "执行命令"}],
            created_by_run_id="run-1",
        )
        with_task = manager._filter_tools_for_runtime(
            tools,
            multi_agent_mode="proactive",
            permission_mode="default",
            task_turn_context=manager._start_task_turn_context(conversation),
        )

        self.assertEqual(
            [tool["function"]["name"] for tool in with_task],
            ["set_task_step", "cancel_task", "shell"],
        )
        self.assertIn(
            "step",
            with_task[-1]["function"]["parameters"]["properties"],
        )

    async def test_detached_runtime_context_omits_task_and_task_capabilities(self):
        task_service = ActiveTaskService()
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
            task_service=task_service,
        )
        conversation = manager.create_conversation("title")
        await task_service.create_task(
            conversation_id=conversation.metadata["id"],
            title="检查实现",
            steps=[{"title": "检查"}],
            created_by_run_id="run-1",
        )
        conversation.nodes[conversation.current_node_id]["task_context_mode"] = "detached"

        messages = manager._build_prompt_messages(conversation, [])
        tools = [
            {"type": "function", "function": {"name": "create_task", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "set_task_step", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "shell", "parameters": {"type": "object", "properties": {"step": {"type": "integer"}, "command": {"type": "string"}}}}},
        ]
        filtered = manager._filter_tools_for_runtime(
            tools,
            multi_agent_mode="proactive",
            permission_mode="default",
            task_turn_context=TaskTurnContext.start("detached", None),
        )

        runtime_prompt = _system_text(messages)
        self.assertNotIn("Active Conversation Task", runtime_prompt)
        self.assertNotIn("Task rules:", runtime_prompt)
        self.assertNotIn("pass `step`", runtime_prompt)
        self.assertEqual([tool["function"]["name"] for tool in filtered], ["shell"])
        self.assertNotIn("step", filtered[0]["function"]["parameters"]["properties"])

    def test_explicit_subagent_request_builds_multi_agent_runtime_context(self):
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
        )
        conversation = manager.create_conversation("title")
        _add_canonical_user_message(manager, conversation, "请开 subagent 检查这个问题")

        messages = manager._build_prompt_messages(conversation, [])

        runtime_prompt = _system_text(messages)
        self.assertIn("`agent` with the appropriate action", runtime_prompt)
        self.assertIn("action `wait`", runtime_prompt)
        self.assertIn("Do not replace an explicit subagent request", runtime_prompt)
        self.assertNotIn("start_subagent", runtime_prompt)

    def test_create_conversation_persists_initial_multi_agent_mode(self):
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
        )

        conversation = manager.create_conversation("title", multi_agent_mode="proactive")

        self.assertEqual(conversation.metadata["multi_agent_mode"], "proactive")
        messages = manager._build_prompt_messages(conversation, [])
        self.assertIn("You may proactively delegate", _system_text(messages))

    def test_clarification_turn_inherits_explicit_subagent_request(self):
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
        )
        conversation = manager.create_conversation("title")
        _append_canonical_turn(manager, conversation, "开 subagent 计算几个积分")
        _append_canonical_turn(manager, conversation, "计算几个随机的积分")

        messages = manager._build_prompt_messages(conversation, [])
        inherited_text = manager._multi_agent_intent_text(conversation, "计算几个随机的积分")
        mode = manager._resolve_multi_agent_mode(inherited_text, conversation.metadata)
        tools = manager._filter_agent_tools_for_mode(
            [
                {"type": "function", "function": {"name": "agent"}},
                {"type": "function", "function": {"name": "shell"}},
            ],
            mode,
        )

        self.assertIn("`agent` with the appropriate action", _system_text(messages))
        self.assertEqual(mode, "explicit_request_only")
        self.assertEqual([tool["function"]["name"] for tool in tools], ["agent", "shell"])

    def test_explicit_workflow_request_exposes_real_workflow_tool(self):
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
        )
        conversation = manager.create_conversation("title")

        mode = manager._resolve_multi_agent_mode("启动一个3层workflow", conversation.metadata)
        tools = manager._filter_agent_tools_for_mode(
            [
                {"type": "function", "function": {"name": "agent"}},
                {"type": "function", "function": {"name": "shell"}},
            ],
            mode,
        )

        self.assertEqual(mode, "explicit_request_only")
        self.assertEqual([tool["function"]["name"] for tool in tools], ["agent", "shell"])

    def test_no_multi_agent_request_hides_workflow_tool(self):
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
        )
        conversation = manager.create_conversation("title")

        mode = manager._resolve_multi_agent_mode("普通问题", conversation.metadata)
        tools = manager._filter_agent_tools_for_mode(
            [
                {"type": "function", "function": {"name": "agent"}},
                {"type": "function", "function": {"name": "shell"}},
            ],
            mode,
        )

        self.assertEqual(mode, "none")
        self.assertEqual([tool["function"]["name"] for tool in tools], ["shell"])

    def test_short_confirmation_turn_inherits_explicit_subagent_request(self):
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
        )
        conversation = manager.create_conversation("title")
        _append_canonical_turn(manager, conversation, "请用 subagent 检查这个实现", "可以，具体检查什么？")
        _append_canonical_turn(manager, conversation, "继续")

        inherited_text = manager._multi_agent_intent_text(conversation, "继续")
        mode = manager._resolve_multi_agent_mode(inherited_text, conversation.metadata)
        tools = manager._filter_agent_tools_for_mode(
            [
                {"type": "function", "function": {"name": "agent"}},
                {"type": "function", "function": {"name": "shell"}},
            ],
            mode,
        )

        self.assertEqual(mode, "explicit_request_only")
        self.assertEqual([tool["function"]["name"] for tool in tools], ["agent", "shell"])

    async def test_conversation_multi_agent_mode_can_be_set_to_proactive(self):
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
        )
        conversation = manager.create_conversation("title")

        ok = await manager.update_conversation_multi_agent_mode(
            conversation.metadata["id"],
            "proactive",
        )
        loaded = manager.get_conversation(conversation.metadata["id"])

        self.assertTrue(ok)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.metadata["multi_agent_mode"], "proactive")
        messages = manager._build_prompt_messages(loaded, [])
        self.assertIn("You may proactively delegate", _system_text(messages))
        tools = manager._filter_agent_tools_for_mode(
            [
                {"type": "function", "function": {"name": "agent"}},
                {"type": "function", "function": {"name": "shell"}},
            ],
            manager._resolve_multi_agent_mode("普通问题", loaded.metadata),
        )
        self.assertEqual([tool["function"]["name"] for tool in tools], ["agent", "shell"])

    async def test_btw_builds_side_question_runtime_context(self):
        manager = ChatManager(
            model_manager=None,
            storage=self.FakeStorage(),
            prompts=self.FakePromptStorage(),
        )
        conversation = manager.create_conversation("title")
        provider = self.CapturingProvider()

        async for _ in manager._send_side_question_stream(
            conversation=conversation,
            content="summarize this",
            provider=provider,
            model_route=ModelRoute(
                route_id="fake:model:openai_chat_completions",
                provider_id="fake",
                model_id="model",
                protocol="openai_chat_completions",
                endpoint="/chat/completions",
                capabilities={},
                reasoning_profile={
                    "name": "generic_chat",
                    "carrier": "none",
                    "history_policy": "drop",
                    "strict": False,
                    "controls": {},
                },
            ),
            target_model="model",
            eff_effort=None,
            eff_thinking=None,
            run_id="run-1",
            node_id="side-node",
        ):
            pass

        self.assertIsNotNone(provider.messages)
        self.assertIn("# ChatTree Core Prompt", provider.messages[0]["content"])
        self.assertIn("Runtime mode: side question (/btw)", _system_text(provider.messages))
        self.assertEqual(provider.messages[-1]["content"], "summarize this")


class SlashPromptPolicyTests(unittest.TestCase):
    def test_btw_command_is_registered_as_side_question(self):
        commands = SlashCommandRegistry.builtins()
        command = commands.get("btw")
        self.assertIsNotNone(command)
        self.assertEqual(command.dispatch_kind.value, "side_question")
        self.assertEqual(command.tool_policy.value, "disabled")
        self.assertEqual(command.persistence_policy.value, "side_run")
        self.assertEqual(command.run_kind, "side_question")
        self.assertFalse(command.blocks_main_thread)

    def test_btw_dispatches_side_question_prompt(self):
        result = SlashCommandDispatcher().dispatch("/btw summarize context")
        self.assertEqual(result.kind.value, "side_question")
        self.assertEqual(result.run_kind, "side_question")
        self.assertIn("summarize context", result.model_input)
        self.assertTrue(result.disable_tools)

    def test_status_dispatches_direct_response_without_prompt(self):
        result = SlashCommandDispatcher().dispatch("/status")
        self.assertEqual(result.kind.value, "direct_response")
        self.assertEqual(result.run_kind, "direct_response")
        self.assertIsNone(result.model_input)
        self.assertTrue(result.disable_tools)


class SlashTemplateTests(unittest.TestCase):
    def test_init_uses_template_prompt(self):
        result = SlashCommandDispatcher().dispatch("/init")
        self.assertIn("AGENTS.md", result.model_input)
        self.assertIn("ChatTree", result.model_input)
        self.assertGreaterEqual(len(result.model_input), 8000)

    def test_review_uses_template_prompt_with_target(self):
        result = SlashCommandDispatcher().dispatch("/review current branch")
        self.assertIn("current branch", result.model_input)
        self.assertIn("findings", result.model_input.lower())
        self.assertGreaterEqual(len(result.model_input), 3000)
        self.assertNotIn("{{REVIEW_TARGET}}", result.model_input)
        self.assertNotIn("${", result.model_input)


class StreamChunkRoutingTests(unittest.TestCase):
    def test_start_chunk_binds_assistant_message_without_copying_stream_context(self):
        payload = messages_route.build_run_event_data({
            "status": StreamStatus.START,
            "assistant_message_id": "assistant-1",
            "node_id": "node-1",
            "conversation_id": "conversation-1",
        }, RunManager())

        self.assertEqual(payload, {
            "event_type": "assistant_message_bound",
            "assistant_message_id": "assistant-1",
        })

    def test_chunk_preserves_permission_mode_change(self):
        chunk = {
            "status": StreamStatus.CONTENT,
            "content": "",
            "node_id": "node-plan",
            "run_id": "run-plan",
            "conversation_id": "conversation-1",
            "event_type": "permission_mode_changed",
            "tool_permission_mode": "modify_only",
            "tokens_used": 0,
        }

        payload = messages_route.build_run_event_data(chunk, RunManager())

        self.assertEqual(payload["event_type"], "permission_mode_changed")
        self.assertEqual(payload["permission_mode"], "modify_only")
        self.assertNotIn("tool_permission_mode", payload)


class SlashRuntimeDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def _collect_events(self, generator):
        events = []
        async for event in generator:
            events.append(event)
        return events

    async def test_fork_slash_starts_subagent_run_without_chat_run(self):
        class FakeChatManager:
            def __init__(self):
                self.anchor_kwargs = None

            async def create_visible_user_anchor_node(self, **kwargs):
                self.anchor_kwargs = kwargs
                return "slash-node-1"

            async def send_message_stream(self, **kwargs):
                raise AssertionError("chat stream should not be used for /fork")

        class FakeSubagentExecutor:
            def __init__(self):
                self.kwargs = None
                self.anchor_node_id = None

            async def start_idempotent(self, **kwargs):
                self.kwargs = kwargs
                run = RunRecord(
                    run_id="subagent-1",
                    conversation_id="conversation-1",
                    kind=RunKind.SUBAGENT,
                    status=RunStatus.RUNNING,
                )
                self.anchor_node_id = await kwargs["winner_anchor_factory"](run)
                return RunStartResult(run=run, created=True)

        subagent = FakeSubagentExecutor()
        chat = FakeChatManager()
        response = await messages_route.start_message_run(
            conversation_id="conversation-1",
            body=SendMessageRequest(
                content="/fork inspect prompts",
                parent_node_id="node-1",
                tool_permission_mode="modify_only",
            ),
            http_request=_run_start_request(),
            idempotency_key="fork-slash-test",
            chat_manager=chat,
            run_manager=RunManager(),
            coordinator=object(),
            subagent_executor=subagent,
            workflow_manager=object(),
        )
        self.assertEqual(chat.anchor_kwargs["content"], "/fork inspect prompts")
        self.assertEqual(chat.anchor_kwargs["parent_node_id"], "node-1")
        self.assertEqual(chat.anchor_kwargs["tool_permission_mode"], "modify_only")
        self.assertEqual(subagent.kwargs["agent_name"], "implementer")
        self.assertEqual(subagent.kwargs["input_data"], "inspect prompts")
        self.assertEqual(subagent.kwargs["parent_node_id"], "node-1")
        self.assertEqual(subagent.anchor_node_id, "slash-node-1")
        self.assertEqual(subagent.kwargs["permission_mode"], "modify_only")
        self.assertEqual(response.status_code, 202)

    async def test_workflow_slash_starts_workflow_run_without_chat_run(self):
        class FakeChatManager:
            def __init__(self):
                self.anchor_kwargs = None

            async def create_visible_user_anchor_node(self, **kwargs):
                self.anchor_kwargs = kwargs
                return "slash-node-1"

            async def send_message_stream(self, **kwargs):
                raise AssertionError("chat stream should not be used for /workflow")

        class FakeWorkflowManager:
            def __init__(self):
                self.kwargs = None
                self.anchor_node_id = None

            async def start_idempotent(self, **kwargs):
                self.kwargs = kwargs
                run = RunRecord(
                    run_id="workflow-1",
                    conversation_id="conversation-1",
                    kind=RunKind.WORKFLOW,
                    status=RunStatus.RUNNING,
                )
                self.anchor_node_id = await kwargs["winner_anchor_factory"](run)
                return RunStartResult(run=run, created=True)

        workflow = FakeWorkflowManager()
        chat = FakeChatManager()
        response = await messages_route.start_message_run(
            conversation_id="conversation-1",
            body=SendMessageRequest(
                content="/workflow return 1",
                parent_node_id="node-1",
                tool_permission_mode="ask_always",
            ),
            http_request=_run_start_request(),
            idempotency_key="workflow-slash-test",
            chat_manager=chat,
            run_manager=RunManager(),
            coordinator=object(),
            subagent_executor=object(),
            workflow_manager=workflow,
        )
        self.assertEqual(chat.anchor_kwargs["content"], "/workflow return 1")
        self.assertEqual(chat.anchor_kwargs["parent_node_id"], "node-1")
        self.assertEqual(workflow.kwargs["script"], "return 1")
        self.assertEqual(workflow.kwargs["parent_node_id"], "node-1")
        self.assertEqual(workflow.anchor_node_id, "slash-node-1")
        self.assertEqual(workflow.kwargs["permission_mode"], "ask_always")
        self.assertEqual(response.status_code, 202)

    async def test_btw_slash_runs_as_side_question_chat_run(self):
        class FakeChatManager:
            def __init__(self):
                self.kwargs = None

            async def send_message_stream(self, **kwargs):
                self.kwargs = kwargs
                yield {
                    "status": "content",
                    "event_type": "message_committed",
                    "payload": {
                        "message_id": "side-answer",
                        "role": "assistant",
                        "content": "side answer",
                        "audience": "both",
                        "created_at": 1.0,
                        "round_index": 0,
                    },
                    "node_id": None,
                    "target_node_id": None,
                    "run_id": kwargs["run_id"],
                }
                yield {
                    "status": "complete",
                    "content": "",
                    "node_id": None,
                    "target_node_id": None,
                    "run_id": kwargs["run_id"],
                }

        chat = FakeChatManager()
        run_manager = RunManager()
        events = await _produce_message_events(
            SendMessageRequest(content="/btw summarize context", parent_node_id="node-1"),
            chat,
            run_manager,
        )
        runs = run_manager.list_runs("conversation-1")
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["kind"], "side_question")
        self.assertIsNone(runs[0]["target_node_id"])
        self.assertIn("summarize context", chat.kwargs["content"])
        self.assertEqual(chat.kwargs["parent_node_id"], "node-1")
        self.assertTrue(any('"type": "transcript_patch"' in event for event in events))
        self.assertTrue(events[-1].strip().endswith("[DONE]"))

    async def test_status_slash_runs_as_direct_response_without_chat_stream(self):
        class FakeChatManager:
            async def send_message_stream(self, **kwargs):
                raise AssertionError("chat stream should not be used for /status")

        run_manager = RunManager()
        events = await _produce_message_events(
            SendMessageRequest(content="/status", parent_node_id="node-1"),
            FakeChatManager(),
            run_manager,
        )
        runs = run_manager.list_runs("conversation-1")
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["kind"], "direct_response")
        self.assertIsNone(runs[0]["target_node_id"])
        self.assertTrue(any('"type": "transcript_patch"' in event for event in events))
        self.assertTrue(events[-1].strip().endswith("[DONE]"))


class RunLifecycleContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_child_run_started_uses_control_event_not_transcript_patch(self):
        run_manager = RunManager()
        parent = await run_manager.create_run(
            conversation_id="conversation-1",
            kind=RunKind.CHAT,
            target_node_id="assistant-node-1",
            summary="parent",
            metadata=_chat_metadata(),
        )

        async def collect_parent_stream():
            return [
                event
                async for event in runs_route._subscribe_sse(
                    run_manager,
                    _TestTranscriptAssembler(),
                    parent.run_id,
                )
            ]

        stream_task = asyncio.create_task(collect_parent_stream())
        await asyncio.sleep(0)
        child = await run_manager.create_run(
            conversation_id="conversation-1",
            kind=RunKind.SUBAGENT,
            anchor_node_id="assistant-node-1",
            created_by_run_id=parent.run_id,
            summary="reviewer: inspect",
            metadata=_subagent_metadata("reviewer", "inspect"),
        )
        await _append_final_assistant(run_manager, parent.run_id)
        await run_manager.finish_run(parent.run_id, RunStatus.COMPLETED)
        events = await stream_task
        payloads = [
            json.loads(event.removeprefix("data: "))
            for event in events
            if event.startswith("data: {")
        ]
        discoveries = [payload for payload in payloads if payload["type"] == "run_discovered"]

        self.assertEqual(len(discoveries), 1)
        self.assertEqual(discoveries[0]["source_run_id"], parent.run_id)
        self.assertEqual(discoveries[0]["run"]["run_id"], child.run_id)
        self.assertEqual(discoveries[0]["run"]["conversation_id"], "conversation-1")
        self.assertEqual(discoveries[0]["run"]["created_by_run_id"], parent.run_id)
        self.assertTrue(all("started_run" not in payload for payload in payloads))

    async def test_create_child_run_emits_standard_created_by_event(self):
        run_manager = RunManager()
        parent = await run_manager.create_run(
            conversation_id="conversation-1",
            kind=RunKind.CHAT,
            target_node_id="assistant-node-1",
            summary="parent",
            metadata=_chat_metadata(),
        )

        child = await run_manager.create_run(
            conversation_id="conversation-1",
            kind=RunKind.SUBAGENT,
            anchor_node_id="assistant-node-1",
            created_by_run_id=parent.run_id,
            cancellation_parent_run_id=None,
            summary="reviewer: inspect",
            metadata=_subagent_metadata("reviewer", "inspect"),
        )

        parent_events = run_manager.read_records(parent.run_id)
        child_events = [
            payload for payload in parent_events
            if payload.get("record_type") == "child_run_started"
        ]

        self.assertEqual(len(child_events), 1)
        self.assertEqual(child_events[0]["child_run_id"], child.run_id)
        self.assertEqual(child_events[0]["kind"], RunKind.SUBAGENT.value)
        self.assertNotIn("child_run", child_events[0])

class DetachedSlashStopRouteTests(unittest.TestCase):
    class FakeChatManager:
        storage = object()

        def __init__(self):
            self.stopped_nodes: list[str] = []

        async def stop_stream(self, node_id: str):
            self.stopped_nodes.append(node_id)
            return False

    class FakeSubagentExecutor:
        def __init__(self):
            self.stopped_run_id = None
            self.stopped_run_ids: list[str] = []

        async def stop(self, run_id: str):
            self.stopped_run_id = run_id
            self.stopped_run_ids.append(run_id)
            return True

    class FakeWorkflowManager:
        def __init__(self):
            self.stopped_run_id = None
            self.stopped_run_ids: list[str] = []

        async def stop(self, run_id: str):
            self.stopped_run_id = run_id
            self.stopped_run_ids.append(run_id)
            return True

    def _client(self, run_manager, chat_manager, subagent_executor, workflow_manager):
        app = FastAPI()
        app.include_router(messages_route.router)
        app.dependency_overrides[get_run_manager] = lambda: run_manager
        app.dependency_overrides[get_chat_manager] = lambda: chat_manager
        app.dependency_overrides[get_subagent_executor] = lambda: subagent_executor
        app.dependency_overrides[get_workflow_manager] = lambda: workflow_manager
        return TestClient(app)

    def _runs_client(self, run_manager, chat_manager, subagent_executor, workflow_manager):
        app = FastAPI()
        app.include_router(runs_route.router)
        app.dependency_overrides[get_run_manager] = lambda: run_manager
        app.dependency_overrides[get_chat_manager] = lambda: chat_manager
        app.dependency_overrides[get_subagent_executor] = lambda: subagent_executor
        app.dependency_overrides[get_workflow_manager] = lambda: workflow_manager
        return TestClient(app)

    def test_stop_run_stops_child_subagent_by_cancellation_parent(self):
        run_manager = RunManager()
        parent = asyncio.run(run_manager.create_run(
            conversation_id="conversation-1",
            kind=RunKind.CHAT,
            target_node_id="assistant-node-1",
            summary="parent chat",
            metadata=_chat_metadata(),
        ))
        child = asyncio.run(run_manager.create_run(
            conversation_id="conversation-1",
            kind=RunKind.SUBAGENT,
            anchor_node_id="assistant-node-1",
            created_by_run_id=parent.run_id,
            cancellation_parent_run_id=parent.run_id,
            summary="child agent",
            metadata=_subagent_metadata("implementer", "child agent"),
        ))
        chat_manager = self.FakeChatManager()
        subagent_executor = self.FakeSubagentExecutor()
        client = self._runs_client(
            run_manager,
            chat_manager,
            subagent_executor,
            self.FakeWorkflowManager(),
        )

        response = client.post(f"/runs/{parent.run_id}/stop")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(chat_manager.stopped_nodes, ["assistant-node-1"])
        self.assertIn(child.run_id, subagent_executor.stopped_run_ids)
        self.assertEqual(run_manager.get_run(parent.run_id)["status"], "stopping")
        self.assertEqual(run_manager.get_run(child.run_id)["status"], "stopping")

    def test_observe_only_consumes_terminal_auto_background_commands(self):
        run_manager = RunManager()
        client = self._runs_client(
            run_manager,
            self.FakeChatManager(),
            self.FakeSubagentExecutor(),
            self.FakeWorkflowManager(),
        )

        foreground = asyncio.run(run_manager.create_run(
            conversation_id="conversation-1",
            kind=RunKind.COMMAND,
            metadata=_command_metadata(),
        ))
        self.assertEqual(client.post(f"/runs/{foreground.run_id}/observe").status_code, 400)

        running = asyncio.run(run_manager.create_run(
            conversation_id="conversation-1",
            kind=RunKind.COMMAND,
            metadata=_command_metadata(),
        ))
        asyncio.run(run_manager.update_metadata(
            running.run_id, {"shell_auto_backgrounded": True}
        ))
        self.assertEqual(client.post(f"/runs/{running.run_id}/observe").status_code, 409)

        finished = asyncio.run(run_manager.create_run(
            conversation_id="conversation-1",
            kind=RunKind.COMMAND,
            metadata=_command_metadata(),
        ))
        asyncio.run(run_manager.update_metadata(
            finished.run_id, {"shell_auto_backgrounded": True}
        ))

        async def finish_command():
            await run_manager.append_event(finished.run_id, {
                "event_type": "command_started",
                "pid": 1234,
                "started_at": 1.0,
            })
            await run_manager.append_event(finished.run_id, {
                "event_type": "run_result",
                "data": {"exit_code": 0, "duration_seconds": 0.1},
                "created_at": 2.0,
            })
            await run_manager.finish_run(finished.run_id, RunStatus.COMPLETED)

        asyncio.run(finish_command())
        response = client.post(f"/runs/{finished.run_id}/observe")

        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.json()["metadata"].get("result_observed_at"))


class AgentRolePromptTests(unittest.TestCase):
    AGENT_TEMPLATE_ROOT = Path("backend/core/prompts/templates/agents")

    def _load_template_agents(self):
        return {
            agent.name: agent
            for agent in load_agent_roots(
                [self.AGENT_TEMPLATE_ROOT],
                source=CapabilitySource.SYSTEM,
            )
        }

    def test_packaged_agents_are_role_specific_definitions(self):
        agents = self._load_template_agents()
        for name in ["explorer", "planner", "implementer", "reviewer", "verifier", "workflow-worker"]:
            with self.subTest(name=name):
                self.assertIn(name, agents)
                self.assertIn("ChatTree", agents[name].system_prompt)
                self.assertGreaterEqual(len(agents[name].system_prompt), 600)
                self.assertEqual(agents[name].source, CapabilitySource.SYSTEM)
                self.assertEqual(agents[name].tools, ["*"])
                self.assertEqual(agents[name].max_turns, 500)
                self.assertEqual(agents[name].timeout_seconds, 86400)

    def test_workflow_worker_returns_data_not_user_facing_message(self):
        agents = self._load_template_agents()
        prompt = agents["workflow-worker"].system_prompt.lower()
        self.assertIn("return value", prompt)
        self.assertIn("workflow", prompt)
        self.assertEqual(agents["workflow-worker"].metadata["runtime"], "workflow")

    def test_packaged_agent_prompts_only_name_current_code_tools(self):
        agents = self._load_template_agents()
        combined = "\n".join(agent.system_prompt for agent in agents.values())
        for stale_name in [
            "search_files",
            "list_files",
            "read_file",
            "run_command",
            "patch",
            "write",
        ]:
            self.assertNotIn(f"`{stale_name}`", combined)
        implementer = agents["implementer"].system_prompt
        for tool_name in ["glob", "grep", "read", "edit", "shell"]:
            self.assertIn(f"`{tool_name}`", implementer)


class DummyChatManager:
    tool_manager = None

    def canonical_messages_by_node(self, conversation_id, node_ids):
        return {
            "node-1": [
                {"role": Role.USER.value, "content": "父对话问题"},
                {"role": Role.ASSISTANT.value, "content": "父对话回答"},
            ]
        }


class DummyRunManager:
    pass


class RuntimePolicyTests(unittest.TestCase):
    def test_subagent_build_messages_include_fork_policy(self):
        registry = CapabilityRegistry()
        registry.add_agents([
            AgentDefinition(name="workflow-worker", system_prompt="Worker body")
        ])
        executor = SubagentExecutor(
            chat_manager=DummyChatManager(),
            run_manager=DummyRunManager(),
            capability_registry=registry,
        )
        messages = executor._build_messages("workflow-worker", "task", None)
        system_text = "\n\n".join(message["content"] for message in messages if message["role"] == "system")
        self.assertIn("ChatTree", messages[0]["content"])
        self.assertIn("Worker body", messages[0]["content"])
        self.assertIn("Runtime mode: workflow worker", system_text)
        self.assertIn("workflow", system_text.lower())
        self.assertIn("directive", system_text.lower())
        self.assertNotIn("# ChatTree Core Prompt", system_text)

    def test_subagent_build_messages_include_workflow_policy_for_metadata(self):
        registry = CapabilityRegistry()
        registry.add_agents([
            AgentDefinition(
                name="custom-worker",
                system_prompt="Custom worker body",
                metadata={"runtime": "workflow"},
            )
        ])
        executor = SubagentExecutor(
            chat_manager=DummyChatManager(),
            run_manager=DummyRunManager(),
            capability_registry=registry,
        )
        messages = executor._build_messages("custom-worker", "task", None)
        system_text = "\n\n".join(message["content"] for message in messages if message["role"] == "system")
        self.assertIn("Custom worker body", messages[0]["content"])
        self.assertIn("Runtime mode: workflow worker", system_text)
        self.assertNotIn("pipeline(", system_text)
        self.assertIn("returned verbatim", system_text)
        self.assertIn("workflow", system_text.lower())
        self.assertNotIn("# ChatTree Core Prompt", system_text)

    def test_workflow_worker_definition_is_injected_once(self):
        registry = CapabilityRegistry()
        registry.add_agents([
            next(
                agent
                for agent in load_agent_roots(
                    [AgentRolePromptTests.AGENT_TEMPLATE_ROOT],
                    source=CapabilitySource.SYSTEM,
                )
                if agent.name == "workflow-worker"
            )
        ])
        executor = SubagentExecutor(
            chat_manager=DummyChatManager(),
            run_manager=DummyRunManager(),
            capability_registry=registry,
        )

        messages = executor._build_messages("workflow-worker", "task", None)
        system_text = "\n\n".join(
            message["content"]
            for message in messages
            if message["role"] == "system"
        )

        self.assertEqual(system_text.count("# ChatTree Workflow Worker Agent Prompt"), 1)

    def test_subagent_build_messages_include_subagent_runtime_context(self):
        registry = CapabilityRegistry()
        registry.add_agents([
            AgentDefinition(name="reviewer", system_prompt="Reviewer worker body")
        ])
        executor = SubagentExecutor(
            chat_manager=DummyChatManager(),
            run_manager=DummyRunManager(),
            capability_registry=registry,
        )

        messages = executor._build_messages("reviewer", "task", None)

        system_text = "\n\n".join(message["content"] for message in messages if message["role"] == "system")
        self.assertIn("Reviewer worker body", messages[0]["content"])
        self.assertIn("Runtime mode: subagent worker", system_text)
        self.assertIn("do not write report/output files", system_text.lower())
        self.assertNotIn("# ChatTree Core Prompt", system_text)

    def test_fork_context_mode_includes_parent_conversation_context(self):
        registry = CapabilityRegistry()
        registry.add_agents([
            AgentDefinition(name="reviewer", system_prompt="Reviewer worker body")
        ])

        class ParentConversation:
            metadata = {"id": "parent-conversation"}

            def get_node_chain(self, node_id):
                return [
                    {"id": "root"},
                    {"id": "node-1"},
                ]

        executor = SubagentExecutor(
            chat_manager=DummyChatManager(),
            run_manager=DummyRunManager(),
            capability_registry=registry,
        )

        messages = executor._build_messages(
            "reviewer",
            "检查上述结论",
            "node-1",
            conversation=ParentConversation(),
            context_mode="fork",
        )

        system_text = "\n\n".join(message["content"] for message in messages if message["role"] == "system")
        self.assertIn("Parent conversation context", system_text)
        self.assertIn("父对话问题", system_text)
        self.assertIn("父对话回答", system_text)
        self.assertEqual(messages[-1]["content"], "检查上述结论")

    def test_agent_runtime_passes_fork_context_mode_to_executor(self):
        async def run_case():
            registry = CapabilityRegistry()
            registry.add_agents([
                AgentDefinition(name="reviewer", system_prompt="Reviewer worker body")
            ])

            class FakeSubagentExecutor:
                def __init__(self):
                    self.kwargs = None

                async def start(self, **kwargs):
                    self.kwargs = kwargs
                    return {"run_id": "agent-run-1", "kind": "subagent", "status": "running", "metadata": {}}

            class FakeRunManager:
                def __init__(self):
                    self.metadata = None

                def add_finish_listener(self, listener):
                    self.listener = listener

                async def update_metadata(self, run_id, metadata):
                    self.metadata = {"run_id": run_id, "metadata": metadata}

            run_manager = FakeRunManager()
            executor = FakeSubagentExecutor()
            runtime = AgentRuntime(
                run_manager=run_manager,
                mailbox=AgentMailbox(),
                subagent_executor=executor,
                capability_registry=registry,
            )

            await runtime.spawn_agent(
                source=AgentSource(
                    conversation_id="conversation-1",
                    run_id="chat-run-1",
                    run_kind=RunKind.CHAT.value,
                    anchor_node_id="node-1",
                ),
                agent_name="reviewer",
                task="检查上述结论",
                context_mode="fork",
            )

            self.assertEqual(executor.kwargs["context_mode"], "fork")

        asyncio.run(run_case())

    def test_agent_runtime_notifies_parent_run_when_subagent_starts(self):
        async def run_case():
            with tempfile.TemporaryDirectory() as tmpdir:
                registry = CapabilityRegistry()
                registry.add_agents([
                    AgentDefinition(name="reviewer", system_prompt="Reviewer worker body")
                ])
                run_manager = RunManager(RunJournal(Path(tmpdir)))
                parent = await run_manager.create_run(
                    conversation_id="conversation-1",
                    kind=RunKind.CHAT,
                    anchor_node_id="node-1",
                    target_node_id="assistant-node-1",
                    summary="parent chat",
                    metadata=_chat_metadata(),
                )

                class FakeSubagentExecutor:
                    async def start(self, **kwargs):
                        child = await run_manager.create_run(
                            conversation_id=kwargs["conversation_id"],
                            kind=RunKind.SUBAGENT,
                            anchor_node_id=kwargs.get("parent_node_id"),
                            created_by_run_id=kwargs.get("created_by_run_id"),
                            cancellation_parent_run_id=kwargs.get("cancellation_parent_run_id"),
                            summary=kwargs.get("delegated_task") or "",
                            metadata=_subagent_metadata(
                                kwargs.get("agent_name"),
                                kwargs.get("delegated_task") or "test",
                            ),
                        )
                        return child.to_dict()

                runtime = AgentRuntime(
                    run_manager=run_manager,
                    mailbox=AgentMailbox(),
                    subagent_executor=FakeSubagentExecutor(),
                    capability_registry=registry,
                )

                result = await runtime.spawn_agent(
                    source=AgentSource(
                        conversation_id="conversation-1",
                        run_id=parent.run_id,
                        run_kind=RunKind.CHAT.value,
                        anchor_node_id="node-1",
                    ),
                    agent_name="reviewer",
                    task="检查实现",
                    context_mode="fresh",
                )

                payloads = run_manager.read_records(parent.run_id)
                child_events = [
                    payload for payload in payloads
                    if payload.get("record_type") == "child_run_started"
                ]
                self.assertEqual(len(child_events), 1)
                self.assertEqual(child_events[0]["child_run_id"], result["run_id"])
                self.assertEqual(child_events[0]["kind"], RunKind.SUBAGENT.value)
                self.assertNotIn("created_by_run_id", child_events[0])
                self.assertNotIn("cancellation_parent_run_id", child_events[0])

        asyncio.run(run_case())

    def test_agent_runtime_binds_only_an_explicit_numbered_step(self):
        async def run_case():
            registry = CapabilityRegistry()
            registry.add_agents([
                AgentDefinition(name="reviewer", system_prompt="Reviewer worker body")
            ])
            run_manager = RunManager()
            task_service = ActiveTaskService(run_manager=run_manager)
            run_manager.task_service = task_service
            task = await task_service.create_task(
                conversation_id="conversation-1",
                title="父任务",
                steps=[{"title": "检查实现"}, {"title": "汇总结果"}],
            )

            class FakeSubagentExecutor:
                def __init__(self):
                    self.calls = []

                async def start(self, **kwargs):
                    self.calls.append(kwargs)
                    run = await run_manager.create_run(
                        conversation_id=kwargs["conversation_id"],
                        kind=RunKind.SUBAGENT,
                        anchor_node_id=kwargs.get("parent_node_id"),
                        created_by_run_id=kwargs.get("created_by_run_id"),
                        summary=kwargs.get("delegated_task") or "",
                        metadata=_subagent_metadata(
                            kwargs.get("agent_name"),
                            kwargs.get("delegated_task") or "test",
                        ),
                        task_binding=kwargs.get("task_binding"),
                    )
                    return run.to_dict()

            executor = FakeSubagentExecutor()
            runtime = AgentRuntime(
                run_manager=run_manager,
                mailbox=AgentMailbox(),
                subagent_executor=executor,
                capability_registry=registry,
                task_service=task_service,
            )
            source = AgentSource(
                conversation_id="conversation-1",
                run_id="chat-run-1",
                run_kind=RunKind.CHAT.value,
                anchor_node_id="node-1",
            )

            result = await runtime.spawn_agent(
                source=source,
                agent_name="reviewer",
                task="检查实现",
                step=1,
                task_generation_id=task.generation_id,
                task_revision=task.revision,
            )

            self.assertEqual(set(result), {"run_id"})
            self.assertNotIn("task_id", result)
            self.assertNotIn("task_step_id", result)
            active = await task_service.get_active_task("conversation-1")
            self.assertEqual(active.active_run_id, result["run_id"])
            self.assertEqual(active.active_step, 1)
            await _append_final_assistant(run_manager, result["run_id"])
            await run_manager.finish_run(result["run_id"], RunStatus.COMPLETED)
            active = await task_service.get_active_task("conversation-1")
            self.assertEqual(active.steps[0].status.value, "completed")

            with self.assertRaises(Exception):
                await runtime.spawn_agent(
                    source=source,
                    agent_name="reviewer",
                    task="隔离分支",
                    step=2,
                    task_context_mode="detached",
                    task_generation_id=task.generation_id,
                    task_revision=task.revision,
                )
            self.assertEqual(len(executor.calls), 1)

        asyncio.run(run_case())

    def test_subagent_stop_cancels_registered_producer_task(self):
        async def run_case():
            registry = CapabilityRegistry()
            registry.add_agents([
                AgentDefinition(name="reviewer", system_prompt="Reviewer worker body")
            ])
            run_manager = RunManager()
            executor = SubagentExecutor(
                chat_manager=DummyChatManager(),
                run_manager=run_manager,
                capability_registry=registry,
            )
            run = await run_manager.create_run(
                conversation_id="conversation-1",
                kind=RunKind.SUBAGENT,
                anchor_node_id="node-1",
                summary="reviewer: inspect",
                metadata=_subagent_metadata("reviewer", "inspect"),
            )
            task = executor.producer_registry.create(
                run.run_id,
                asyncio.sleep(60),
                name=f"test-producer:{run.run_id}",
            )

            stopped = await executor.stop(run.run_id)
            await asyncio.gather(task, return_exceptions=True)
            for _ in range(10):
                if run_manager.get_run(run.run_id)["status"] == RunStatus.CANCELLED.value:
                    break
                await asyncio.sleep(0)

            self.assertTrue(stopped)
            self.assertTrue(task.cancelled())
            self.assertEqual(
                run_manager.get_run(run.run_id)["status"],
                RunStatus.CANCELLED.value,
            )

        asyncio.run(run_case())

    def test_agent_runtime_close_interrupt_use_owner_stop(self):
        async def run_case():
            run_manager = RunManager()
            run = await run_manager.create_run(
                conversation_id="conversation-1",
                kind=RunKind.SUBAGENT,
                anchor_node_id="node-1",
                summary="reviewer: inspect",
                metadata=_subagent_metadata("reviewer", "inspect"),
            )

            class FakeSubagentExecutor:
                def __init__(self):
                    self.stopped: list[str] = []

                async def stop(self, run_id):
                    self.stopped.append(run_id)
                    await run_manager.request_stop(run_id)
                    return True

            executor = FakeSubagentExecutor()
            runtime = AgentRuntime(
                run_manager=run_manager,
                mailbox=AgentMailbox(),
                subagent_executor=executor,
                capability_registry=CapabilityRegistry(),
            )

            await runtime.close_agent(run_id=run.run_id)
            await runtime.interrupt_agent(run_id=run.run_id)

            self.assertEqual(executor.stopped, [run.run_id, run.run_id])

        asyncio.run(run_case())

    def test_agent_runtime_close_uses_subagent_owner_for_workflow_step(self):
        async def run_case():
            run_manager = RunManager()
            run = await run_manager.create_run(
                conversation_id="conversation-1",
                kind=RunKind.WORKFLOW_STEP,
                anchor_node_id="node-1",
                summary="workflow step",
                metadata=_subagent_metadata("workflow-worker", "workflow step"),
            )

            class FakeSubagentExecutor:
                def __init__(self):
                    self.stopped: list[str] = []

                async def stop(self, run_id):
                    self.stopped.append(run_id)
                    await run_manager.request_stop(run_id)
                    return True

            executor = FakeSubagentExecutor()
            runtime = AgentRuntime(
                run_manager=run_manager,
                mailbox=AgentMailbox(),
                subagent_executor=executor,
                capability_registry=CapabilityRegistry(),
            )

            await runtime.close_agent(run_id=run.run_id)

            self.assertEqual(executor.stopped, [run.run_id])

        asyncio.run(run_case())

class WorkflowRuntimeBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_unnamed_workflow_agent_defaults_to_workflow_worker(self):
        class FakeSubagentExecutor:
            def __init__(self):
                self.agent_name = None

            async def start(self, **kwargs):
                self.agent_name = kwargs["agent_name"]
                return {"run_id": "child-1"}

        class FakeRunManager:
            async def append_event(self, *args, **kwargs):
                return None

            async def wait_for_terminal_result(self, run_id, **kwargs):
                return {"run_id": run_id, "status": "completed", "content": ""}

        subagent_executor = FakeSubagentExecutor()
        bridge = WorkflowRuntimeBridge(
            workflow_run_id="workflow-1",
            conversation_id="conversation-1",
            parent_node_id="node-1",
            run_manager=FakeRunManager(),
            subagent_executor=subagent_executor,
        )
        result = await bridge._agent({"input": "do the work"})
        self.assertEqual(subagent_executor.agent_name, "workflow-worker")
        self.assertEqual(result["status"], "completed")

    async def test_child_subagent_inherits_workflow_permission_mode(self):
        class FakeSubagentExecutor:
            def __init__(self):
                self.kwargs = None

            async def start(self, **kwargs):
                self.kwargs = kwargs
                return {"run_id": "child-1"}

        class FakeRunManager:
            async def append_event(self, *args, **kwargs):
                return None

            async def wait_for_terminal_result(self, run_id, **kwargs):
                return {"run_id": run_id, "status": "completed", "content": ""}

        subagent_executor = FakeSubagentExecutor()
        bridge = WorkflowRuntimeBridge(
            workflow_run_id="workflow-1",
            conversation_id="conversation-1",
            parent_node_id="slash-node-1",
            run_manager=FakeRunManager(),
            subagent_executor=subagent_executor,
            permission_mode="modify_only",
        )

        await bridge._agent({"input": "do the work"})

        self.assertEqual(subagent_executor.kwargs["permission_mode"], "modify_only")
        self.assertEqual(subagent_executor.kwargs["parent_node_id"], "slash-node-1")

    async def test_cancelled_workflow_agent_call_stops_child_subagent(self):
        child_started = asyncio.Event()

        class FakeSubagentExecutor:
            def __init__(self):
                self.stopped_run_id = None

            async def start(self, **kwargs):
                child_started.set()
                return {"run_id": "child-1"}

            async def stop(self, run_id: str):
                self.stopped_run_id = run_id
                return True

        class FakeRunManager:
            async def append_event(self, *args, **kwargs):
                return None

            async def wait_for_terminal_result(self, run_id, **kwargs):
                await asyncio.Event().wait()

        subagent_executor = FakeSubagentExecutor()
        bridge = WorkflowRuntimeBridge(
            workflow_run_id="workflow-1",
            conversation_id="conversation-1",
            parent_node_id="slash-node-1",
            run_manager=FakeRunManager(),
            subagent_executor=subagent_executor,
            permission_mode="ask_always",
        )
        task = asyncio.create_task(bridge._agent({"input": "do the work"}))
        await asyncio.wait_for(child_started.wait(), timeout=1)

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        self.assertEqual(subagent_executor.stopped_run_id, "child-1")

    async def test_workflow_manager_stop_stops_active_child_subagents(self):
        run_manager = RunManager()
        workflow = await run_manager.create_run(
            conversation_id="conversation-1",
            kind=RunKind.WORKFLOW,
            anchor_node_id="node-1",
            summary="workflow",
            metadata=_workflow_metadata(),
        )
        child = await run_manager.create_run(
            conversation_id="conversation-1",
            kind=RunKind.SUBAGENT,
            anchor_node_id="node-1",
            created_by_run_id=workflow.run_id,
            cancellation_parent_run_id=workflow.run_id,
            summary="child",
            metadata=_subagent_metadata("workflow-worker", "child"),
        )

        class FakeSubagentExecutor:
            def __init__(self):
                self.stopped: list[str] = []

            async def stop(self, run_id):
                self.stopped.append(run_id)
                await run_manager.request_stop(run_id)
                return True

        subagent_executor = FakeSubagentExecutor()
        manager = WorkflowManager(
            run_manager=run_manager,
            subagent_executor=subagent_executor,
        )

        await manager.stop(workflow.run_id)

        self.assertEqual(subagent_executor.stopped, [child.run_id])
        self.assertEqual(run_manager.get_run(child.run_id)["status"], RunStatus.STOPPING.value)


class WorkflowRuntimeWorkerTests(unittest.TestCase):
    def test_pipeline_runtime_matches_workflow_prompt_contract(self):
        worker = Path("backend/workers/workflow_runtime.mjs").read_text(encoding="utf-8")
        workflow_prompt = load_prompt_template("workflow")
        self.assertIn("pipeline(items, stage1, stage2", workflow_prompt)
        self.assertIn("const pipeline = async (items, ...stages)", worker)
        self.assertIn("Promise.all(items.map(async (item, index)", worker)
        self.assertIn("stage(value, item, index)", worker)

    def test_runtime_rejects_export_const_meta(self):
        class FakeBridge:
            async def handle_call(self, method, params):
                return {"method": method, "params": params}

        with self.assertRaises(WorkflowScriptError):
            asyncio.run(WorkflowJsRunner().run(
                script="export const meta = { name: 'x', description: 'x' }; return meta.name;",
                args={},
                budget={"max_host_calls": 10},
                bridge=FakeBridge(),
            ))

    def test_runtime_agent_supports_chattree_style_signature(self):
        class FakeBridge:
            async def handle_call(self, method, params):
                return {"method": method, "params": params}

        result = asyncio.run(WorkflowJsRunner().run(
            script=(
                "export default async function workflow(ctx) {"
                "return await ctx.agent('inspect', {agentType: 'reviewer', label: 'r1'});"
                "}"
            ),
            args={},
            budget={"max_host_calls": 10},
            bridge=FakeBridge(),
        ))
        self.assertEqual(result["method"], "agent")
        self.assertEqual(result["params"]["name"], "reviewer")
        self.assertEqual(result["params"]["input"], "inspect")

    def test_runtime_agent_rejects_legacy_name_input_signature(self):
        class FakeBridge:
            async def handle_call(self, method, params):
                return {"method": method, "params": params}

        with self.assertRaises(WorkflowScriptError):
            asyncio.run(WorkflowJsRunner().run(
                script=(
                    "export default async function workflow(ctx) {"
                    "return await ctx.agent('reviewer', 'inspect');"
                    "}"
                ),
                args={},
                budget={"max_host_calls": 10},
                bridge=FakeBridge(),
            ))

    def test_runtime_agent_rejects_legacy_object_input_signature(self):
        class FakeBridge:
            async def handle_call(self, method, params):
                return {"method": method, "params": params}

        with self.assertRaises(WorkflowScriptError):
            asyncio.run(WorkflowJsRunner().run(
                script=(
                    "export default async function workflow(ctx) {"
                    "return await ctx.agent('reviewer', {topic: 'x'}, {label: 'legacy'});"
                    "}"
                ),
                args={},
                budget={"max_host_calls": 10},
                bridge=FakeBridge(),
            ))


class PromptDriftGuardTests(unittest.TestCase):
    def test_validate_prompt_catalog_does_not_require_local_reference_by_default(self):
        with patch.dict(PROMPT_SOURCES, {"core": ("reference/does-not-exist.md",)}, clear=False):
            validate_prompt_catalog()

    def test_validate_prompt_catalog_can_audit_missing_sources_explicitly(self):
        with patch.dict(PROMPT_SOURCES, {"core": ("reference/does-not-exist.md",)}, clear=False):
            with self.assertRaises(FileNotFoundError):
                validate_prompt_catalog(require_source_files=True)

if __name__ == "__main__":
    unittest.main()
