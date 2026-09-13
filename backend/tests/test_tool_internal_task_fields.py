import json
import tempfile
import unittest

from backend.core.agents.runtime import AgentRuntime
from backend.core.runs import RunKind, RunManager
from backend.core.runs.public import public_run_dict
from backend.core.tasks import ActiveTaskService
from backend.core.tools.agent_tools import AgentTool
from backend.core.tools.code import CodeToolConfig, RunCommandTool
from backend.core.tools.task_contract import TASK_STEP_BINDING_DESCRIPTION


REMOVED_FIELDS = {"task_id", "task_step_id", "auto_create_task"}


class FakeCommandExecutor:
    def __init__(self) -> None:
        self.started = None

    async def start(self, **kwargs):
        self.started = kwargs
        return {"run_id": "shell_1", "metadata": dict(kwargs.get("metadata") or {})}

    async def wait(self, run_id, timeout):
        return None

    def snapshot(self, run_id, *, max_output_chars=None):
        return {"status": "completed", "exit_code": 0}

    async def mark_observed(self, run_id, *, observer_run_id=None, via=""):
        return self.snapshot(run_id)


class FakeAgentRuntime:
    default_wait_timeout_seconds = 900.0

    def __init__(self) -> None:
        self.spawned = None
        self.workflow = None
        self.waited = None
        self.wait_result = {"runs": []}

    async def spawn_agent(self, **kwargs):
        self.spawned = kwargs
        return {"run_id": "agent_run_1"}

    async def start_workflow(self, **kwargs):
        self.workflow = kwargs
        return {"run_id": "workflow_run_1"}

    async def wait_agent(self, **kwargs):
        self.waited = kwargs
        return self.wait_result


class FakeAgentRunManager:
    def __init__(self) -> None:
        self.run = {
            "run_id": "agent_run_1",
            "conversation_id": "conv_1",
            "kind": "subagent",
            "status": "running",
            "summary": "Implement the feature",
            "event_count": 2,
            "created_at": 10.0,
            "updated_at": 11.0,
            "finished_at": None,
            "created_by_run_id": "parent_run_1",
            "metadata": {
                "agent_name": "implementer",
                "delivery_policy": "auto",
                "delegated_task": "Implement the feature",
                "task_generation_id": "generation-internal",
                "task_revision": 4,
                "task_step_position": 2,
            },
        }

    def get_run(self, run_id):
        return dict(self.run) if run_id == self.run["run_id"] else None

    def read_events(self, run_id):
        return []

    def list_runs(self, conversation_id):
        return [dict(self.run)] if conversation_id == self.run["conversation_id"] else []


