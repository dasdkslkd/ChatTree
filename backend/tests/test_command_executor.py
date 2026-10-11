import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import AsyncMock, patch

from backend.api.routes.run_control import stop_run_tree
from backend.core.command_runtime import CommandExecutor, CommandExecutorClosingError
from backend.core.persistence.database import SQLitePersistence
from backend.core.persistence.repository import ChatRepository
from backend.core.persistence.run_repository import SQLiteRunRepository
from backend.core.runs import RunKind, RunManager, RunStatus, canonical_run_event
from backend.core.runs.journal import RunJournal
from backend.core.runs.repository import MemoryRunRepository
from backend.core.tasks import ActiveTaskService, TaskContextDisabledError
from backend.core.tools.code import CodeToolConfig, RunCommandTool, WaitCommandTool
from backend.core.tools.tool_manager import ToolManager


CHAT_METADATA = {
    "provider_id": "provider",
    "model_id": "model",
    "permission_mode": "default",
    "task_context_mode": "attached",
}


class CommandExecutorTests(unittest.IsolatedAsyncioTestCase):
    async def test_command_tool_descriptions_expose_shell_profile_and_background_boundaries(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config = CodeToolConfig.from_dict({
                "workspace_roots": [tmpdir],
                "command_timeout_seconds": 10,
            })
            run_tool = RunCommandTool(config)

            self.assertIn("auto-backgrounds", run_tool.description)
            self.assertIn("syntax", run_tool.description)
            self.assertIn("no execution timeout", run_tool.description)
            self.assertIn("Use wait_command", run_tool.description)
            self.assertNotIn("examples", run_tool.description)
            self.assertNotIn("tools.code", run_tool.description)
            self.assertNotIn("timeout_seconds", run_tool.parameters_schema()["properties"])
            self.assertNotIn("start_terminal", run_tool.description)

    async def test_shell_schema_and_workspace_execution_share_executor_profile(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            manager = ToolManager({
                "tools": {
                    "builtin": {
                        "web_search": {"enabled": False},
                        "code": {
                            "workspace_roots": [tmpdir],
                            "shell_initial_wait_seconds": 7,
                        },
                        "command": {"shell_initial_wait_seconds": 3},
                    },
                },
            })
            executor = CommandExecutor(RunManager())
            manager.command_executor = executor
            with patch("backend.core.tools.code.run_command.ShellProfileResolver.resolve", side_effect=AssertionError("shell profile was resolved again")):
                schema = next(tool["function"] for tool in manager.get_openai_tools() if tool["function"]["name"] == "shell")
                self.assertNotIn(executor.shell_profile.executable, schema["description"])
                self.assertIn("after 3s", schema["description"])
                self.assertEqual(schema["parameters"]["properties"]["background"]["type"], "boolean")
                self.assertNotIn("background", schema["parameters"]["required"])
                self.assertIs(manager.get_tool("shell").shell_profile, executor.shell_profile)
                workspace = {"cwd": tmpdir}
                scoped_tool = manager._tool_for_execution("shell", workspace)
                self.assertIs(scoped_tool.shell_profile, executor.shell_profile)
                result = json.loads(await manager.execute_tool(
                    "shell", {"command": "echo shared-shell"}, workspace=workspace,
                    runtime_context={"conversation_id": "conv_1", "run_kind": "subagent"},
                ))
            await executor.close()
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(result["stdout"].strip(), "shared-shell")

    @unittest.skipUnless(os.name == "nt", "requires Windows PowerShell 7")
    def test_startup_rejects_unsupported_powershell_version(self):
        with patch("backend.core.command_runtime.subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout="7.5.11\n")):
            with self.assertRaisesRegex(RuntimeError, "7.5.11"):
                CommandExecutor(RunManager())

    async def test_shell_short_managed_command_truncates_output(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            run_manager = RunManager()
            command_executor = CommandExecutor(run_manager)
            tool = RunCommandTool(CodeToolConfig.from_dict({
                "workspace_roots": [tmpdir],
                "command_timeout_seconds": 10,
                "shell_initial_wait_seconds": 5,
                "max_output_chars": 20,
            }))

            raw = await tool.execute(
                command=f"{sys.executable} -c \"import sys; print('x' * 200); sys.stderr.write('y' * 200)\"",
                cwd=".",
                _runtime_context={
                    "conversation_id": "conv_1",
                    "node_id": "node_1",
                    "run_id": "parent_run_1",
                    "command_executor": command_executor,
                },
            )
            payload = json.loads(raw)

            self.assertEqual(payload["exit_code"], 0)
            self.assertEqual(len(payload["stdout"]), 20)
            self.assertEqual(len(payload["stderr"]), 20)
            self.assertEqual(
                set(payload),
                {"status", "exit_code", "stdout", "stderr", "duration_seconds"},
            )

    async def test_shell_long_managed_command_auto_backgrounds(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            run_manager = RunManager(journal=RunJournal(tmpdir))
            command_executor = CommandExecutor(run_manager)
            tool = RunCommandTool(CodeToolConfig.from_dict({
                "workspace_roots": [tmpdir],
                "command_timeout_seconds": 10,
                "shell_initial_wait_seconds": 0.1,
            }))

            raw = await tool.execute(
                command=f"{sys.executable} -c \"import time; print('managed-started', flush=True); time.sleep(0.5)\"",
                cwd=".",
                _runtime_context={
                    "conversation_id": "conv_1",
                    "node_id": "node_1",
                    "run_id": "parent_run_1",
                    "command_executor": command_executor,
                },
            )
            run = run_manager.list_runs("conv_1")[0]
            command_run_id = run["run_id"]
            self.assertEqual(json.loads(raw), {"command_run_id": command_run_id})
            self.assertTrue((run.get("metadata") or {}).get("shell_auto_backgrounded"))
            await asyncio.sleep(0.2)
            self.assertEqual(run_manager.get_run(command_run_id)["status"], RunStatus.RUNNING.value)

            await command_executor.wait(command_run_id, timeout=5)
            self.assertEqual(run_manager.get_run(command_run_id)["status"], RunStatus.COMPLETED.value)

    async def test_shell_explicit_background_returns_without_waiting_and_can_run_other_commands(self):
        for run_kind in ("chat", "subagent"):
            with self.subTest(run_kind=run_kind), tempfile.TemporaryDirectory() as tmpdir:
                run_manager = RunManager(journal=RunJournal(tmpdir))
                executor = CommandExecutor(run_manager)
                parent = await run_manager.create_run(
                    conversation_id="conv_1",
                    kind=RunKind.CHAT,
                    metadata=CHAT_METADATA,
                )
                config = CodeToolConfig.from_dict({"workspace_roots": [tmpdir]})
                tool = RunCommandTool(config, shell_profile=executor.shell_profile)
                context = {
                    "conversation_id": "conv_1",
                    "run_id": parent.run_id,
                    "run_kind": run_kind,
                    "command_executor": executor,
                }
                try:
                    with patch.object(executor, "wait", side_effect=AssertionError("background command waited")):
                        started = json.loads(await tool.execute(
                            command=f"{sys.executable} -c \"from pathlib import Path; import time; p=Path('release'); exec('while not p.exists(): time.sleep(0.01)'); print('background-done')\"",
                            background=True,
                            _runtime_context=context,
                        ))
                    command_run_id = started["command_run_id"]
                    self.assertEqual(started, {"command_run_id": command_run_id})
                    child = run_manager.get_run(command_run_id)
                    self.assertEqual(child["created_by_run_id"], parent.run_id)
                    self.assertIsNone(child["cancellation_parent_run_id"])
                    self.assertTrue(child["metadata"]["shell_auto_backgrounded"])

                    foreground = json.loads(await tool.execute(command="echo foreground-done", _runtime_context=context))
                    self.assertEqual(foreground["stdout"].strip(), "foreground-done")
                    self.assertEqual(run_manager.get_run(command_run_id)["status"], RunStatus.RUNNING.value)
                    stopped = await stop_run_tree(parent.run_id, run_manager=run_manager, command_executor=executor)
                    self.assertNotIn(command_run_id, stopped)

                    Path(tmpdir, "release").touch()
                    completed = json.loads(await WaitCommandTool(config).execute(
                        command_run_id=command_run_id,
                        timeout_seconds=5,
                        _runtime_context=context,
                    ))
                    self.assertEqual(completed["status"], RunStatus.COMPLETED.value)
                    self.assertEqual(completed["stdout"].strip(), "background-done")
                    self.assertIsNotNone(run_manager.get_run(command_run_id)["metadata"].get("result_observed_at"))
                finally:
                    await executor.close()

    async def test_wait_command_timeout_does_not_stop_command_and_terminal_wait_consumes_result(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            run_manager = RunManager(journal=RunJournal(tmpdir))
            command_executor = CommandExecutor(run_manager)
            wait_tool = WaitCommandTool(CodeToolConfig.from_dict({"workspace_roots": [tmpdir]}))
            started = await command_executor.start(
                conversation_id="conv_1",
                command=f'{sys.executable} -c "import time; print(\'done\', flush=True); time.sleep(0.2)"',
                cwd=tmpdir,
                summary="waitable command",
            )
            context = {
                "command_executor": command_executor,
                "run_id": "parent_run_1",
            }

            expired = json.loads(await wait_tool.execute(
                command_run_id=started["run_id"],
                timeout_seconds=0.01,
                _runtime_context=context,
            ))
            self.assertEqual(expired, {
                "status": RunStatus.RUNNING.value,
                "wait_expired": True,
            })
            self.assertEqual(run_manager.get_run(started["run_id"])["status"], RunStatus.RUNNING.value)

            completed = json.loads(await wait_tool.execute(
                command_run_id=started["run_id"],
                timeout_seconds=5,
                _runtime_context=context,
            ))
            self.assertEqual(completed["status"], RunStatus.COMPLETED.value)
            self.assertEqual(completed["exit_code"], 0)
            self.assertIn("done", completed["stdout"])
            self.assertNotIn("command_run_id", completed)
            self.assertNotIn("run_id", completed)
            self.assertNotIn("command_status", completed)
            self.assertNotIn("wait_expired", completed)
            self.assertNotIn("result_observed", completed)
            self.assertIsNotNone(run_manager.get_run(started["run_id"])["metadata"].get("result_observed_at"))

    async def test_command_named_tools_are_model_visible_and_legacy_names_are_removed(self):
        manager = ToolManager({
            "tools": {
                "builtin": {
                    "code": {
                        "enabled": True,
                        "workspace_roots": [tempfile.gettempdir()],
                    },
                },
            },
        })

        visible = set(manager.list_tools())
        self.assertTrue({"shell", "wait_command"} <= visible)
        for legacy_name in {"start_command", "start_terminal", "read_terminal", "wait_terminal", "stop_terminal"}:
            self.assertNotIn(legacy_name, visible)
            self.assertIsNone(manager.get_tool(legacy_name))

    async def test_builtin_web_search_uses_top_level_web_search_config(self):
        manager = ToolManager({
            "tools": {
                "builtin": {
                    "code": {"enabled": False},
                },
                "web_search": {
                    "enabled": True,
                    "searxng": {
                        "searxng_url": "http://searxng.example.test",
                    },
                },
            },
        })

        web = manager.get_tool("web")
        self.assertIsNotNone(web)
        self.assertEqual(web._search_tool.searxng_url, "http://searxng.example.test")

    async def test_command_snapshot_reads_repository_events(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            persistence = SQLitePersistence(tmpdir)
            persistence.initialize()
            chat = ChatRepository(persistence)
            runs = SQLiteRunRepository(persistence)
            conversation_id = chat.create_conversation(title="repo command")
            node_id = chat.create_node(conversation_id, parent_id=None)
            run_manager = RunManager(repository=runs)
            command_executor = CommandExecutor(run_manager)
            record = await run_manager.create_run(
                conversation_id=conversation_id,
                kind=RunKind.COMMAND,
                anchor_node_id=node_id,
                summary="repo snapshot",
                metadata={
                    "command": "echo repo",
                    "cwd": tmpdir,
                    "shell": "powershell",
                },
            )

            await run_manager.append_event(
                record.run_id,
                canonical_run_event("command_started", {"pid": 1234, "started_at": 1.0}),
            )

            await run_manager.append_event(
                record.run_id,
                canonical_run_event("command_output_committed", {
                    "channel": "stdout",
                    "content": run_manager.stored_text("repo-out\n"),
                    "created_at": 1.0,
                }),
            )
            await run_manager.append_event(
                record.run_id,
                canonical_run_event("command_output_committed", {
                    "channel": "stderr",
                    "content": run_manager.stored_text("repo-err\n"),
                    "created_at": 1.0,
                }),
            )
            await run_manager.append_event(
                record.run_id,
                canonical_run_event("run_result", {
                    "created_at": 1.0,
                    "data": {"exit_code": 0, "duration_seconds": 0.1},
                }),
            )
            await run_manager.finish_run(record.run_id, RunStatus.COMPLETED)

            snapshot = command_executor.snapshot(record.run_id)

            self.assertEqual(snapshot["stdout"], "repo-out\n")
            self.assertEqual(snapshot["stderr"], "repo-err\n")
            self.assertEqual(snapshot["exit_code"], 0)
            self.assertEqual(snapshot["status"], RunStatus.COMPLETED.value)

    async def test_command_binds_only_the_explicit_numbered_step(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            run_manager = RunManager()
            task_service = ActiveTaskService(run_manager=run_manager)
            run_manager.task_service = task_service
            command_executor = CommandExecutor(run_manager, task_service=task_service)
            task = await task_service.create_task(
                conversation_id="conv_1",
                title="三步任务",
                steps=[{"title": "输出 1"}, {"title": "输出 2"}],
            )

            run = await command_executor.start(
                conversation_id="conv_1",
                command=f"{sys.executable} -c \"print('active-step')\"",
                cwd=tmpdir,
                anchor_node_id="node_1",
                summary="active step command",
                step=1,
                task_context_mode="attached",
                task_generation_id=task.generation_id,
                task_revision=task.revision,
            )
            await command_executor.wait(run["run_id"], timeout=5)

            updated = await task_service.get_active_task("conv_1")
            self.assertEqual(updated.steps[0].evidence_run_id, run["run_id"])
            self.assertEqual(updated.steps[0].status.value, "completed")
            self.assertEqual(updated.steps[1].status.value, "pending")
            record = run_manager.get_run(run["run_id"])
            self.assertNotIn("task_id", record["metadata"])
            self.assertNotIn("task_step_id", record["metadata"])
            self.assertNotIn("task_step_position", record["metadata"])
            self.assertEqual(record["metadata"]["task_outcome"]["step"], 1)
            self.assertEqual(record["metadata"]["task_outcome"]["step_status"], "completed")
            self.assertEqual(record["metadata"]["task_outcome"]["task_status"], "active")
            snapshot = command_executor.snapshot(run["run_id"])
            self.assertEqual(
                snapshot["task_outcome"]["task_snapshot"]["steps"][0]["status"],
                "completed",
            )
            self.assertNotIn("metadata", snapshot)
            self.assertNotIn("step", snapshot)
            self.assertNotIn("task_generation_id", json.dumps(snapshot))
            self.assertNotIn("task_step_position", json.dumps(snapshot))

    async def test_shell_foreground_result_exposes_public_task_outcome(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            run_manager = RunManager()
            task_service = ActiveTaskService(run_manager=run_manager)
            run_manager.task_service = task_service
            command_executor = CommandExecutor(run_manager, task_service=task_service)
            task = await task_service.create_task(
                conversation_id="conv_1",
                title="前台命令任务",
                steps=[{"title": "输出结果"}],
            )
            parent = await run_manager.create_run(
                conversation_id="conv_1",
                kind=RunKind.CHAT,
                anchor_node_id="node_1",
                target_node_id="node_2",
                metadata=CHAT_METADATA,
            )
            tool = RunCommandTool(CodeToolConfig.from_dict({
                "workspace_roots": [tmpdir],
                "command_timeout_seconds": 10,
                "shell_initial_wait_seconds": 5,
            }))

            payload = json.loads(await tool.execute(
                command=f"{sys.executable} -c \"print('task-finished')\"",
                cwd=".",
                step=1,
                _runtime_context={
                    "conversation_id": "conv_1",
                    "node_id": "node_2",
                    "anchor_node_id": "node_1",
                    "run_id": parent.run_id,
                    "task_context_mode": "attached",
                    "task_generation_id": task.generation_id,
                    "task_revision": task.revision,
                    "command_executor": command_executor,
                },
            ))

            self.assertEqual(payload["status"], RunStatus.COMPLETED.value)
            self.assertEqual(payload["task_outcome"]["task_status"], "completed")
            self.assertEqual(payload["task_outcome"]["step"], 1)
            self.assertEqual(payload["task_outcome"]["task_snapshot"]["steps"][0]["status"], "completed")
            self.assertNotIn("step", payload)
            self.assertNotIn("task_generation_id", json.dumps(payload))
            self.assertNotIn("task_step_position", json.dumps(payload))

    async def test_detached_command_step_is_rejected_before_run_creation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            run_manager = RunManager()
            task_service = ActiveTaskService(run_manager=run_manager)
            run_manager.task_service = task_service
            command_executor = CommandExecutor(run_manager, task_service=task_service)
            task = await task_service.create_task(
                conversation_id="conv_1",
                title="命令任务",
                steps=[{"title": "执行"}],
            )

            with self.assertRaises(TaskContextDisabledError):
                await command_executor.start(
                    conversation_id="conv_1",
                    command=f"{sys.executable} -c \"print('no-run')\"",
                    cwd=tmpdir,
                    anchor_node_id="node_1",
                    step=1,
                    task_context_mode="detached",
                    task_generation_id=task.generation_id,
                    task_revision=task.revision,
                )

            self.assertEqual(run_manager.list_runs("conv_1"), [])

    async def test_wait_command_marks_stopped_result_observed(self):
        class StoppedExecutor:
            def __init__(self):
                self.observed = None

            async def wait(self, run_id, timeout=None):
                return None

            def snapshot(self, run_id, *, max_output_chars=None):
                return {"status": RunStatus.STOPPED.value}

            async def mark_observed(self, run_id, *, observer_run_id, via):
                self.observed = (run_id, observer_run_id, via)

        executor = StoppedExecutor()
        with tempfile.TemporaryDirectory() as tmpdir:
            result = json.loads(await WaitCommandTool(CodeToolConfig.from_dict({
                "workspace_roots": [tmpdir],
            })).execute(
                command_run_id="run_stopped",
                timeout_seconds=5,
                _runtime_context={
                    "command_executor": executor,
                    "run_id": "run_parent",
                },
            ))

        self.assertEqual(result["status"], RunStatus.STOPPED.value)
        self.assertEqual(executor.observed, ("run_stopped", "run_parent", "wait_command"))

    async def test_shell_foreground_marks_stopped_result_observed(self):
        class StoppedForegroundExecutor:
            def __init__(self):
                self.observed = None

            async def start(self, **kwargs):
                return {"run_id": "run_stopped_foreground", "metadata": {}}

            async def wait(self, run_id, timeout=None):
                return None

            def snapshot(self, run_id, *, max_output_chars=None):
                return {"status": RunStatus.STOPPED.value}

            async def mark_observed(self, run_id, *, observer_run_id, via):
                self.observed = (run_id, observer_run_id, via)

        with tempfile.TemporaryDirectory() as tmpdir:
            executor = StoppedForegroundExecutor()
            tool = RunCommandTool(CodeToolConfig.from_dict({
                "workspace_roots": [tmpdir],
                "command_timeout_seconds": 10,
                "shell_initial_wait_seconds": 5,
            }))

            result = json.loads(await tool.execute(
                command="echo stopped",
                cwd=".",
                _runtime_context={
                    "command_executor": executor,
                    "conversation_id": "conv_1",
                    "node_id": "node_1",
                    "run_id": "run_parent",
                },
            ))

        self.assertEqual(result["status"], RunStatus.STOPPED.value)
        self.assertEqual(
            executor.observed,
            ("run_stopped_foreground", "run_parent", "shell"),
        )

    async def test_command_start_exception_records_actionable_error_context(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            run_manager = RunManager()
            command_executor = CommandExecutor(run_manager)

            with patch(
                "backend.core.command_runtime.asyncio.create_subprocess_exec",
                new=AsyncMock(side_effect=RuntimeError("boom")),
            ):
                run = await command_executor.start(
                    conversation_id="conv_1",
                    command="failing command",
                    cwd=tmpdir,
                    anchor_node_id="node_1",
                )
                await command_executor.wait(run["run_id"], timeout=5)

            snapshot = command_executor.snapshot(run["run_id"])
            self.assertEqual(snapshot["status"], RunStatus.FAILED.value)
            self.assertIn("RuntimeError", snapshot["error"])
            self.assertIn("boom", snapshot["error"])
            self.assertIn("failing command", snapshot["error"])
            self.assertIn(str(Path(tmpdir).resolve()), snapshot["error"])
            self.assertEqual(
                set(snapshot),
                {"status", "duration_seconds", "error"},
            )
            state = run_manager.timeline_snapshot(run["run_id"])["state"]
            self.assertIsNone(state["run_result"]["data"]["exit_code"])
            self.assertEqual(
                run_manager.read_records(run["run_id"])[-1]["record_type"],
                "run_finished",
            )

    async def test_command_nonzero_exit_without_stderr_attributes_exit_message_to_command(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            run_manager = RunManager()
            command_executor = CommandExecutor(run_manager)
            command = f'{sys.executable} -c "import sys; sys.exit(1)"'

            run = await command_executor.start(
                conversation_id="conv_1",
                command=command,
                cwd=tmpdir,
                anchor_node_id="node_1",
            )
            await command_executor.wait(run["run_id"], timeout=5)

            snapshot = command_executor.snapshot(run["run_id"])
            self.assertEqual(snapshot["status"], RunStatus.FAILED.value)
            self.assertEqual(snapshot["exit_code"], 1)
            self.assertNotIn("stderr", snapshot)
            self.assertIn("command exited with code 1", snapshot["error"])
            self.assertIn(command, snapshot["error"])
            state = run_manager.timeline_snapshot(run["run_id"])["state"]
            self.assertEqual(state["run_result"]["data"]["exit_code"], 1)

    async def test_stop_run_tree_recursively_stops_cancellation_children(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            run_manager = RunManager()
            command_executor = CommandExecutor(run_manager)
            parent = await run_manager.create_run(
                conversation_id="conv_1",
                kind=RunKind.CHAT,
                anchor_node_id="node_1",
                target_node_id="node_2",
                metadata=CHAT_METADATA,
            )
            child = await command_executor.start(
                conversation_id="conv_1",
                command=f"{sys.executable} -c \"import time; time.sleep(30)\"",
                cwd=tmpdir,
                anchor_node_id="node_1",
                created_by_run_id=parent.run_id,
                cancellation_parent_run_id=parent.run_id,
            )

            stopped = await stop_run_tree(
                parent.run_id,
                run_manager=run_manager,
                command_executor=command_executor,
            )
            await command_executor.wait(child["run_id"], timeout=5)

            self.assertIn(parent.run_id, stopped)
            self.assertIn(child["run_id"], stopped)
            self.assertEqual(run_manager.get_run(child["run_id"])["status"], RunStatus.CANCELLED.value)
            state = run_manager.timeline_snapshot(child["run_id"])["state"]
            self.assertIn("exit_code", state["run_result"]["data"])
            self.assertEqual(
                run_manager.read_records(child["run_id"])[-1]["record_type"],
                "run_finished",
            )

    async def test_popen_spawn_cancellation_cannot_lose_process_handle(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            run_manager = RunManager()
            command_executor = CommandExecutor(run_manager)
            spawned = []
            spawned_event = threading.Event()
            release_popen = threading.Event()

            from backend.core import command_runtime

            popen = command_runtime.subprocess.Popen

            def blocking_popen(*args, **kwargs):
                process = popen(*args, **kwargs)
                spawned.append(process)
                spawned_event.set()
                release_popen.wait(timeout=5)
                return process

            with (
                patch(
                    "backend.core.command_runtime.asyncio.create_subprocess_exec",
                    new=AsyncMock(side_effect=NotImplementedError),
                ),
                patch(
                    "backend.core.command_runtime.subprocess.Popen",
                    new=blocking_popen,
                ),
            ):
                started = await command_executor.start(
                    conversation_id="conv_1",
                    command=f'{sys.executable} -c "import time; time.sleep(30)"',
                    cwd=tmpdir,
                )
                run_id = started["run_id"]
                producer = command_executor._tasks[run_id]
                loop = asyncio.get_running_loop()

                def request_cancel_during_spawn():
                    self.assertTrue(spawned_event.wait(timeout=5))
                    loop.call_soon_threadsafe(producer.cancel)
                    release_popen.set()

                canceller = threading.Thread(
                    target=request_cancel_during_spawn,
                    daemon=True,
                )
                canceller.start()
                await asyncio.gather(producer, return_exceptions=True)
                canceller.join(timeout=5)

            self.assertGreaterEqual(len(spawned), 1)
            self.assertIsNotNone(spawned[0].returncode)
            self.assertEqual(
                run_manager.repository.get_run(run_id)["status"],
                RunStatus.CANCELLED.value,
            )
            self.assertEqual(await command_executor.close(timeout=1), ())
            await run_manager.close()

    async def test_close_kills_asyncio_process_and_terminalizes_run(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            run_manager = RunManager()
            command_executor = CommandExecutor(run_manager)
            started = await command_executor.start(
                conversation_id="conv_1",
                command=f'{sys.executable} -c "import time; time.sleep(30)"',
                cwd=tmpdir,
            )
            run_id = started["run_id"]
            async with asyncio.timeout(5):
                while run_id not in command_executor._processes:
                    await asyncio.sleep(0.01)
            process = command_executor._processes[run_id]

            self.assertEqual(await command_executor.close(timeout=5), ())

            self.assertIsNotNone(process.returncode)
            self.assertEqual(
                run_manager.get_run(run_id)["status"],
                RunStatus.CANCELLED.value,
            )
            with self.assertRaises(CommandExecutorClosingError):
                await command_executor.start(
                    conversation_id="conv_1",
                    command="echo rejected",
                    cwd=tmpdir,
                )
            await run_manager.close()

    async def test_close_kills_popen_fallback_and_terminalizes_run(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            run_manager = RunManager()
            command_executor = CommandExecutor(run_manager)
            with patch(
                "backend.core.command_runtime.asyncio.create_subprocess_exec",
                new=AsyncMock(side_effect=NotImplementedError),
            ):
                started = await command_executor.start(
                    conversation_id="conv_1",
                    command=f'{sys.executable} -c "import time; time.sleep(30)"',
                    cwd=tmpdir,
                )
                run_id = started["run_id"]
                async with asyncio.timeout(5):
                    while run_id not in command_executor._processes:
                        await asyncio.sleep(0.01)
                process = command_executor._processes[run_id]

                self.assertEqual(await command_executor.close(timeout=5), ())

            self.assertIsNotNone(process.returncode)
            self.assertEqual(
                run_manager.get_run(run_id)["status"],
                RunStatus.CANCELLED.value,
            )
            await run_manager.close()

    @unittest.skipUnless(sys.platform == "win32", "Windows 作业对象回归")
    async def test_stop_kills_descendant_holding_pipes_after_shell_exits(self):
        for use_popen in (False, True):
            with self.subTest(use_popen=use_popen), tempfile.TemporaryDirectory() as tmpdir:
                run_manager = RunManager()
                command_executor = CommandExecutor(run_manager)
                script = (
                    "import subprocess, sys; "
                    "subprocess.Popen([sys.executable, '-c', "
                    "'import time; print(12345, flush=True); time.sleep(30)'])"
                )
                launcher = (
                    patch(
                        "backend.core.command_runtime.asyncio.create_subprocess_exec",
                        new=AsyncMock(side_effect=NotImplementedError),
                    )
                    if use_popen else nullcontext()
                )
                with launcher:
                    started = await command_executor.start(
                        conversation_id="conv_1",
                        command=f'{sys.executable} -c "{script}"',
                        cwd=tmpdir,
                    )
                    run_id = started["run_id"]
                    producer = command_executor._tasks[run_id]
                    try:
                        async with asyncio.timeout(5):
                            while run_id not in command_executor._processes:
                                await asyncio.sleep(0.01)
                            process = command_executor._processes[run_id]
                            while process.returncode is None or "12345" not in command_executor._tail_text(run_id, "stdout"):
                                await asyncio.sleep(0.01)
                        self.assertFalse(producer.done())

                        self.assertTrue(await command_executor.stop(run_id))
                        await asyncio.wait_for(producer, timeout=5)
                        self.assertEqual(run_manager.get_run(run_id)["status"], "cancelled")
                        self.assertEqual(
                            [record["record_type"] for record in run_manager.read_records(run_id)].count("run_finished"),
                            1,
                        )
                        self.assertNotIn(run_id, command_executor._processes)
                        self.assertNotIn(run_id, command_executor._jobs)
                    finally:
                        self.assertEqual(await command_executor.close(timeout=5), ())
                        await run_manager.close()

    @unittest.skipUnless(sys.platform == "win32", "Windows 作业对象回归")
    async def test_job_setup_failure_reaps_suspended_process(self):
        run_manager = RunManager()
        command_executor = CommandExecutor(run_manager)
        with tempfile.TemporaryDirectory() as tmpdir, patch(
            "backend.core.windows_job.WindowsJob._resume_initial_thread",
            side_effect=OSError("resume failed"),
        ):
            started = await command_executor.start(
                conversation_id="conv_1",
                command="echo should-not-run",
                cwd=tmpdir,
            )
            run_id = started["run_id"]
            await asyncio.wait_for(command_executor._tasks[run_id], timeout=5)
            result = command_executor.snapshot(run_id)
            self.assertEqual(result["status"], "failed")
            self.assertIn("resume failed", result["error"])
            self.assertNotIn(run_id, command_executor._processes)
            self.assertNotIn(run_id, command_executor._jobs)
            self.assertEqual(await command_executor.close(timeout=5), ())
            await run_manager.close()

    async def test_close_kills_process_when_stop_persistence_fails(self):
        class FailingStopRepository(MemoryRunRepository):
            def __init__(self):
                super().__init__()
                self.fail_run_id = None

            def request_stop(self, run_id):
                if run_id == self.fail_run_id:
                    raise OSError("stop persistence unavailable")
                return super().request_stop(run_id)

        with tempfile.TemporaryDirectory() as tmpdir:
            repository = FailingStopRepository()
            run_manager = RunManager(repository=repository)
            command_executor = CommandExecutor(run_manager)
            started = await command_executor.start(
                conversation_id="conv_1",
                command=f'{sys.executable} -c "import time; time.sleep(30)"',
                cwd=tmpdir,
            )
            run_id = started["run_id"]
            async with asyncio.timeout(5):
                while run_id not in command_executor._processes:
                    await asyncio.sleep(0.01)
            process = command_executor._processes[run_id]
            repository.fail_run_id = run_id

            self.assertEqual(await command_executor.close(timeout=5), ())

            self.assertIsNotNone(process.returncode)
            self.assertEqual(
                run_manager.get_run(run_id)["status"],
                RunStatus.CANCELLED.value,
            )
            await run_manager.close()

    async def test_close_reports_unresolved_when_terminal_persistence_fails(self):
        class FailingFinishRepository(MemoryRunRepository):
            def __init__(self):
                super().__init__()
                self.fail_run_id = None

            def commit_records(self, run_id, rows):
                if run_id == self.fail_run_id:
                    raise OSError("finish persistence unavailable")
                return super().commit_records(run_id, rows)

        with tempfile.TemporaryDirectory() as tmpdir:
            repository = FailingFinishRepository()
            run_manager = RunManager(repository=repository)
            command_executor = CommandExecutor(run_manager)
            started = await command_executor.start(
                conversation_id="conv_1",
                command=f'{sys.executable} -c "import time; time.sleep(30)"',
                cwd=tmpdir,
            )
            run_id = started["run_id"]
            async with asyncio.timeout(5):
                while run_id not in command_executor._processes:
                    await asyncio.sleep(0.01)
            process = command_executor._processes[run_id]
            producer = command_executor._tasks[run_id]
            repository.fail_run_id = run_id

            self.assertEqual(
                await command_executor.close(timeout=0.5),
                (run_id,),
            )

            producer_result, = await asyncio.wait_for(
                asyncio.gather(producer, return_exceptions=True),
                timeout=5,
            )
            self.assertIsNotNone(process.returncode)
            self.assertIsInstance(producer_result, OSError)
            self.assertNotIn(run_id, command_executor._processes)
            self.assertNotIn(run_id, command_executor._tasks)
            self.assertEqual(
                run_manager.get_run(run_id)["status"],
                RunStatus.STOPPING.value,
            )
            repository.fail_run_id = None
            terminal = run_manager.journal.read_rows("conv_1", run_id)[-1][2]
            await run_manager.finish_run(
                run_id,
                terminal["status"],
                terminal.get("error"),
            )
            await run_manager.close()

    async def test_close_remembers_terminal_failure_after_command_task_is_gone(self):
        class FailingFinishRepository(MemoryRunRepository):
            def __init__(self):
                super().__init__()
                self.fail_run_id = None

            def commit_records(self, run_id, rows):
                if run_id == self.fail_run_id:
                    raise OSError("finish persistence unavailable")
                return super().commit_records(run_id, rows)

        with tempfile.TemporaryDirectory() as tmpdir:
            repository = FailingFinishRepository()
            run_manager = RunManager(repository=repository)
            command_executor = CommandExecutor(run_manager)
            started = await command_executor.start(
                conversation_id="conv_1",
                command=f'{sys.executable} -c "import time; time.sleep(0.2)"',
                cwd=tmpdir,
            )
            run_id = started["run_id"]
            repository.fail_run_id = run_id
            producer = command_executor._tasks[run_id]
            await asyncio.gather(producer, return_exceptions=True)
            await asyncio.sleep(0)

            self.assertNotIn(run_id, command_executor._processes)
            self.assertNotIn(run_id, command_executor._tasks)
            self.assertIn(run_id, command_executor._undrained_run_ids)
            self.assertEqual(
                await command_executor.close(timeout=0.2),
                (run_id,),
            )
            repository.fail_run_id = None
            terminal = run_manager.journal.read_rows("conv_1", run_id)[-1][2]
            await run_manager.finish_run(
                run_id,
                terminal["status"],
                terminal.get("error"),
            )
            await run_manager.close()

    async def test_model_started_background_command_is_not_stopped_with_creator_stream(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            run_manager = RunManager(journal=RunJournal(tmpdir))
            command_executor = CommandExecutor(run_manager)
            parent = await run_manager.create_run(
                conversation_id="conv_1",
                kind=RunKind.CHAT,
                anchor_node_id="node_1",
                target_node_id="node_2",
                metadata=CHAT_METADATA,
            )

            tool = RunCommandTool(CodeToolConfig.from_dict({
                "workspace_roots": [tmpdir],
                "shell_initial_wait_seconds": 0.01,
            }))
            result = await tool.execute(
                command=f"{sys.executable} -c \"import time; time.sleep(0.2); print('still-running')\"",
                cwd=tmpdir,
                _runtime_context={
                    "conversation_id": "conv_1",
                    "anchor_node_id": "node_1",
                    "node_id": "node_2",
                    "run_id": parent.run_id,
                    "run_kind": "chat",
                    "command_executor": command_executor,
                },
            )

            child = next(run for run in run_manager.list_runs("conv_1") if run["kind"] == RunKind.COMMAND.value)
            self.assertIn(child["run_id"], result)
            self.assertEqual(child["created_by_run_id"], parent.run_id)
            self.assertIsNone(child["cancellation_parent_run_id"])

            stopped = await stop_run_tree(
                parent.run_id,
                run_manager=run_manager,
                command_executor=command_executor,
            )
            await command_executor.wait(child["run_id"], timeout=5)

            self.assertIn(parent.run_id, stopped)
            self.assertNotIn(child["run_id"], stopped)
            self.assertEqual(run_manager.get_run(child["run_id"])["status"], RunStatus.COMPLETED.value)


if __name__ == "__main__":
    unittest.main()