class ToolInternalTaskFieldTests(unittest.IsolatedAsyncioTestCase):
    async def test_spawn_rejects_missing_name_before_starting_default_role(self):
        runtime = FakeAgentRuntime()
        for arguments in ({"agent_type": "worker"}, {"agent_name": ""}, {"agent_name": " "}):
            with self.subTest(arguments=arguments):
                output = await AgentTool(agent_runtime=runtime).execute(
                    action="spawn",
                    task="计算指定文件中的总和",
                    _runtime_context={"conversation_id": "conv_1", "run_id": "parent_run_1"},
                    **arguments,
                )
                error = json.loads(output)["error"]
                self.assertEqual(error["type"], "invalid_arguments")
                self.assertIn("agent_name is required", error["message"])
                self.assertIsNone(runtime.spawned)

    def test_background_run_schemas_expose_step_but_no_internal_task_fields(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config = CodeToolConfig.from_dict({"workspace_roots": [tmpdir]})
            tools = [
                RunCommandTool(config),
                AgentTool(agent_runtime=FakeAgentRuntime()),
            ]

            for tool in tools:
                with self.subTest(tool=tool.name):
                    properties = set(tool.parameters_schema().get("properties", {}))
                    self.assertIn("step", properties)
                    self.assertFalse(properties & REMOVED_FIELDS)
                    self.assertEqual(
                        tool.parameters_schema()["properties"]["step"]["description"],
                        TASK_STEP_BINDING_DESCRIPTION,
                    )

    async def test_command_tools_forward_only_step_and_runtime_generation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config = CodeToolConfig.from_dict({"workspace_roots": [tmpdir], "shell_initial_wait_seconds": 5})
            context = {
                "conversation_id": "conv_1",
                "node_id": "node_1",
                "run_id": "parent_run_1",
                "task_context_mode": "attached",
                "task_generation_id": "generation-internal",
                "task_revision": 4,
            }

            executor = FakeCommandExecutor()
            raw = await RunCommandTool(config).execute(
                command="echo ok",
                cwd=".",
                step=2,
                task_id="removed",
                task_step_id="removed",
                _runtime_context={**context, "command_executor": executor},
            )
            self.assertNotIn("error", json.loads(raw))
            self.assertEqual(executor.started["step"], 2)
            self.assertEqual(executor.started["task_context_mode"], "attached")
            self.assertEqual(executor.started["task_generation_id"], "generation-internal")
            self.assertEqual(executor.started["task_revision"], 4)
            self.assertFalse(REMOVED_FIELDS & set(executor.started["metadata"]))

    async def test_agent_tools_forward_numbered_step_without_internal_ids(self):
        context = {
            "conversation_id": "conv_1",
            "node_id": "node_1",
            "anchor_node_id": "parent_node_1",
            "run_id": "parent_run_1",
            "task_context_mode": "attached",
            "task_generation_id": "generation-internal",
            "task_revision": 4,
        }

        runtime = FakeAgentRuntime()
        spawn_output = await AgentTool(agent_runtime=runtime).execute(
            action="spawn",
            agent_name="implementer",
            task="do work",
            step=3,
            task_id="removed",
            _runtime_context=context,
        )
        self.assertEqual(runtime.spawned["step"], 3)
        self.assertEqual(runtime.spawned["task_generation_id"], "generation-internal")
        self.assertEqual(runtime.spawned["task_revision"], 4)
        self.assertEqual(runtime.spawned["source"].anchor_node_id, "parent_node_1")
        self.assertFalse(REMOVED_FIELDS & set(runtime.spawned))
        self.assertEqual(spawn_output, '{"run_id":"agent_run_1"}')

        runtime = FakeAgentRuntime()
        workflow_output = await AgentTool(agent_runtime=runtime).execute(
            action="workflow",
            script="export default async function workflow(ctx) { return {}; }",
            step=3,
            auto_create_task=False,
            _runtime_context=context,
        )
        self.assertEqual(runtime.workflow["step"], 3)
        self.assertFalse(REMOVED_FIELDS & set(runtime.workflow))
        self.assertEqual(workflow_output, '{"run_id":"workflow_run_1"}')

    async def test_agent_wait_model_visible_result_has_one_status_vocabulary(self):
        context = {
            "conversation_id": "conv_1",
            "node_id": "node_1",
            "run_id": "parent_run_1",
        }
        runtime = FakeAgentRuntime()
        runtime.wait_result = {
            "runs": [
                {
                    "run_id": "agent_run_1",
                    "status": "completed",
                    "content": "completed result",
                    "task_outcome": {"task_status": "completed"},
                },
                {
                    "run_id": "agent_run_2",
                    "status": "running",
                    "timed_out": True,
                },
            ],
        }

        output = await AgentTool(agent_runtime=runtime).execute(
            action="wait",
            run_ids=["agent_run_1", "agent_run_2"],
            timeout_seconds=60,
            _runtime_context=context,
        )

        self.assertEqual(json.loads(output), {
            "runs": [
                {
                    "run_id": "agent_run_1",
                    "status": "completed",
                    "content": "completed result",
                    "task_outcome": {"task_status": "completed"},
                },
                {
                    "run_id": "agent_run_2",
                    "status": "running",
                    "timed_out": True,
                },
            ],
        })

    async def test_agent_status_results_expose_step_without_internal_task_metadata(self):
        run_manager = FakeAgentRunManager()
        runtime = AgentRuntime(
            run_manager=run_manager,
            mailbox=None,
            subagent_executor=None,
            capability_registry=None,
        )

        progress = runtime._run_progress_snapshot("agent_run_1")
        listed = await runtime.list_agents(conversation_id="conv_1")

        self.assertEqual(progress["step"], 2)
        self.assertNotIn("task_step", progress)
        self.assertEqual(listed["runs"][0]["step"], 2)
        serialized = json.dumps(listed)
        self.assertNotIn("task_generation_id", serialized)
        self.assertNotIn("task_revision", serialized)
        self.assertNotIn("task_step_position", serialized)

    async def test_run_events_expose_step_without_internal_task_metadata(self):
        run_manager = RunManager()
        task_service = ActiveTaskService(run_manager=run_manager)
        run_manager.task_service = task_service
        task = await task_service.create_task(
            conversation_id="conv_1",
            title="Bound event",
            steps=[{"title": "Execute"}],
        )
        parent = await run_manager.create_run(
            conversation_id="conv_1",
            kind=RunKind.CHAT,
            metadata={
                "provider_id": "provider",
                "model_id": "model",
                "permission_mode": "default",
                "task_context_mode": "attached",
            },
        )
        binding = await task_service.prepare_run_binding(
            conversation_id="conv_1",
            step=1,
            context_mode="attached",
            expected_generation=task.generation_id,
            expected_revision=task.revision,
        )
        child = await run_manager.create_run(
            conversation_id="conv_1",
            kind=RunKind.COMMAND,
            created_by_run_id=parent.run_id,
            metadata={
                "command": "echo test",
                "cwd": ".",
                "shell": "powershell",
            },
            task_binding=binding,
        )

        child_events = run_manager.read_records(child.run_id)
        parent_events = run_manager.read_records(parent.run_id)
        serialized = json.dumps({"child": child_events, "parent": parent_events})

        self.assertNotIn("task_generation_id", serialized)
        self.assertNotIn("task_revision", serialized)
        self.assertNotIn("task_step_position", serialized)
        active_task = await task_service.get_active_task("conv_1")
        self.assertEqual(active_task.active_step, 1)
        self.assertNotIn("step", public_run_dict(run_manager.get_run(child.run_id)))
        child_started = next(
            event for event in parent_events
            if event.get("record_type") == "child_run_started"
        )
        self.assertEqual(child_started["child_run_id"], child.run_id)
        self.assertNotIn("step", child_started)
