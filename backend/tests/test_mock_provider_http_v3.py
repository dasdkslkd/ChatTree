from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing, contextmanager
import json
import os
import shutil
import subprocess
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import time
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api.errors import RequestBoundaryMiddleware, install_error_handlers
from backend.api.router import api_v1_router
from backend.api.routes.run_control import schedule_conversation_cleanup
from backend.core.agents import AgentMailbox, SubagentExecutor
from backend.core.capabilities.registry import CapabilityRegistry
from backend.core.capabilities.skill_loader import load_skill_file
from backend.core.capabilities.types import AgentDefinition, CapabilitySource
from backend.core.chat.canonical_reader import prune_summaries_by_node, tool_history_by_node
from backend.core.chat.chat_manager import ChatManager
from backend.core.command_runtime import CommandExecutor
from backend.core.config.config import Config, DEFAULT_MODEL_TRANSPORT, cfg
from backend.core.config.types import StreamStatus
from backend.core.model.model_manager import ModelManager
from backend.core.persistence import (
    ChatRepository,
    SQLitePersistence,
    SQLitePlanRepository,
    SQLiteRunRepository,
    SQLiteTaskRepository,
)
from backend.core.plans import PlanLedger
from backend.core.runs import (
    ProducerRegistry,
    RunKind,
    RunManager,
    RunStartCoordinator,
    RunStatus,
    canonical_run_record,
)
from backend.core.server.admission import MutationAdmission
from backend.core.storage.chat_storage import ChatStorage
from backend.core.storage.prompt_storage import PromptStorage
from backend.core.tasks import ActiveTaskService
from backend.core.tools.orchestrator import ToolOrchestrator
from backend.core.tools.code.read_file import ReadFileTool
from backend.core.tools.security.approval import ApprovalManager
from backend.core.tools.security.logical_sandbox import LogicalSandbox
from backend.core.tools.security.permissions import PermissionEngine
from backend.core.tools.tool_manager import ToolManager
from backend.core.transcript import TranscriptAssembler
from backend.core.workflows import WorkflowManager


TERMINAL_STATUSES = {"completed", "failed", "cancelled", "interrupted"}


def test_mock_provider_shell_explicit_background_allows_other_tools_before_completion(http_v3_runtime, monkeypatch):
    from mock_provider.scripts import Content, Finish, SCENARIOS, ToolCall, VerifyToolResult

    runtime = http_v3_runtime
    runtime.tool_manager._command_tools_config["shell_initial_wait_seconds"] = 900
    (runtime.home / "marker.txt").write_text("marker", encoding="utf-8")
    command = (
        f'{"& " if os.name == "nt" else ""}"{sys.executable}" -c '
        '"from pathlib import Path; import time; p=Path(\'release\'); '
        'exec(\'while not p.exists(): time.sleep(0.01)\'); print(\'background-done\')"'
    )
    scenario = "test_shell_explicit_background_mock"
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [ToolCall("shell", json.dumps({"command": command, "background": True})), Finish("tool_calls")],
        1: [VerifyToolResult("command_run_id"), ToolCall("glob", '{"pattern":"marker.txt"}'), Finish("tool_calls")],
        2: [VerifyToolResult("marker.txt"), ToolCall("edit", '{"operation":"create","path":"release","content":"go"}'), Finish("tool_calls")],
        3: [ToolCall("wait_command", '{"command_run_id":"{command_run_id}","timeout_seconds":5}'), Finish("tool_calls")],
        4: [VerifyToolResult("background-done"), Content("直接后台启动验收完成。"), Finish("stop")],
    })
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, scenario, scenario, permission_mode="full_allow")
    assert _wait_finished(runtime, run["run_id"], timeout=12)["status"] == "completed"
    records = _records(runtime, run["run_id"])
    calls = [call for record in records if record["record_type"] == "message_committed" for call in record.get("tool_calls", [])]
    assert [record["name"] for record in calls] == ["shell", "glob", "edit", "wait_command"]
    assert [record["ref"] for record in records if record["record_type"] == "tool_execution_started"] == [call["ref"] for call in calls]
    results = [json.loads(record["output"]) for record in records if record["record_type"] == "tool_result_committed"]
    command_run_id = results[0]["command_run_id"]
    assert results[0] == {"command_run_id": command_run_id}
    assert results[1]["files"] == ["marker.txt"]
    assert results[-1]["stdout"].strip() == "background-done"
    child = _wait_finished(runtime, command_run_id)
    assert child["created_by_run_id"] == run["run_id"]
    assert child["cancellation_parent_run_id"] is None
    assert child["metadata"]["shell_auto_backgrounded"] is True
    assert child["metadata"]["result_observed_at"] is not None
    requests = runtime.mock_state.snapshot()["requests"]
    assert len(requests) == 5
    schema = next(tool["function"] for tool in requests[0]["tools"] if tool["function"]["name"] == "shell")
    background = schema["parameters"]["properties"]["background"]
    assert background["type"] == "boolean"
    assert "background" not in schema["parameters"]["required"]
    assert "perform other tasks while waiting" in background["description"]
    assert runtime.mock_state.errors == 0


def test_mock_provider_glob_scans_only_requested_prefix_and_preserves_visibility_flags(http_v3_runtime, monkeypatch):
    from backend.core.tools.code import ripgrep
    from mock_provider.scripts import Content, Finish, SCENARIOS, ToolCall, VerifyToolResult

    runtime = http_v3_runtime
    target = runtime.home / "artist-sync"
    target.mkdir()
    (target / "config.pixiv-following.json").write_text("{}", encoding="utf-8")
    (target / "download.py").write_text("needle", encoding="utf-8")
    (target / ".hidden.json").write_text("{}", encoding="utf-8")
    (target / "ignored.json").write_text("{}", encoding="utf-8")
    (runtime.home / ".gitignore").write_text("artist-sync/ignored.json\n", encoding="utf-8")
    unrelated = runtime.home / "unrelated"
    unrelated.mkdir()
    for index in range(50):
        (unrelated / f"config.noise-{index}.json").write_text("{}", encoding="utf-8")
    original_popen = ripgrep.subprocess.Popen
    scans = []

    def popen(argv, **kwargs):
        if "--files" in argv or "--files-with-matches" in argv:
            scans.append((argv, kwargs["cwd"]))
        return original_popen(argv, **kwargs)

    monkeypatch.setattr(ripgrep.subprocess, "Popen", popen)
    arguments = {"patterns": ["artist-sync/*.json", "artist-sync/*.py"], "sort": "path"}
    scenario = "test_glob_scan_prefix_mock"
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [ToolCall("glob", json.dumps(arguments)), Finish("tool_calls")],
        1: [VerifyToolResult("config.pixiv-following.json"), ToolCall("glob", json.dumps({**arguments, "include_hidden": True, "respect_gitignore": False})), Finish("tool_calls")],
        2: [VerifyToolResult("ignored.json"), ToolCall("grep", '{"pattern":"needle","glob":"artist-sync/*.py","output":"files"}'), Finish("tool_calls")],
        3: [Content("限定范围查找验收完成。"), Finish("stop")],
    })
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, scenario, scenario)
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    results = [json.loads(record["output"]) for record in _records(runtime, run["run_id"]) if record["record_type"] == "tool_result_committed"]
    assert results[0]["files"] == ["artist-sync/config.pixiv-following.json", "artist-sync/download.py"]
    assert results[0]["scanned_entries"] == 3
    assert results[1]["files"] == ["artist-sync/.hidden.json", "artist-sync/config.pixiv-following.json", "artist-sync/download.py", "artist-sync/ignored.json"]
    assert results[1]["scanned_entries"] == 4
    assert results[2]["files"] == ["artist-sync/download.py"]
    assert len(scans) == 3
    assert all(argv[-1] == "artist-sync" and cwd == str(runtime.home) for argv, cwd in scans[:2])
    assert scans[2][0][-1] == "." and scans[2][1] == str(runtime.home)
    requests = runtime.mock_state.snapshot()["requests"]
    assert len(requests) == 4
    for name in ("glob", "grep"):
        schema = next(tool["function"] for tool in requests[0]["tools"] if tool["function"]["name"] == name)
        properties = schema["parameters"]["properties"]
        assert "Disabled by default" in properties["include_hidden"]["description"]
        assert "Enabled by default" in properties["respect_gitignore"]["description"]
    assert runtime.mock_state.errors == 0


@pytest.mark.parametrize("include_hidden,respect_gitignore", [(False, True), (True, True), (False, False), (True, False)])
@pytest.mark.parametrize("git_repository", [False, True])
@pytest.mark.parametrize("pattern", ["**/*.txt", "scope/**/*.txt"])
def test_mock_provider_file_visibility_flag_matrix(http_v3_runtime, monkeypatch, include_hidden, respect_gitignore, git_repository, pattern):
    from mock_provider.scripts import Content, Finish, SCENARIOS, ToolCall, VerifyToolResult

    runtime = http_v3_runtime
    files = {
        "scope/a.txt": (False, False),
        "scope/n/a.txt": (False, False),
        "scope/.h.txt": (True, False),
        "scope/.d/h.txt": (True, False),
        "scope/i.txt": (False, True),
        "scope/drop/x.txt": (False, True),
        "scope/.d/i.txt": (True, True),
        "scope/n/x.txt": (False, True),
    }
    for name in files:
        target = runtime.home / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("needle", encoding="utf-8")
    (runtime.home / ".gitignore").write_text("scope/i.txt\nscope/drop/\nscope/.d/i.txt\n", encoding="utf-8")
    (runtime.home / "scope/n/.gitignore").write_text("x.txt\n", encoding="utf-8")
    if git_repository:
        (runtime.home / ".git").mkdir()
    expected = sorted(name for name, (hidden, ignored) in files.items() if (include_hidden or not hidden) and (not respect_gitignore or not ignored))
    flags = {"include_hidden": include_hidden, "respect_gitignore": respect_gitignore}
    scenario = "test_file_visibility_matrix_mock"
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [ToolCall("glob", json.dumps({"pattern": pattern, "sort": "path", **flags})), ToolCall("grep", json.dumps({"pattern": "needle", "glob": pattern, "output": "files", **flags})), Finish("tool_calls")],
        1: [VerifyToolResult("scope/a.txt"), Content("文件可见性检查完成。"), Finish("stop")],
    })
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, scenario, scenario)
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    results = sorted((record for record in _records(runtime, run["run_id"]) if record["record_type"] == "tool_result_committed"), key=lambda record: record["ref"])
    observed = {name: sorted(json.loads(record["output"])["files"]) for name, record in zip(("glob", "grep"), results)}
    requests = runtime.mock_state.snapshot()["requests"]
    assert len(requests) == 2
    assert len([message for message in requests[1]["messages"] if message["role"] == "tool"]) == 2
    assert runtime.mock_state.errors == 0
    print(json.dumps({"pattern": pattern, "git_repository": git_repository, **flags, "expected": expected, "observed": observed}, ensure_ascii=False))
    native = subprocess.run([shutil.which("rg"), "--no-config", "--no-require-git", "--files-with-matches", "--glob", pattern,
                             *(["--hidden"] if include_hidden else []), *([] if respect_gitignore else ["--no-ignore"]), "--", "needle", "."],
                            cwd=runtime.home, capture_output=True, text=True, encoding="utf-8", check=True)
    native_files = sorted(line.replace("\\", "/").removeprefix("./") for line in native.stdout.splitlines())
    assert observed == {"glob": expected, "grep": native_files}


@pytest.mark.skipif(os.name != "nt", reason="requires Windows hidden attributes")
@pytest.mark.parametrize("include_hidden", [False, True])
@pytest.mark.parametrize("output", ["files", "content", "count"])
def test_mock_provider_windows_hidden_attributes(http_v3_runtime, monkeypatch, include_hidden, output):
    import ctypes
    from mock_provider.scripts import Content, Finish, SCENARIOS, ToolCall, VerifyToolResult

    runtime = http_v3_runtime
    files = ["visible.txt", "secret.txt", "secret-dir/child.txt"]
    for name in files:
        target = runtime.home / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("needle", encoding="utf-8")
    for name in ("secret.txt", "secret-dir"):
        target = runtime.home / name
        assert ctypes.windll.kernel32.SetFileAttributesW(str(target), 2)
        assert target.stat().st_file_attributes & 2
    expected = sorted(files if include_hidden else ["visible.txt"])
    scenario = "test_windows_hidden_attributes_mock"
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [ToolCall("glob", json.dumps({"pattern": "**/*.txt", "sort": "path", "include_hidden": include_hidden})), ToolCall("grep", json.dumps({"pattern": "needle", "glob": "**/*.txt", "include_hidden": include_hidden, "output": output})), Finish("tool_calls")],
        1: [VerifyToolResult("visible.txt"), Content("系统隐藏属性检查完成。"), Finish("stop")],
    })
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, scenario, scenario)
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    results = sorted((record for record in _records(runtime, run["run_id"]) if record["record_type"] == "tool_result_committed"), key=lambda record: record["ref"])
    payloads = {name: json.loads(record["output"]) for name, record in zip(("glob", "grep"), results)}
    grep_files = payloads["grep"]["files"] if output == "files" else [item["path"] for item in payloads["grep"]["matches" if output == "content" else "counts"]]
    observed = {"glob": sorted(payloads["glob"]["files"]), "grep": sorted(grep_files)}
    print(json.dumps({"include_hidden": include_hidden, "expected": expected, "observed": observed}, ensure_ascii=False))
    assert runtime.mock_state.errors == 0
    native = subprocess.run([shutil.which("rg"), "--no-config", "--no-require-git", "--files-with-matches", "--glob", "**/*.txt", *(["--hidden"] if include_hidden else []), "--", "needle", "."], cwd=runtime.home, capture_output=True, text=True, encoding="utf-8", check=True)
    native_files = sorted(line.replace("\\", "/").removeprefix("./") for line in native.stdout.splitlines())
    assert observed == {"glob": expected, "grep": native_files}


def test_binding_notification_starts_model_only_reply_once(http_v3_runtime):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime, "通知绑定后自动回复")
    source = _start_run(runtime, conversation, "test_sleep sleep=0", "notification-source")
    assert _wait_finished(runtime, source["run_id"])["status"] == "completed"
    node_id = source["target_node_id"]
    created = runtime.client.post(
        f"/api/v1/conversations/{conversation['id']}/task-notifications",
        json={
            "source_run_id": source["run_id"],
            "source_run_kind": "subagent",
            "summary": "检查后台结果",
            "content": "后台结果为 42。",
            "notification_id": "notification-auto-reply",
        },
    )
    assert created.status_code == 200

    path = f"/api/v1/conversations/{conversation['id']}/task-notifications/notification-auto-reply/bind"
    missing = runtime.client.post(path, json={"delivery_node_id": "missing-node"})
    assert missing.status_code == 404
    assert runtime.client.get(
        f"/api/v1/conversations/{conversation['id']}/task-notifications"
    ).json()["notifications"][0]["status"] == "unbound"
    bound = runtime.client.post(path, json={"delivery_node_id": node_id})
    assert bound.status_code == 200
    notification = bound.json()["notification"]
    assert notification["delivery_node_id"] == node_id
    assert notification["status"] == "delivered"
    delivery_run_id = notification["delivery_run_id"]
    delivery = _wait_finished(runtime, delivery_run_id)
    assert delivery["status"] == "completed"
    assert delivery["anchor_node_id"] == node_id
    assert delivery["target_node_id"] != node_id

    model_input = next(record for record in _records(runtime, delivery_run_id)
                       if record["record_type"] == "message_committed" and record["role"] == "user")
    assert model_input["audience"] == "model"
    requests = runtime.mock_state.snapshot()["requests"]
    assert "后台结果为 42。" in next(message for message in reversed(requests[-1]["messages"])
                                       if message["role"] == "user")["content"]
    items = TranscriptAssembler(runtime.persistence).snapshot(
        conversation["id"], delivery["target_node_id"],
    )["items"]
    assert not any(item["type"] == "user_message" and "后台结果为 42。" in item["content"] for item in items)
    assert any(item["type"] == "assistant_answer" for item in items)

    repeated = runtime.client.post(path, json={"delivery_node_id": node_id})
    assert repeated.status_code == 200
    assert repeated.json()["notification"]["delivery_run_id"] == delivery_run_id
    assert len(runtime.run_manager.list_runs(conversation["id"])) == 2


@pytest.mark.parametrize("rounds", [3, 30])
def test_http_long_transcript_preserves_tool_history_and_final_snapshot(
    http_v3_runtime, monkeypatch, rounds,
):
    from backend.core.transcript import TranscriptPatchSession

    runtime = http_v3_runtime
    runtime.mock_state.config.update(chunk_size=8, inter_chunk_delay_ms=0)
    (runtime.home / "hello.txt").write_text("LONG_TRANSCRIPT_SENTINEL\n" * 12, encoding="utf-8")
    timings = []
    original_build = TranscriptPatchSession._build_patch

    def measured_build(session, **kwargs):
        started = time.thread_time()
        patch = original_build(session, **kwargs)
        timings.append(time.thread_time() - started)
        return patch

    monkeypatch.setattr(TranscriptPatchSession, "_build_patch", measured_build)
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, f"test_long_transcript rounds={rounds}", "long-transcript")
    items = []
    patch_count = 0
    wire_bytes = 0
    peak_tools = 0
    started = time.perf_counter()
    with runtime.client.stream("GET", f"/api/v1/runs/{run['run_id']}/events") as response:
        assert response.status_code == 200
        done = False
        for line in response.iter_lines():
            if not line.startswith("data: "):
                continue
            wire_bytes += len(line.encode("utf-8"))
            if line == "data: [DONE]":
                done = True
                break
            patch = json.loads(line[6:])
            if patch["type"] != "transcript_patch":
                continue
            patch_count += 1
            if patch["reset"]:
                items = []
            for operation in patch["operations"]:
                if operation["op"] == "append_text":
                    item = next(item for item in items if item["id"] == operation["id"])
                    block = next(block for block in item["blocks"] if block["id"] == operation["block_id"])
                    block["content"] += operation["text"]
                    continue
                item_id = operation["id"] if operation["op"] == "remove" else operation["item"]["id"]
                items = [item for item in items if item["id"] != item_id]
                if operation["op"] == "upsert":
                    items.insert(operation["index"], operation["item"])
            peak_tools = max(peak_tools, sum(
                block["type"] == "tool_call"
                for item in items if item["type"] == "assistant_process"
                for block in item["blocks"]
            ))
        assert done
    records = _records(runtime, run["run_id"])
    assert runtime.run_manager.get_run(run["run_id"])["status"] == "completed"
    assert [record["ref"] for record in records if record["record_type"] == "tool_execution_started"] == list(range(rounds * 10))
    assert sorted(record["ref"] for record in records if record["record_type"] == "tool_result_committed") == list(range(rounds * 10))
    assert peak_tools == rounds * 10
    assert next(item["content"] for item in items if item["type"] == "assistant_answer") == "长任务流式验收完成。" * 256
    assert runtime.mock_state.stream_request_count == rounds + 1
    assert runtime.mock_state.errors == 0
    reloaded = TranscriptAssembler(runtime.persistence).snapshot(conversation["id"], run["target_node_id"])["items"]
    assert items == reloaded
    metrics = {
        "rounds": rounds, "tools": peak_tools, "patches": patch_count,
        "wire_bytes": wire_bytes, "projection_cpu_seconds": sum(timings),
        "projection_calls": len(timings), "elapsed_seconds": time.perf_counter() - started,
    }
    (runtime.home / "long-transcript-metrics.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    print(json.dumps(metrics))


@pytest.fixture()
def http_v3_runtime(tmp_path: Path, mock_server):
    with _open_http_v3_runtime(tmp_path, mock_server) as runtime:
        yield runtime


@contextmanager
def _open_http_v3_runtime(tmp_path: Path, mock_server):
    base_url, mock_state = mock_server
    previous_config = cfg.data
    runtime_config = {
        "provider": {
            "mock": {
                "name": "Mock",
                "base_url": base_url,
                "api_key": "mock",
                "models": ["mock-model", "kimi-k2.6"],
                "enabled": True,
            },
        },
        "default_provider": "mock",
        "default_model": "mock-model",
        "default_reasoning_effort": None,
        "default_thinking_enabled": None,
        "context_window": None,
        "model_transport": {
            **DEFAULT_MODEL_TRANSPORT,
            "connect_timeout_seconds": 2.0,
            "first_event_timeout_seconds": 5.0,
            "stream_idle_timeout_seconds": 5.0,
            "retry_base_delay_seconds": 0.0,
            "retry_max_delay_seconds": 0.0,
            "retry_jitter_fraction": 0.0,
            "max_stream_retries": 1,
        },
        "dev_environment": {},
        "projects": {},
        "memory": {"enabled": False},
        "tools": {
            "enabled": True,
            "max_result_length": 512,
            "max_round_result_length": 2048,
            "web_search": {"enabled": False},
            "code": {
                "enabled": True,
                "workspace_roots": [str(tmp_path)],
            },
            "command": {
                "enabled": True,
                "shell_initial_wait_seconds": 2.0,
            },
        },
    }
    config_manager = Config(
        str(tmp_path / "config.json"),
        load_from_disk=False,
    )
    config_manager.data = runtime_config
    cfg.data = config_manager.data

    home = tmp_path / "home"
    persistence = SQLitePersistence(home)
    persistence.initialize()
    chat_repository = ChatRepository(persistence)
    task_repository = SQLiteTaskRepository(persistence)
    run_repository = SQLiteRunRepository(persistence, task_repository=task_repository)
    run_manager = RunManager(repository=run_repository)
    producer_registry = ProducerRegistry.for_run_manager(run_manager)
    coordinator = RunStartCoordinator(run_manager, producer_registry)
    plan_ledger = PlanLedger(repository=SQLitePlanRepository(persistence))
    task_service = ActiveTaskService(repository=task_repository)
    task_service.run_manager = run_manager
    run_manager.task_service = task_service

    tool_manager = ToolManager(runtime_config, chat_repository=chat_repository)
    from backend.core.tools.task_tools import register_task_tools
    register_task_tools(tool_manager, task_service)
    approval_manager = ApprovalManager()
    command_executor = CommandExecutor(run_manager, task_service=task_service)
    tool_manager.command_executor = command_executor
    chat_manager = ChatManager(
        ModelManager(),
        ChatStorage(str(home / "conversations")),
        PromptStorage(str(home / "prompts")),
        tool_manager,
        task_service=task_service,
        plan_ledger=plan_ledger,
        chat_repository=chat_repository,
        run_manager=run_manager,
    )
    capability_registry = CapabilityRegistry()
    chat_manager.capability_registry = capability_registry
    chat_manager.tool_orchestrator = ToolOrchestrator(
        tool_manager=tool_manager,
        permission_engine=PermissionEngine.default(),
        approval_manager=approval_manager,
        logical_sandbox=LogicalSandbox.for_config(runtime_config, tmp_path),
        run_manager=run_manager,
    )
    mailbox = AgentMailbox()
    subagent_executor = SubagentExecutor(
        chat_manager=chat_manager,
        run_manager=run_manager,
        capability_registry=capability_registry,
        mailbox=mailbox,
        run_start_coordinator=coordinator,
        producer_registry=producer_registry,
    )
    workflow_manager = WorkflowManager(
        run_manager=run_manager,
        subagent_executor=subagent_executor,
        mailbox=mailbox,
        run_start_coordinator=coordinator,
        producer_registry=producer_registry,
    )
    transcript_assembler = TranscriptAssembler(persistence)

    app = FastAPI()
    install_error_handlers(app)
    app.add_middleware(RequestBoundaryMiddleware)
    app.include_router(api_v1_router)
    app.state.config_manager = config_manager
    app.state.persistence = persistence
    app.state.chat_repository = chat_repository
    app.state.transcript_assembler = transcript_assembler
    app.state.chat_manager = chat_manager
    app.state.tool_manager = tool_manager
    app.state.approval_manager = approval_manager
    app.state.run_manager = run_manager
    app.state.producer_registry = producer_registry
    app.state.run_start_coordinator = coordinator
    app.state.plan_ledger = plan_ledger
    app.state.task_service = task_service
    app.state.command_executor = command_executor
    app.state.subagent_executor = subagent_executor
    app.state.workflow_manager = workflow_manager
    app.state.mutation_admission = MutationAdmission()
    app.state.conversation_cleanup_task = None
    run_manager.add_finish_listener(lambda _run: schedule_conversation_cleanup(app))

    with TestClient(app) as client:
        client.portal.call(tool_manager.init)
        yield SimpleNamespace(
            app=app,
            client=client,
            home=home,
            persistence=persistence,
            run_repository=run_repository,
            run_manager=run_manager,
            chat_manager=chat_manager,
            approval_manager=approval_manager,
            tool_manager=tool_manager,
            mock_state=mock_state,
        )

        async def close_runtime():
            coordinator_report = await coordinator.close(timeout=1)
            producer_registry.begin_close()
            command_report = await command_executor.close(timeout=1)
            producer_report = await producer_registry.close(timeout=1)
            await run_manager.close()
            await tool_manager.close()
            return coordinator_report, command_report, producer_report

        reports = client.portal.call(close_runtime)
        assert reports == ((), (), ())
    cfg.data = previous_config


def _create_conversation(runtime, title: str = "Mock Provider P0") -> dict:
    response = runtime.client.post(
        "/api/v1/conversations",
        json={
            "title": title,
            "workspace": {
                "cwd": str(runtime.home),
                "workspace_roots": [str(runtime.home)],
            },
        },
    )
    assert response.status_code == 200
    return response.json()


def _start_run(
    runtime,
    conversation: dict,
    content: str,
    key: str,
    *,
    parent_node_id: str | None = None,
    permission_mode: str | None = "default",
    model_id: str = "mock-model",
    focus_new_node: bool = True,
    expected_created: bool = True,
) -> dict:
    payload = {
        "content": content,
        "parent_node_id": parent_node_id or conversation["current_node_id"],
        "provider_id": "mock",
        "model_id": model_id,
        "focus_new_node": focus_new_node,
    }
    if permission_mode is not None:
        payload["tool_permission_mode"] = permission_mode
    response = runtime.client.post(
        f"/api/v1/conversations/{conversation['id']}/messages/runs",
        headers={"Idempotency-Key": key},
        json=payload,
    )
    assert response.status_code == (202 if expected_created else 200)
    assert response.json()["created"] is expected_created
    return response.json()


def _wait_value(getter, *, timeout: float = 8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = getter()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("等待可观察状态超时")


def _wait_finished(runtime, run_id: str, *, timeout: float = 8.0) -> dict:
    return _wait_value(
        lambda: (
            payload
            if (
                (response := runtime.client.get(f"/api/v1/runs/{run_id}"))
                .status_code
                == 200
                and (payload := response.json())["status"] in TERMINAL_STATUSES
            )
            else None
        ),
        timeout=timeout,
    )

@pytest.mark.parametrize(("change", "source", "expected"), [
    ("none", "test1", "这是 test1 的固定回答。"),
    ("rename", "test9 排查标题生成失败", None),
    ("delete", "test1", None),
    ("none", "test9 🚀排查标题生成失败后如何保留首条用户输入", "test9 🚀排查标题生成失败后如何保留"),
    ("none", "test6 🚀排查标题生成失败后如何保留首条用户输入", "test6 🚀排查标题生成失败后如何保留"),
])
def test_generated_conversation_title_is_independent_and_only_fills_an_untitled_conversation(
    http_v3_runtime, monkeypatch, change, source, expected,
):
    runtime = http_v3_runtime
    client = runtime.client
    # 独立的标题供应商可使用本地接口和非智谱模型，无需密钥。
    provider_id = "local-titles"
    model_id = {"rename": "kimi-k2.6", "delete": "gpt-5.4"}.get(change, "small-title-model")
    cfg.data["provider"][provider_id] = {
        **cfg.data["provider"]["mock"], "name": "标题模型", "models": [model_id], "api_key": "",
        "api_format": "openai_chat_completions",
    }
    selection = {"enabled": True, "provider_id": provider_id, "model_id": model_id}
    response = client.put("/api/v1/config", json={"conversation_title_model": selection})
    assert response.status_code == 200
    assert client.get("/api/v1/config").json()["conversation_title_model"] == selection
    conversation = _create_conversation(runtime, title="")
    conversation_id = conversation["id"]
    path = f"/api/v1/conversations/{conversation_id}"
    repository = runtime.chat_manager.chat_repository
    provider = runtime.chat_manager.model_manager.get_model(provider_id, model_id, is_async=True)
    generate_stream = provider.generate_response_stream
    title_ready = threading.Event()
    release_title = threading.Event()

    async def gate_title(*args, **kwargs):
        assert kwargs["thinking_enabled"] is (False if model_id == "kimi-k2.6" else None)
        assert kwargs["reasoning_effort"] == ("low" if model_id == "gpt-5.4" else None)
        async with aclosing(generate_stream(*args, **kwargs)) as stream:
            async for chunk in stream:
                if chunk["status"] == StreamStatus.COMPLETE or (
                    chunk.get("event_type") == "provider_status" and chunk["payload"]["phase"] == "retry_wait"
                ):
                    title_ready.set()
                    assert await asyncio.to_thread(release_title.wait, 10)
                yield chunk

    monkeypatch.setattr(provider, "generate_response_stream", gate_title)
    with ThreadPoolExecutor() as workers:
        title_request = workers.submit(client.post, f"{path}/title/generate", json={"content": source})
        try:
            assert title_ready.wait(5)
            if change == "none" and source == "test1":
                started = _start_run(runtime, conversation, "test1", "title-independent")
                assert _wait_finished(runtime, started["run_id"])["status"] == "completed"
                assert not title_request.done()
            elif change == "rename":
                stale = runtime.chat_manager.get_conversation(conversation_id)
                stale.metadata["title"] = "过期的标题"
                assert client.patch(path, json={"title": "用户命名"}).status_code == 200
                repository.save(stale)
            elif change == "delete":
                assert client.delete(path).status_code == 200
        finally:
            release_title.set()
        response = title_request.result(timeout=5)
    assert response.status_code == 200
    assert response.json() == {"title": expected}
    title_calls = [call for call in runtime.mock_state.snapshot()["requests"] if call["model"] == model_id]
    assert len(title_calls) == 1
    assert [message["role"] for message in title_calls[0]["messages"]] == ["system", "user"]
    assert title_calls[0]["messages"][-1]["content"] == source
    assert not title_calls[0]["tools"]
    response = client.get(path)
    if change == "delete":
        assert response.status_code == 404
    else:
        assert response.json()["title"] == ("用户命名" if change == "rename" else expected)

    # 切换为不存在的模型不能破坏已保存的组合；关闭后仍保留两项，且不请求上游。
    if change == "none" and source == "test1":
        invalid = {"provider_id": provider_id, "model_id": "unconfigured-model"}
        assert client.put("/api/v1/config", json={"conversation_title_model": invalid}).status_code == 400
        assert client.get("/api/v1/config").json()["conversation_title_model"] == selection
        disabled = {**selection, "enabled": False}
        assert client.put("/api/v1/config", json={"conversation_title_model": disabled}).status_code == 200
        assert Config(runtime.app.state.config_manager.config_path).data["conversation_title_model"] == disabled
        unnamed = _create_conversation(runtime, title="")
        response = client.post(f"/api/v1/conversations/{unnamed['id']}/title/generate", json={"content": "仅保存输入开头"})
        assert response.json() == {"title": "仅保存输入开头"}
        assert len([call for call in runtime.mock_state.snapshot()["requests"] if call["model"] == model_id]) == 1
        assert client.put("/api/v1/config", json={"conversation_title_model": selection}).status_code == 200
        assert client.get("/api/v1/config").json()["conversation_title_model"] == selection


def _stream_events(runtime, run_id: str, *, from_revision: int = 0) -> list[dict]:
    with runtime.client.stream(
        "GET",
        f"/api/v1/runs/{run_id}/events",
        params={"from_revision": from_revision},
    ) as response:
        assert response.status_code == 200
        lines = [line for line in response.iter_lines() if line.startswith("data: ")]
    assert lines[-1] == "data: [DONE]"
    return [
        json.loads(line.removeprefix("data: "))
        for line in lines[:-1]
    ]


def _records(runtime, run_id: str) -> list[dict]:
    return runtime.run_manager.read_records(run_id, 0)


@pytest.mark.parametrize("clarify", [False, True])
def test_plan_feedback_pauses_revises_and_approves_current_submission(http_v3_runtime, monkeypatch, clarify):
    from mock_provider.scripts import Content, Finish, SCENARIOS, ToolCall
    from backend.core.tools.plan_tools import register_plan_tools

    runtime = http_v3_runtime
    register_plan_tools(runtime.tool_manager, runtime.app.state.plan_ledger)
    scenario = "test_plan_feedback"
    runtime.mock_state.config["script"] = scenario
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [ToolCall("enter_plan_mode"), Finish("tool_calls")],
        1: [ToolCall("exit_plan_mode", json.dumps({"plan": "先实现完整信号体系"})), Finish("tool_calls")],
    })
    conversation = _create_conversation(runtime, "计划批注与审批")
    cid = conversation["id"]
    run = _start_run(runtime, conversation, scenario, scenario, permission_mode="auto_approve")
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    assembler = runtime.app.state.transcript_assembler
    node_id = run["target_node_id"]
    first = next(item for item in assembler.snapshot(cid, node_id)["items"] if item["type"] == "plan_approval")
    assert runtime.mock_state.stream_request_count == 2
    with pytest.raises(ValueError, match="active plan session"):
        runtime.client.portal.call(lambda: runtime.app.state.plan_ledger.exit_plan_mode(
            conversation_id=cid, node_id=node_id, run_id=run["run_id"], tool_call_id="replacement-without-review",
        ))
    feedback = "只做早市和午市预案，先完成最小可行版本。"
    revised_plan = ToolCall("exit_plan_mode", json.dumps({
        "plan": "每天早市和午市各生成一次预案，使用模拟账户执行。",
    }))
    steps = [
        ("reject", {"feedback": feedback}, ToolCall("ask_user_question", json.dumps({
            "questions": [{"question": "采用模拟执行还是实盘接口？", "options": []}],
        })) if clarify else revised_plan, "plan_question" if clarify else "plan_approval"),
    ]
    if clarify:
        steps.append(("answer", {"answers": ["先模拟执行"]}, revised_plan, "plan_approval"))
    steps.append(("approve", {}, Content("已接受方案，开始实现。"), None))
    current = first
    for index, (action, body, segment, next_type) in enumerate(steps):
        monkeypatch.setitem(SCENARIOS, scenario, {
            0: [segment, Finish("tool_calls" if next_type else "stop")],
        })
        response = runtime.client.post(
            f"/api/v1/conversations/{cid}/plans/{current['plan_id']}/{action}",
            json={"tool_call_id": current["tool_call_id"], **body},
        )
        assert response.status_code == 200, response.text
        patches = [json.loads(line[6:]) for line in response.text.splitlines()
                   if line.startswith("data: ") and line != "data: [DONE]"]
        assert patches[-1]["terminal"] is True
        assert runtime.mock_state.stream_request_count == 3 + index
        items = assembler.snapshot(cid, node_id)["items"]
        old = next(item for item in items if item["id"] == first["id"])
        assert old["status"] == "rejected"
        assert old["feedback"] == feedback
        assert not runtime.run_manager.list_active(conversation_id=cid)
        request = runtime.mock_state.requests[-1]
        assert all(message.get("tool_call_id") for message in request["messages"] if message["role"] == "tool")
        latest_user = next(message for message in reversed(request["messages"]) if message["role"] == "user")
        assert json.loads(latest_user["content"])["status"] == {"reject": "rejected", "answer": "answered", "approve": "approved"}[action]
        if action == "reject":
            assert json.loads(latest_user["content"])["feedback"] == feedback
            assert any(op.get("item", {}).get("feedback") == feedback for op in patches[0]["operations"])
        if next_type:
            current = next(item for item in reversed(items) if item["type"] == next_type)
            assert runtime.client.portal.call(runtime.app.state.plan_ledger.get_active_or_awaiting, cid) is not None
            assert runtime.chat_manager.get_conversation(cid).nodes[node_id]["tool_permission_mode"] == "plan"
            assert not {"edit", "shell"} & {tool["function"]["name"] for tool in request["tools"]}
        if action == "answer":
            assert next(item for item in items if item["type"] == "plan_question")["answers"] == ["先模拟执行"]
        if next_type == "plan_approval":
            stale = runtime.client.post(
                f"/api/v1/conversations/{cid}/plans/{first['plan_id']}/approve",
                json={"tool_call_id": first["tool_call_id"]},
            )
            assert stale.status_code == 400
            assert runtime.mock_state.stream_request_count == 3 + index
        if action == "approve":
            assert next(item for item in items if item["id"] == current["id"])["status"] == "approved"
            assert runtime.client.portal.call(runtime.app.state.plan_ledger.get_active_or_awaiting, cid) is None
            assert runtime.chat_manager.get_conversation(cid).nodes[node_id]["tool_permission_mode"] == "auto_approve"
            assert next(item for item in items if item["type"] == "assistant_answer")["content"] == "已接受方案，开始实现。"
    assert TranscriptAssembler(runtime.persistence).snapshot(cid, node_id)["items"] == items
    assert runtime.mock_state.errors == 0


def test_explicit_permission_change_cancels_pending_plan_and_persists_mode(http_v3_runtime, monkeypatch):
    from mock_provider.scripts import Content, Finish, SCENARIOS, ToolCall
    from backend.core.tools.plan_tools import register_plan_tools

    runtime = http_v3_runtime
    register_plan_tools(runtime.tool_manager, runtime.app.state.plan_ledger)
    scenario = "test_plan_permission_change"
    runtime.mock_state.config["script"] = scenario
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [ToolCall("enter_plan_mode"), Finish("tool_calls")],
        1: [ToolCall("exit_plan_mode", json.dumps({"plan": "先实现批量导出"})), Finish("tool_calls")],
    })
    conversation = _create_conversation(runtime, "切换权限后继续对话")
    cid = conversation["id"]
    plan_url = f"/api/v1/conversations/{cid}/plans"
    submitted = _start_run(runtime, conversation, "先拟方案", "submit-plan", permission_mode="auto_approve")
    assert _wait_finished(runtime, submitted["run_id"])["status"] == "completed"
    pending = runtime.client.get(f"{plan_url}/current").json()["plan"]
    assert pending["status"] == "awaiting_approval"

    monkeypatch.setitem(SCENARIOS, scenario, {0: [Content("回复当前问题。"), Finish("stop")]})
    parent_id = submitted["target_node_id"]
    for key, mode in [("switch-mode", "modify_only"), ("inherit-mode", None)]:
        run = _start_run(runtime, conversation, "继续讨论用法", key, parent_node_id=parent_id, permission_mode=mode)
        finished = _wait_finished(runtime, run["run_id"])
        parent_id = run["target_node_id"]
        assert finished["status"] == "completed"
        assert finished["metadata"]["permission_mode"] == "modify_only"
        assert _records(runtime, run["run_id"])[0]["context"]["permission_mode"] == "modify_only"
        request = runtime.mock_state.requests[-1]
        assert "Plan mode is waiting for user input" not in str(request["messages"])
        assert {"edit", "shell"} <= {tool["function"]["name"] for tool in request["tools"]}
        assert runtime.client.get(f"{plan_url}/current").json()["plan"] is None

    items = TranscriptAssembler(runtime.persistence).snapshot(cid, parent_id)["items"]
    card = next(item for item in items if item["type"] == "plan_approval")
    assert (card["plan_id"], card["status"], card["plan"]) == (pending["plan_id"], "cancelled", "先实现批量导出")
    stale = runtime.client.post(f"{plan_url}/{card['plan_id']}/approve", json={"tool_call_id": card["tool_call_id"]})
    assert stale.status_code == 400
    assert runtime.mock_state.stream_request_count == 4


@pytest.mark.parametrize("pause_tool", ["ask_user_question", "exit_plan_mode"])
def test_pending_plan_is_scoped_to_its_branch(http_v3_runtime, monkeypatch, pause_tool):
    from mock_provider.scripts import Content, Finish, SCENARIOS, ToolCall
    from backend.core.tools.plan_tools import register_plan_tools

    runtime = http_v3_runtime
    ledger = runtime.app.state.plan_ledger
    register_plan_tools(runtime.tool_manager, ledger)
    scenario = "test_branch_plan"
    runtime.mock_state.config["script"] = scenario
    arguments = {"plan": "实现方案"} if pause_tool == "exit_plan_mode" else {
        "questions": [{"question": "采用哪种执行方式？", "options": []}],
    }
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [ToolCall("enter_plan_mode"), Finish("tool_calls")],
        1: [ToolCall(pause_tool, json.dumps(arguments)), Finish("tool_calls")],
    })
    conversation = _create_conversation(runtime, "计划分支隔离")
    cid = conversation["id"]
    first = _start_run(runtime, conversation, scenario, "old-plan", permission_mode="full_allow")
    assert _wait_finished(runtime, first["run_id"])["status"] == "completed"
    current_url = f"/api/v1/conversations/{cid}/plans/current"
    old_plan = runtime.client.get(current_url).json()["plan"]
    assert old_plan["status"] == ("awaiting_approval" if pause_tool == "exit_plan_mode" else "awaiting_question")
    assert "Plan mode is active:" in str(runtime.mock_state.requests[-1]["messages"])
    with pytest.raises(ValueError, match="awaiting user response"):
        runtime.client.portal.call(lambda: ledger.enter_plan_mode(conversation_id=cid, node_id=first["target_node_id"]))

    monkeypatch.setitem(SCENARIOS, scenario, {0: [Content("普通回复"), Finish("stop")]})
    sibling = _start_run(runtime, conversation, scenario, "sibling", permission_mode="full_allow")
    assert _wait_finished(runtime, sibling["run_id"])["status"] == "completed"
    followup = _start_run(runtime, conversation, scenario, "followup", parent_node_id=sibling["target_node_id"], permission_mode=None)
    assert _wait_finished(runtime, followup["run_id"])["metadata"]["permission_mode"] == "full_allow"
    assert _records(runtime, followup["run_id"])[0]["context"]["permission_mode"] == "full_allow"
    assert "Plan mode is active:" not in str(runtime.mock_state.requests[-1]["messages"])
    assert runtime.client.get(current_url).json()["plan"] is None
    assert not any(item["type"] in {"plan_approval", "plan_question"} for item in
                   runtime.app.state.transcript_assembler.snapshot(cid, followup["target_node_id"])["items"])

    waiting = _start_run(runtime, conversation, scenario, "waiting", parent_node_id=first["target_node_id"],
                         permission_mode=None, focus_new_node=False)
    assert _wait_finished(runtime, waiting["run_id"])["metadata"]["permission_mode"] == "plan"
    request = runtime.mock_state.requests[-1]
    assert f"Plan mode is waiting for user input: {old_plan['status']}" in str(request["messages"])
    assert "Plan mode is active:" not in "\n".join(str(message["content"]) for message in request["messages"] if message["role"] == "system")
    assert not {"edit", "shell"} & {tool["function"]["name"] for tool in request["tools"]}

    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [ToolCall("enter_plan_mode"), Finish("tool_calls")],
        1: [ToolCall("exit_plan_mode", json.dumps({"plan": "新分支方案"})), Finish("tool_calls")],
    })
    fresh = _start_run(runtime, conversation, scenario, "fresh-plan", parent_node_id=followup["target_node_id"], permission_mode=None)
    assert _wait_finished(runtime, fresh["run_id"])["status"] == "completed"
    new_plan = runtime.client.get(current_url).json()["plan"]
    assert new_plan["plan_id"] != old_plan["plan_id"]
    assert new_plan["previous_permission_mode"] == "full_allow"
    assert runtime.client.get(current_url, params={"node_id": first["target_node_id"]}).json()["plan"] == old_plan
    assert runtime.mock_state.errors == 0


def _assert_cancelled_tool_run_closed(
    runtime,
    run: dict,
    conversation_id: str,
    *,
    timeout: float = 12,
) -> list[dict]:
    run_id = run["run_id"]
    finished = _wait_finished(runtime, run_id, timeout=timeout)
    assert finished["status"] == "cancelled"
    assert finished["finished_at"] is not None
    records = _records(runtime, run_id)
    declared_refs = [
        int(call["ref"])
        for record in records
        if record["record_type"] == "message_committed"
        for call in record.get("tool_calls") or []
    ]
    result_refs = [
        int(record["ref"])
        for record in records
        if record["record_type"] == "tool_result_committed"
    ]
    assert sorted(result_refs) == sorted(declared_refs)
    assert len(result_refs) == len(set(result_refs))
    assert records[-1]["record_type"] == "run_finished"
    assert records[-1]["status"] == "cancelled"
    assert not runtime.run_manager.journal.path_for(conversation_id, run_id).exists()
    with runtime.persistence.connect() as connection:
        assert connection.execute(
            "SELECT committed_at FROM runs WHERE id = ?",
            (run_id,),
        ).fetchone()[0] is not None
    active = runtime.client.get(
        "/api/v1/runs/active",
        params={"conversation_id": conversation_id},
    )
    assert active.status_code == 200
    assert run_id not in {item["run_id"] for item in active.json()}
    registry = runtime.app.state.producer_registry
    _wait_value(
        lambda: (
            registry.task_for(run_id) is None
            and run_id not in registry._terminalizers
            and run_id not in registry._pending_terminalizations
        )
    )
    return records


def _start_stop_test_subagent(
    runtime,
    conversation: dict,
    input_data: str,
    *,
    permission_mode: str | None = None,
) -> dict:
    agent_name = "stop-test-agent"
    registry = runtime.chat_manager.capability_registry
    if registry.get_agent(agent_name) is None:
        registry.add_agents([
            AgentDefinition(
                name=agent_name,
                system_prompt="执行测试委派任务。",
                tools=["read", "shell"],
            )
        ])

    async def start() -> dict:
        return await runtime.app.state.subagent_executor.start(
            conversation_id=conversation["id"],
            agent_name=agent_name,
            input_data=input_data,
            parent_node_id=conversation["current_node_id"],
            provider_id="mock",
            model_id="mock-model",
            permission_mode=permission_mode,
            workspace={
                "cwd": str(runtime.home),
                "workspace_roots": [str(runtime.home)],
            },
        )

    return runtime.client.portal.call(start)


async def _disconnect_http_stream(
    app,
    run_manager,
    run_id: str,
    stop_after_events: int,
) -> tuple[int, bytes, int]:
    disconnected = asyncio.Event()
    request_sent = False
    response_status = 0
    body = bytearray()
    data_events = 0
    cursor = 0

    async def receive():
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal response_status, data_events, cursor
        if message["type"] == "http.response.start":
            response_status = int(message["status"])
            return
        chunk = message.get("body") or b""
        body.extend(chunk)
        data_events += chunk.count(b"data: ")
        if data_events >= stop_after_events and not disconnected.is_set():
            cursor = int(run_manager.get_run(run_id)["stream_revision"])
            disconnected.set()

    query = urlencode({"from_revision": 0}).encode("ascii")
    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": f"/api/v1/runs/{run_id}/events",
            "raw_path": f"/api/v1/runs/{run_id}/events".encode("ascii"),
            "query_string": query,
            "root_path": "",
            "headers": [(b"host", b"testserver")],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
            "state": {},
        },
        receive,
        send,
    )
    return response_status, bytes(body), cursor


def test_p0_01_test1_runs_through_production_http_and_reloads_from_v3_sql(
    http_v3_runtime,
):
    runtime = http_v3_runtime
    created = runtime.client.post(
        "/api/v1/conversations",
        json={
            "title": "Mock Provider HTTP V3",
            "workspace": {
                "cwd": str(runtime.home),
                "workspace_roots": [str(runtime.home)],
            },
        },
    )
    assert created.status_code == 200
    conversation = created.json()

    started = runtime.client.post(
        f"/api/v1/conversations/{conversation['id']}/messages/runs",
        headers={"Idempotency-Key": "mock-http-v3-test1"},
        json={
            "content": "test1",
            "parent_node_id": conversation["current_node_id"],
            "provider_id": "mock",
            "model_id": "mock-model",
        },
    )
    assert started.status_code == 202
    run = started.json()
    assert run["created"] is True
    assert runtime.chat_manager.send_message_stream.__func__ is ChatManager.send_message_stream

    events = []
    with runtime.client.stream(
        "GET",
        f"/api/v1/runs/{run['run_id']}/events",
    ) as response:
        assert response.status_code == 200
        lines = [line for line in response.iter_lines() if line.startswith("data: ")]
    assert lines[-1] == "data: [DONE]"
    events.extend(
        json.loads(line.removeprefix("data: "))
        for line in lines[:-1]
    )
    assert any(event["type"] == "transcript_patch" for event in events)
    assert "这是 test1 的固定回答。" in json.dumps(events, ensure_ascii=False)

    finished = runtime.client.get(f"/api/v1/runs/{run['run_id']}")
    assert finished.status_code == 200
    assert finished.json()["status"] == "completed"
    assert not runtime.run_manager.journal.path_for(
        conversation["id"], run["run_id"]
    ).exists()

    transcript = runtime.client.get(
        f"/api/v1/conversations/{conversation['id']}/transcript",
        params={"node_id": run["target_node_id"]},
    )
    assert transcript.status_code == 200
    visible = [
        (item["type"], item.get("content"))
        for item in transcript.json()["items"]
        if item["type"] in {"user_message", "assistant_answer"}
    ]
    assert visible == [
        ("user_message", "test1"),
        ("assistant_answer", "这是 test1 的固定回答。"),
    ]
    assert runtime.mock_state.stream_request_count == 1
    with runtime.persistence.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM run_records WHERE run_id = ?",
            (run["run_id"],),
        ).fetchone()[0] > 0


@pytest.mark.parametrize(
    ("configured_default", "requested_modes", "expected_modes"),
    [
        (None, ("auto_approve", "modify_only"), ("auto_approve", "modify_only")),
        (None, (None,), ("auto_approve",)),
        ("ask_always", (None,), ("ask_always",)),
        (None, ("ask_always", None), ("ask_always", "ask_always")),
        (None, ("full_allow", None), ("full_allow", "full_allow")),
    ],
    ids=["explicit-per-node", "default-auto-approve", "configured-default", "inherit-parent", "full-allow-inherit"],
)
def test_message_permission_mode_persists_through_v3_run_records(
    http_v3_runtime,
    configured_default,
    requested_modes,
    expected_modes,
):
    runtime = http_v3_runtime
    if configured_default is not None:
        runtime.app.state.config_manager.data["tools"]["default_permission_mode"] = configured_default
    conversation = _create_conversation(runtime, "节点权限持久化")
    parent_node_id = conversation["current_node_id"]
    runs = []
    for index, requested_mode in enumerate(requested_modes):
        run = _start_run(
            runtime,
            conversation,
            "test1",
            f"permission-{index}",
            parent_node_id=parent_node_id,
            permission_mode=requested_mode,
        )
        assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
        runs.append(run)
        parent_node_id = run["target_node_id"]

    persistence = SQLitePersistence(runtime.home)
    run_repository = SQLiteRunRepository(persistence)
    nodes = {
        node["id"]: node
        for node in ChatRepository(persistence).list_nodes(conversation["id"])
    }
    for run, expected_mode in zip(runs, expected_modes):
        records = run_repository.read_records(run["run_id"])
        assert records[0]["record_type"] == "run_opened"
        assert records[0]["context"]["permission_mode"] == expected_mode
        assert records[-1]["record_type"] == "run_finished"
        assert nodes[run["target_node_id"]]["tool_permission_mode"] == expected_mode


def test_full_allow_mock_provider_executes_ordinary_recursive_delete_without_approval(
    http_v3_runtime, monkeypatch,
):
    from mock_provider.scripts import Content, Finish, SCENARIOS, ToolCall

    runtime = http_v3_runtime
    target = runtime.home / "ordinary-delete"
    target.mkdir()
    (target / "marker.txt").write_text("delete me", encoding="utf-8")
    command = (
        f"Remove-Item -LiteralPath '{target}' -Recurse -Force"
        if os.name == "nt" else f"rm -rf '{target}'"
    )
    monkeypatch.setitem(SCENARIOS, "test_full_allow_delete", {
        0: [ToolCall("shell", json.dumps({"command": command})), Finish("tool_calls")],
        1: [Content("删除完成。"), Finish("stop")],
    })

    conversation = _create_conversation(runtime, "完全允许普通目录验收")
    run = _start_run(
        runtime, conversation, "test_full_allow_delete", "full-allow-delete",
        permission_mode="full_allow",
    )
    assert _wait_finished(runtime, run["run_id"], timeout=12)["status"] == "completed"
    assert not target.exists()

    records = _records(runtime, run["run_id"])
    assert records[0]["context"]["permission_mode"] == "full_allow"
    assert not any(record["record_type"] == "tool_approval" for record in records)
    assert any(record["record_type"] == "tool_execution_started" for record in records)
    assert any(
        record["record_type"] == "tool_result_committed" and record["status"] == "completed"
        for record in records
    )
    result = next(record for record in records if record["record_type"] == "tool_result_committed")
    assert json.loads(result["output"])["exit_code"] == 0
    node = next(
        node for node in ChatRepository(runtime.persistence).list_nodes(conversation["id"])
        if node["id"] == run["target_node_id"]
    )
    assert node["tool_permission_mode"] == "full_allow"
    assert runtime.mock_state.errors == 0


def test_full_allow_mock_provider_asks_before_system_directory_read(
    http_v3_runtime, monkeypatch,
):
    from mock_provider.scripts import Content, Finish, SCENARIOS, ToolCall

    runtime = http_v3_runtime
    target = os.environ["SystemRoot"] if os.name == "nt" else "/etc"
    command = f"Get-Item -LiteralPath '{target}'" if os.name == "nt" else f"ls -ld '{target}'"
    monkeypatch.setitem(SCENARIOS, "test_full_allow_system", {
        0: [ToolCall("shell", json.dumps({"command": command})), Finish("tool_calls")],
        1: [Content("系统目录读取完成。"), Finish("stop")],
    })

    conversation = _create_conversation(runtime, "完全允许系统目录验收")
    run = _start_run(
        runtime, conversation, "test_full_allow_system", "full-allow-system",
        permission_mode="full_allow",
    )
    pending = _wait_value(
        lambda: runtime.approval_manager.list_pending(conversation["id"])
    )[0]
    records = _records(runtime, run["run_id"])
    assert any(
        record["record_type"] == "tool_approval" and record["phase"] == "requested"
        for record in records
    )
    assert not any(record["record_type"] == "tool_execution_started" for record in records)

    response = runtime.client.post(
        f"/api/v1/tool-approvals/tool-calls/{pending['tool_call_id']}/decide",
        json={
            "decision": "approve",
            "conversation_id": conversation["id"],
            "node_id": pending["node_id"],
            "scope": "once",
        },
    )
    assert response.status_code == 200
    assert _wait_finished(runtime, run["run_id"], timeout=12)["status"] == "completed"
    records = _records(runtime, run["run_id"])
    requested = next(i for i, item in enumerate(records) if item["record_type"] == "tool_approval" and item["phase"] == "requested")
    resolved = next(i for i, item in enumerate(records) if item["record_type"] == "tool_approval" and item["phase"] == "resolved")
    started = next(i for i, item in enumerate(records) if item["record_type"] == "tool_execution_started")
    assert requested < resolved < started
    result = next(record for record in records if record["record_type"] == "tool_result_committed")
    assert result["status"] == "completed"
    assert json.loads(result["output"])["exit_code"] == 0
    assert runtime.approval_manager.list_pending(conversation["id"]) == []
    assert runtime.mock_state.errors == 0


def test_concurrent_message_runs_keep_sibling_history_and_model_context_isolated(
    http_v3_runtime,
):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    parent_node_id = conversation["current_node_id"]
    prompts = ["test8 stop_window=1 branch=A", "test8 stop_window=1 branch=B"]

    async def start_siblings():
        return await asyncio.gather(*(
            asyncio.to_thread(
                _start_run,
                runtime,
                conversation,
                prompt,
                f"concurrent-{index}",
                parent_node_id=parent_node_id,
            )
            for index, prompt in enumerate(prompts)
        ))

    runs = asyncio.run(start_siblings())
    assert len({run["run_id"] for run in runs}) == 2
    assert len({run["target_node_id"] for run in runs}) == 2
    for run in runs:
        assert _wait_finished(runtime, run["run_id"])["status"] == "completed"

    state = runtime.mock_state.snapshot()
    assert state["peak_streams"] == 2
    assert state["stream_request_count"] == 2
    assert sorted(
        [message["content"] for message in request["messages"] if message["role"] == "user"]
        for request in state["requests"] if request["stream"]
    ) == [[prompt] for prompt in prompts]

    reloaded = runtime.chat_manager.get_conversation(conversation["id"])
    siblings = [node for node in reloaded.nodes.values() if node["id"] != parent_node_id]
    assert {node["id"] for node in siblings} == {run["target_node_id"] for run in runs}
    assert {node["parent_id"] for node in siblings} == {parent_node_id}
    repository = SQLiteRunRepository(runtime.persistence)
    for run, prompt in zip(runs, prompts):
        assert repository.read_records(run["run_id"])[-1]["record_type"] == "run_finished"
        response = runtime.client.get(
            f"/api/v1/conversations/{conversation['id']}/transcript",
            params={"node_id": run["target_node_id"]},
        )
        assert response.status_code == 200
        assert [
            (item["type"], item.get("content"))
            for item in response.json()["items"]
            if item["type"] in {"user_message", "assistant_answer"}
        ] == [
            ("user_message", prompt),
            ("assistant_answer", "test8 前半段。test8 后半段。"),
        ]


def test_p0_02_reasoning_precedes_answer_and_completed_projection_is_stable(
    http_v3_runtime,
):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, "test2", "p0-02")

    _wait_finished(runtime, run["run_id"])
    events = _stream_events(runtime, run["run_id"])
    rendered = json.dumps(events, ensure_ascii=False)
    assert rendered.index("test2 思考") < rendered.index("这是 test2 的回答。")

    records = _records(runtime, run["run_id"])
    assistant = next(
        record
        for record in records
        if record["record_type"] == "message_committed"
        and record["role"] == "assistant"
    )
    assert assistant["reasoning"]["inline"] == "test2 思考：先分析输入，再组织回答。"
    assert assistant["content"]["inline"] == "这是 test2 的回答。"
    snapshot = runtime.run_manager.timeline_snapshot(run["run_id"])
    blocks = [
        entry["block"]
        for entry in snapshot["state"]["entries"]
        if entry["type"] == "block"
    ]
    assert [(block["type"], block["content"]) for block in blocks] == [
        ("reasoning", assistant["reasoning"]["inline"]),
    ]
    assert snapshot["state"]["answer"] == assistant["content"]["inline"]


def test_http_stream_items_hide_whitespace_without_losing_text_or_tool_order(http_v3_runtime):
    runtime = http_v3_runtime
    runtime.mock_state.config["inter_chunk_delay_ms"] = 5
    for name in ("hello", "world"):
        (runtime.home / f"{name}.txt").write_text(f"MOCK_FILE_{name}", encoding="utf-8")
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, "test_stream_items pause=0.2", "stream-items")
    events = _stream_events(runtime, run["run_id"])
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    processes = [
        operation["item"] for event in events if event["type"] == "transcript_patch"
        for operation in event["operations"]
        if operation["op"] == "upsert" and operation["item"]["type"] == "assistant_process"
    ]
    assert any(item["status"] == "running" for item in processes)
    assert all(block["content"].strip() for item in processes for block in item["blocks"]
               if block["type"] in {"content", "reasoning"})

    records = _records(runtime, run["run_id"])
    assistants = [record for record in records
                  if record["record_type"] == "message_committed" and record["role"] == "assistant"]
    assert [record["content"]["inline"] for record in assistants] == [
        "\n\n", "\n\n第一段。\n\n第二段。", "流式条目验收完成。",
    ]
    tool_ids = [call["tool_call_id"] for record in assistants for call in record.get("tool_calls") or []]
    result_refs = [record["ref"] for record in records if record["record_type"] == "tool_result_committed"]
    assert sorted(result_refs) == [0, 1, 2]
    transcript = runtime.client.get(
        f"/api/v1/conversations/{conversation['id']}/transcript",
        params={"node_id": run["target_node_id"]},
    ).json()["items"]
    assert [item["type"] for item in transcript] == ["user_message", "assistant_process", "assistant_answer"]
    assert [(block["type"], block.get("content") or block.get("tool_call_id"))
            for block in transcript[1]["blocks"]] == [
        ("reasoning", "第一轮思考：并行读取两个文件。"),
        ("tool_call", tool_ids[0]), ("tool_call", tool_ids[1]),
        ("reasoning", "第二轮思考：继续核对文件。"),
        ("content", "\n\n第一段。\n\n第二段。"),
        ("tool_call", tool_ids[2]),
        ("reasoning", "末轮思考：整理核对结果。"),
    ]
    assert runtime.mock_state.errors == 0


@pytest.mark.parametrize("with_answer", [False, True])
def test_http_stop_preserves_reasoning_in_committed_and_reopened_transcript(tmp_path, mock_server, with_answer):
    reasoning = "停止前已经收到的完整思考。"
    content = "停止前已经收到的部分正文。" if with_answer else ""
    scenario = "test_stop_reasoning_answer" if with_answer else "test_stop_reasoning"
    with _open_http_v3_runtime(tmp_path, mock_server) as runtime:
        conversation = _create_conversation(runtime)
        run = _start_run(runtime, conversation, f"{scenario} stop_window=3", scenario)
        _wait_value(lambda: (
            (state := runtime.run_manager.timeline_snapshot(run["run_id"])["state"])
            and any(entry["type"] == "block" and entry["block"]["type"] == "reasoning"
                    and entry["block"]["content"] == reasoning for entry in state["entries"])
            and (not with_answer or any(entry["type"] == "block" and entry["block"]["content"] == content
                                        for entry in state["entries"]))
        ))
        assert runtime.client.post(f"/api/v1/runs/{run['run_id']}/stop").status_code == 200
        records = _assert_cancelled_tool_run_closed(runtime, run, conversation["id"])
        _wait_value(lambda: runtime.mock_state.snapshot()["active_streams"] == 0)
        assistants = [record for record in records
                      if record["record_type"] == "message_committed" and record["role"] == "assistant"]
        assert len(assistants) == 1
        assert assistants[0]["reasoning"]["inline"] == reasoning
        assert assistants[0]["content"]["inline"] == content
        assert assistants[0]["interrupted"]
        from backend.core.runs.projector import terminal_result
        assert terminal_result(records, None)["content"] == content
        assert "停止后不应出现" not in json.dumps(records, ensure_ascii=False)
        before_reopen = runtime.client.get(
            f"/api/v1/conversations/{conversation['id']}/transcript",
            params={"node_id": run["target_node_id"]},
        ).json()["items"]

    with _open_http_v3_runtime(tmp_path, mock_server) as runtime:
        items = runtime.client.get(
            f"/api/v1/conversations/{conversation['id']}/transcript",
            params={"node_id": run["target_node_id"]},
        ).json()["items"]
        assert items == before_reopen
        processes = [item for item in items if item["type"] == "assistant_process"]
        assert len(processes) == 1
        assert processes[0]["status"] == "stopped"
        assert [(block["type"], block["content"]) for block in processes[0]["blocks"]] == [("reasoning", reasoning)]
        assert [item["content"] for item in items if item["type"] == "assistant_answer"] == ([content] if with_answer else [])
        assert items[-1]["type"] == "run_status"


def test_p0_03_04_active_journal_switches_exactly_once_to_completed_sql(
    http_v3_runtime,
    monkeypatch,
):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    sealed_rows = {}
    original_delete = runtime.run_manager.journal.delete_journal

    def capture_then_delete(conversation_id: str, run_id: str):
        sealed_rows[run_id] = runtime.run_manager.journal.read_rows(
            conversation_id, run_id
        )
        original_delete(conversation_id, run_id)

    monkeypatch.setattr(
        runtime.run_manager.journal,
        "delete_journal",
        capture_then_delete,
    )
    run = _start_run(
        runtime,
        conversation,
        "test_long_content pause=0.5",
        "p0-03-04",
    )

    _wait_value(
        lambda: (
            snapshot
            if (
                (snapshot := runtime.mock_state.snapshot())["active_streams"] == 1
                and snapshot["bytes_sent"] > 0
            )
            else None
        )
    )
    journal_path = runtime.run_manager.journal.path_for(
        conversation["id"], run["run_id"]
    )
    assert journal_path.exists()
    with runtime.persistence.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM run_records WHERE run_id = ?",
            (run["run_id"],),
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT committed_at FROM runs WHERE id = ?",
            (run["run_id"],),
        ).fetchone()[0] is None

    _wait_finished(runtime, run["run_id"], timeout=15)
    events = _stream_events(runtime, run["run_id"])
    assert events
    assert not journal_path.exists()
    with runtime.persistence.connect() as connection:
        rows = connection.execute(
            """
            SELECT record_index, record_type, payload_json
            FROM run_records
            WHERE run_id = ?
            ORDER BY record_index
            """,
            (run["run_id"],),
        ).fetchall()
        assert connection.execute(
            "SELECT committed_at FROM runs WHERE id = ?",
            (run["run_id"],),
        ).fetchone()[0] is not None
    assert [
        [row["record_index"], row["record_type"], json.loads(row["payload_json"])]
        for row in rows
    ] == sealed_rows[run["run_id"]]


@pytest.mark.parametrize(
    ("content", "wait_for_first_segment", "retained", "forbidden"),
    [
        ("test7 stop_window=3", False, None, "test7 迟到的内容。"),
        ("test8 stop_window=3", True, "test8 前半段。", "test8 后半段。"),
    ],
)
def test_p0_06_07_stop_cancels_provider_without_fabricating_late_content(
    http_v3_runtime,
    content,
    wait_for_first_segment,
    retained,
    forbidden,
):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, content, f"p0-stop-{content[:5]}")

    if not wait_for_first_segment:
        _wait_value(
            lambda: runtime.mock_state.snapshot()["active_streams"] == 1
        )
    else:
        _wait_value(
            lambda: (
                snapshot
                if (
                    (snapshot := runtime.mock_state.snapshot())["active_streams"] == 1
                    and snapshot["bytes_sent"] > 0
                )
                else None
            )
        )
    stopped = runtime.client.post(f"/api/v1/runs/{run['run_id']}/stop")
    assert stopped.status_code == 200

    finished = _wait_finished(runtime, run["run_id"])
    assert finished["status"] == "cancelled"
    _wait_value(
        lambda: runtime.mock_state.snapshot()["active_streams"] == 0
    )
    records = _records(runtime, run["run_id"])
    assert forbidden not in json.dumps(records, ensure_ascii=False)
    visible_assistant_records = [
        record
        for record in records
        if record["record_type"] == "message_committed"
        and record["role"] == "assistant"
        and record["audience"] == "both"
    ]
    if retained is None:
        assert visible_assistant_records == []
    else:
        assert visible_assistant_records[-1]["content"]["inline"] == retained
    assert [record["record_type"] for record in records].count("run_finished") == 1
    assert records[-1]["status"] == "cancelled"
    snapshot = runtime.run_manager.timeline_snapshot(run["run_id"])
    assert snapshot["state"]["status"] == "stopped"
    assert forbidden not in json.dumps(snapshot, ensure_ascii=False)
    if retained is None:
        assert snapshot["state"]["answer"] == ""
    else:
        assert snapshot["state"]["answer"] == retained
        transcript = runtime.client.get(
            f"/api/v1/conversations/{conversation['id']}/transcript",
            params={"node_id": run["target_node_id"]},
        )
        assert transcript.status_code == 200
        answer = next(
            item
            for item in transcript.json()["items"]
            if item["type"] == "assistant_answer"
        )
        assert answer["content"] == retained
        assert transcript.json()["items"][-1]["type"] == "run_status"


def test_p0_06a_stop_before_first_stream_event_uses_persisted_request(
    http_v3_runtime,
    monkeypatch,
):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    original_stream = runtime.chat_manager.send_message_stream
    entered = threading.Event()
    release = runtime.client.portal.call(asyncio.Event)

    async def gated_stream(**kwargs):
        entered.set()
        await release.wait()
        async for chunk in original_stream(**kwargs):
            yield chunk

    monkeypatch.setattr(runtime.chat_manager, "send_message_stream", gated_stream)
    run = _start_run(runtime, conversation, "test1", "p0-stop-before-first-event")
    assert entered.wait(5)
    registry = runtime.app.state.producer_registry
    assert run["target_node_id"]
    assert registry.task_for(run["run_id"]) is not None
    assert runtime.mock_state.stream_request_count == 0

    stopped = runtime.client.post(f"/api/v1/runs/{run['run_id']}/stop")
    assert stopped.status_code == 200
    assert runtime.run_manager.get_run(run["run_id"])["status"] == "stopping"
    assert runtime.mock_state.stream_request_count == 0

    runtime.client.portal.call(release.set)
    finished = _wait_finished(runtime, run["run_id"])
    assert finished["status"] == "cancelled"
    records = _records(runtime, run["run_id"])
    assert not [
        record
        for record in records
        if record["record_type"] == "message_committed"
        and record["role"] == "assistant"
        and record["audience"] == "both"
    ]
    assert [record["record_type"] for record in records].count("run_finished") == 1
    assert records[-1]["status"] == "cancelled"
    assert runtime.mock_state.stream_request_count == 0
    _wait_value(lambda: registry.task_for(run["run_id"]) is None)


def test_p0_08_09_http_disconnect_resumes_without_stopping_producer(
    http_v3_runtime,
):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    run = _start_run(
        runtime,
        conversation,
        "test8 stop_window=0.5",
        "p0-08-09",
    )

    status, first_body, cursor = runtime.client.portal.call(
        _disconnect_http_stream,
        runtime.app,
        runtime.run_manager,
        run["run_id"],
        2,
    )
    assert status == 200
    assert b"data: [DONE]" not in first_body
    assert cursor > 0
    assert runtime.mock_state.snapshot()["active_streams"] == 1
    first_events = [
        json.loads(line.removeprefix("data: "))
        for line in first_body.decode("utf-8").splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    assert any(event.get("type") == "transcript_patch" for event in first_events)

    resumed = _stream_events(runtime, run["run_id"], from_revision=cursor)
    finished = _wait_finished(runtime, run["run_id"])
    assert finished["status"] == "completed"
    assert "test8 后半段。" in json.dumps(resumed, ensure_ascii=False)
    for events in (first_events, resumed):
        patches = [event for event in events if event.get("type") == "transcript_patch"]
        assert patches[0]["reset"] is True
        for previous, patch in zip(patches, patches[1:]):
            assert patch["base_revision"] == previous["revision"]
            assert patch["terminal"] or patch["revision"] > previous["revision"]
    records = _records(runtime, run["run_id"])
    assert [record["record_index"] for record in records] == list(range(len(records)))


def test_p0_09_http_reconnect_from_zero_sends_snapshot_then_continues_live(
    http_v3_runtime,
):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    run = _start_run(
        runtime,
        conversation,
        "test8 stop_window=2",
        "p0-09-from-zero",
    )

    _wait_value(lambda: "test8 前半段。" in json.dumps(
        runtime.run_manager.timeline_snapshot(run["run_id"]), ensure_ascii=False,
    ))
    status, first_body, _cursor = runtime.client.portal.call(
        _disconnect_http_stream,
        runtime.app,
        runtime.run_manager,
        run["run_id"],
        1,
    )
    assert status == 200
    assert b"data: [DONE]" not in first_body
    assert runtime.mock_state.snapshot()["active_streams"] == 1
    first_events = [
        json.loads(line.removeprefix("data: "))
        for line in first_body.decode("utf-8").splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]

    reconnected = _stream_events(runtime, run["run_id"], from_revision=0)
    first_patch = next(event for event in reconnected if event.get("type") == "transcript_patch")
    assert "test8 前半段。" in json.dumps(first_patch, ensure_ascii=False)
    finished = _wait_finished(runtime, run["run_id"])
    assert finished["status"] == "completed"
    assert "test8 后半段。" in json.dumps(reconnected, ensure_ascii=False)
    for events in (first_events, reconnected):
        patches = [event for event in events if event.get("type") == "transcript_patch"]
        assert patches[0]["reset"] is True
        for previous, patch in zip(patches, patches[1:]):
            assert patch["base_revision"] == previous["revision"]
            assert patch["terminal"] or patch["revision"] > previous["revision"]
    records = _records(runtime, run["run_id"])
    assert [record["record_index"] for record in records] == list(range(len(records)))


@pytest.mark.parametrize(
    ("scenario", "expected_refs", "expected_requests"),
    [
        ("test3", [0], 2),
        ("test_parallel_tool_calls", [0, 1], 2),
        ("test5", [0, 1], 3),
    ],
)
def test_p0_10_11_12_tool_rounds_use_one_durable_lifecycle_per_ref(
    http_v3_runtime,
    scenario,
    expected_refs,
    expected_requests,
):
    runtime = http_v3_runtime
    (runtime.home / "hello.txt").write_text(
        "MOCK_FILE_SENTINEL_HELLO\n", encoding="utf-8"
    )
    (runtime.home / "world.txt").write_text(
        "MOCK_FILE_SENTINEL_WORLD\n", encoding="utf-8"
    )
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, scenario, f"p0-tools-{scenario}")

    _wait_finished(runtime, run["run_id"], timeout=15)
    records = _records(runtime, run["run_id"])
    started = [
        record["ref"]
        for record in records
        if record["record_type"] == "tool_execution_started"
    ]
    results = [
        record["ref"]
        for record in records
        if record["record_type"] == "tool_result_committed"
    ]
    assert started == expected_refs
    assert sorted(results) == expected_refs
    assert runtime.mock_state.stream_request_count == expected_requests
    for ref in expected_refs:
        declaration = next(
            index
            for index, record in enumerate(records)
            if record["record_type"] == "message_committed"
            and any(call["ref"] == ref for call in record.get("tool_calls") or [])
        )
        started_at = next(
            index
            for index, record in enumerate(records)
            if record["record_type"] == "tool_execution_started"
            and record["ref"] == ref
        )
        result_at = next(
            index
            for index, record in enumerate(records)
            if record["record_type"] == "tool_result_committed"
            and record["ref"] == ref
        )
        assert declaration < started_at < result_at


@pytest.mark.parametrize("arguments, max_read_chars, expect_full", [
    ({"path": "long.txt", "line_count": 1}, 128, True),
    ({"path": "long.txt", "max_chars_per_file": 4000}, 128, True),
    ({"path": "long.txt"}, 4000, False),
])
def test_mock_provider_read_result_length_contract(
    http_v3_runtime, monkeypatch, arguments, max_read_chars, expect_full,
):
    from mock_provider.scripts import Content, Finish, SCENARIOS, ToolCall

    runtime = http_v3_runtime
    runtime.tool_manager._code_tools_config["max_read_chars"] = max_read_chars
    content = "READ_START_" + "X" * 3000 + "_READ_END\n"
    (runtime.home / "long.txt").write_text(content, encoding="utf-8")
    scenario = "test_read_explicit_length_mock"
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [ToolCall("read", json.dumps(arguments)), Finish("tool_calls")],
        1: [Content("读取完成"), Finish("stop")],
    })

    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, scenario, scenario)
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    requests = [
        request for request in runtime.mock_state.snapshot()["requests"]
        if request["stream"]
    ]
    assert len(requests) == 2
    read_schema = next(
        tool["function"] for tool in requests[0]["tools"]
        if tool["function"]["name"] == "read"
    )
    assert "Explicit read lengths" in read_schema["description"]
    tool_output = next(
        message["content"] for message in requests[1]["messages"]
        if message["role"] == "tool"
    )
    if expect_full:
        assert json.loads(tool_output)["content"] == "1\t" + content.rstrip("\n")
    else:
        assert json.loads(tool_output)["truncated"] is True
        assert "READ_END" not in tool_output
    result = next(
        record for record in _records(runtime, run["run_id"])
        if record["record_type"] == "tool_result_committed"
    )
    assert result["output"] == tool_output
    history = tool_history_by_node(
        runtime.app.state.chat_repository,
        conversation["id"],
        [run["target_node_id"]],
    )[run["target_node_id"]]
    assert history[0][1]["model_visible_content"] == tool_output

    followup = _start_run(
        runtime, conversation, "echo:继续", scenario + "-followup",
        parent_node_id=run["target_node_id"],
    )
    assert _wait_finished(runtime, followup["run_id"])["status"] == "completed"
    replayed = [
        message["content"] for message in runtime.mock_state.snapshot()["requests"][-1]["messages"]
        if message["role"] == "tool"
    ]
    assert replayed == [tool_output]


def test_p0_12a_stop_before_command_background_keeps_effective_permission_for_retry(
    http_v3_runtime,
):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime, "命令停止后重试")
    first = _start_run(
        runtime,
        conversation,
        "test_command_wait_10",
        "p0-command-stop-first",
        permission_mode=None,
    )
    command_run = _wait_value(
        lambda: next(
            (
                run
                for run in runtime.run_manager.list_active(conversation["id"])
                if run["kind"] == RunKind.COMMAND.value
                and run.get("cancellation_parent_run_id") == first["run_id"]
            ),
            None,
        )
    )

    stopped = runtime.client.post(f"/api/v1/runs/{first['run_id']}/stop")
    assert stopped.status_code == 200
    first_records = _assert_cancelled_tool_run_closed(
        runtime,
        first,
        conversation["id"],
    )
    assert first_records[0]["context"]["permission_mode"] == "auto_approve"
    assert _wait_finished(runtime, command_run["run_id"])["status"] == "cancelled"

    second = _start_run(
        runtime,
        conversation,
        "test_command_wait_10",
        "p0-command-stop-second",
        parent_node_id=first["target_node_id"],
        permission_mode=None,
    )
    finished = _wait_finished(runtime, second["run_id"], timeout=15)
    second_records = _records(runtime, second["run_id"])

    assert finished["status"] == "completed"
    assert second_records[0]["context"]["permission_mode"] == "auto_approve"
    assert runtime.approval_manager.list_pending(conversation["id"]) == []
    assert not any(
        record["record_type"] == "tool_approval"
        for record in second_records
    )
    assert [
        call["name"]
        for record in second_records
        if record["record_type"] == "message_committed"
        for call in record.get("tool_calls") or []
    ] == ["shell", "wait_command"]
    results = [
        record
        for record in second_records
        if record["record_type"] == "tool_result_committed"
    ]
    assert [record["status"] for record in results] == ["completed", "completed"]
    assert "MOCK_COMMAND_WAIT_10" in results[1]["output"]


@pytest.mark.parametrize(
    ("decision", "expected_status", "effect_count"),
    [
        ("approve", "completed", 1),
        ("deny", "failed", 0),
    ],
)
def test_p0_13_14_approval_decision_orders_execution_and_side_effect(
    http_v3_runtime,
    decision,
    expected_status,
    effect_count,
):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    run = _start_run(
        runtime,
        conversation,
        "test_approval_side_effect",
        f"p0-approval-{decision}",
    )
    pending = _wait_value(
        lambda: runtime.approval_manager.list_pending(conversation["id"])
    )[0]

    response = runtime.client.post(
        f"/api/v1/tool-approvals/tool-calls/{pending['tool_call_id']}/decide",
        json={
            "decision": decision,
            "conversation_id": conversation["id"],
            "node_id": pending["node_id"],
            "scope": "once",
        },
    )
    assert response.status_code == 200
    _wait_finished(runtime, run["run_id"], timeout=12)

    marker = runtime.home / "approval-marker.txt"
    lines = marker.read_text(encoding="utf-8").splitlines() if marker.exists() else []
    assert lines == ["MOCK_APPROVAL_EFFECT"] * effect_count
    records = _records(runtime, run["run_id"])
    requested = next(
        index
        for index, record in enumerate(records)
        if record["record_type"] == "tool_approval"
        and record["phase"] == "requested"
    )
    resolved = next(
        index
        for index, record in enumerate(records)
        if record["record_type"] == "tool_approval"
        and record["phase"] == "resolved"
    )
    result = next(
        (index, record)
        for index, record in enumerate(records)
        if record["record_type"] == "tool_result_committed"
    )
    started = [
        index
        for index, record in enumerate(records)
        if record["record_type"] == "tool_execution_started"
    ]
    assert result[1]["status"] == expected_status
    if decision == "approve":
        assert requested < resolved < started[0] < result[0]
    else:
        assert requested < resolved < result[0]
        assert started == []


def test_p0_15_session_approval_is_reused_without_second_request(
    http_v3_runtime,
):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    first = _start_run(
        runtime,
        conversation,
        "test_approval_side_effect",
        "p0-session-first",
    )
    pending = _wait_value(
        lambda: runtime.approval_manager.list_pending(conversation["id"])
    )[0]
    approved = runtime.client.post(
        f"/api/v1/tool-approvals/tool-calls/{pending['tool_call_id']}/decide",
        json={
            "decision": "approve",
            "conversation_id": conversation["id"],
            "node_id": pending["node_id"],
            "scope": "session",
        },
    )
    assert approved.status_code == 200
    _wait_finished(runtime, first["run_id"], timeout=12)

    second = _start_run(
        runtime,
        conversation,
        "test_approval_side_effect",
        "p0-session-second",
        parent_node_id=first["target_node_id"],
    )
    _wait_finished(runtime, second["run_id"], timeout=12)
    assert runtime.approval_manager.list_pending(conversation["id"]) == []

    second_records = _records(runtime, second["run_id"])
    approval_phases = [
        record["phase"]
        for record in second_records
        if record["record_type"] == "tool_approval"
    ]
    assert approval_phases == ["reused"]
    assert [
        record["record_type"]
        for record in second_records
    ].count("tool_execution_started") == 1
    assert [
        record["record_type"]
        for record in second_records
    ].count("tool_result_committed") == 1
    assert (runtime.home / "approval-marker.txt").read_text(
        encoding="utf-8"
    ).splitlines() == ["MOCK_APPROVAL_EFFECT", "MOCK_APPROVAL_EFFECT"]


def test_p0_16_stop_while_approval_pending_cancels_without_execution(
    http_v3_runtime,
):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    run = _start_run(
        runtime,
        conversation,
        "test_approval_side_effect",
        "p0-approval-stop",
    )
    pending = _wait_value(
        lambda: runtime.approval_manager.list_pending(conversation["id"])
    )[0]

    stopped = runtime.client.post(f"/api/v1/runs/{run['run_id']}/stop")
    assert stopped.status_code == 200
    records = _assert_cancelled_tool_run_closed(
        runtime,
        run,
        conversation["id"],
    )
    assert runtime.approval_manager.get(pending["id"]) is None
    assert not (runtime.home / "approval-marker.txt").exists()
    assert not any(
        record["record_type"] == "tool_execution_started"
        for record in records
    )
    assert any(
        record["record_type"] == "tool_approval"
        and record["phase"] == "resolved"
        and record["decision"] == "cancelled"
        for record in records
    )
    result = next(
        record for record in records if record["record_type"] == "tool_result_committed"
    )
    assert result["status"] == "cancelled"
    assert "尚未开始执行" in result["output"]


def test_http_delete_pending_approval_commits_cancellation_before_cleanup(http_v3_runtime):
    runtime = http_v3_runtime
    captured = []

    def capture_terminal(finished):
        assert finished["committed_at"] is not None
        captured.extend(_records(runtime, finished["run_id"]))

    runtime.run_manager.add_finish_listener(capture_terminal)
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, "test_approval_side_effect", "delete-pending-approval")
    pending = _wait_value(lambda: runtime.approval_manager.list_pending(conversation["id"]))[0]

    response = runtime.client.delete(f"/api/v1/conversations/{conversation['id']}")
    assert response.status_code == 200
    assert runtime.client.get(f"/api/v1/runs/{run['run_id']}").status_code == 404
    _wait_value(lambda: captured)
    _wait_value(lambda: runtime.app.state.conversation_cleanup_task.done())
    assert runtime.app.state.conversation_cleanup_task.exception() is None
    assert captured[-1]["record_type"] == "run_finished"
    assert captured[-1]["status"] == "cancelled"
    results = [record for record in captured if record["record_type"] == "tool_result_committed"]
    assert len(results) == 1
    assert results[0]["status"] == "cancelled"
    assert not any(record["record_type"] == "tool_execution_started" for record in captured)
    assert runtime.approval_manager.get(pending["id"]) is None
    assert not (runtime.home / "approval-marker.txt").exists()
    assert runtime.run_manager.journal.list_run_files() == []
    assert runtime.run_manager.list_active() == []
    with runtime.persistence.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM run_records").fetchone()[0] == 0


def test_p0_16a_stop_during_tool_execution_records_unknown_side_effect(
    http_v3_runtime,
    monkeypatch,
):
    runtime = http_v3_runtime
    entered = threading.Event()

    async def blocked_read(self, **kwargs):
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(ReadFileTool, "execute", blocked_read)
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, "test3", "p0-tool-stop-started")
    assert entered.wait(5)

    stopped = runtime.client.post(f"/api/v1/runs/{run['run_id']}/stop")
    assert stopped.status_code == 200
    records = _assert_cancelled_tool_run_closed(
        runtime,
        run,
        conversation["id"],
    )
    result = next(
        record for record in records if record["record_type"] == "tool_result_committed"
    )
    assert result["status"] == "failed"
    assert result["error"] == "工具已开始执行，停止后副作用状态未知"
    assert result["data"] == {
        "outcome": "unknown",
        "cause": "user_stop",
        "side_effect_state": "unknown",
    }
    assert all(
        text in result["output"]
        for text in ("用户停止", "副作用", "不要自动重试")
    )
    tool_message = tool_history_by_node(
        runtime.app.state.chat_repository,
        conversation["id"],
        [run["target_node_id"]],
    )[run["target_node_id"]][0][1]
    assert tool_message["model_visible_content"] == result["output"]
    assert "参数错误" in tool_message["model_visible_content"]


def test_p0_16b_multi_tool_stop_preserves_completed_and_closes_every_ref(
    http_v3_runtime,
    monkeypatch,
):
    runtime = http_v3_runtime
    original_execute = ReadFileTool.execute
    blocked_entered = threading.Event()

    async def controlled_read(self, **kwargs):
        if kwargs.get("path") == "world.txt":
            blocked_entered.set()
            await asyncio.Future()
        return await original_execute(self, **kwargs)

    monkeypatch.setattr(ReadFileTool, "execute", controlled_read)
    (runtime.home / "hello.txt").write_text("HELLO\n", encoding="utf-8")
    (runtime.home / "world.txt").write_text("WORLD\n", encoding="utf-8")
    conversation = _create_conversation(runtime)
    run = _start_run(
        runtime,
        conversation,
        "test_parallel_tool_calls",
        "p0-multi-tool-stop",
    )
    assert blocked_entered.wait(5)
    _wait_value(
        lambda: next(
            (
                record
                for record in _records(runtime, run["run_id"])
                if record["record_type"] == "tool_result_committed"
                and record["status"] == "completed"
            ),
            None,
        )
    )

    stopped = runtime.client.post(f"/api/v1/runs/{run['run_id']}/stop")
    assert stopped.status_code == 200
    records = _assert_cancelled_tool_run_closed(
        runtime,
        run,
        conversation["id"],
    )
    results = {
        int(record["ref"]): record
        for record in records
        if record["record_type"] == "tool_result_committed"
    }
    assert results[0]["status"] == "completed"
    assert results[1]["status"] == "failed"
    assert results[1]["data"]["side_effect_state"] == "unknown"


def test_p0_16c_multi_tool_stop_cancels_refs_that_never_started(
    http_v3_runtime,
    monkeypatch,
):
    runtime = http_v3_runtime
    entered = threading.Event()

    async def blocked_read(self, **kwargs):
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(ReadFileTool, "execute", blocked_read)
    monkeypatch.setattr(
        runtime.chat_manager,
        "_tool_capabilities_for_runtime",
        lambda *args, **kwargs: set(),
    )
    conversation = _create_conversation(runtime)
    run = _start_run(
        runtime,
        conversation,
        "test_parallel_tool_calls",
        "p0-multi-tool-unstarted-stop",
    )
    assert entered.wait(5)

    stopped = runtime.client.post(f"/api/v1/runs/{run['run_id']}/stop")
    assert stopped.status_code == 200
    records = _assert_cancelled_tool_run_closed(
        runtime,
        run,
        conversation["id"],
    )
    started_refs = [
        int(record["ref"])
        for record in records
        if record["record_type"] == "tool_execution_started"
    ]
    results = {
        int(record["ref"]): record
        for record in records
        if record["record_type"] == "tool_result_committed"
    }
    assert started_refs == [0]
    assert results[0]["status"] == "failed"
    assert results[1]["status"] == "cancelled"
    assert "尚未开始执行" in results[1]["output"]


def test_p0_16d_stop_wins_run_status_when_tool_completes_during_cancellation(
    http_v3_runtime,
    monkeypatch,
):
    runtime = http_v3_runtime
    entered = threading.Event()

    async def complete_when_cancelled(self, **kwargs):
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            return json.dumps({"path": kwargs.get("path"), "content": "停止时完成"})

    monkeypatch.setattr(ReadFileTool, "execute", complete_when_cancelled)
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, "test3", "p0-tool-stop-complete-race")
    assert entered.wait(5)

    stopped = runtime.client.post(f"/api/v1/runs/{run['run_id']}/stop")
    assert stopped.status_code == 200
    records = _assert_cancelled_tool_run_closed(
        runtime,
        run,
        conversation["id"],
    )
    result = next(
        record for record in records if record["record_type"] == "tool_result_committed"
    )
    assert result["status"] == "completed"
    assert records[-1]["status"] == "cancelled"


def test_p0_16e_subagent_stop_while_approval_pending_closes_run(
    http_v3_runtime,
):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    run = _start_stop_test_subagent(
        runtime,
        conversation,
        "test_approval_side_effect",
    )
    pending = _wait_value(
        lambda: runtime.approval_manager.list_pending(conversation["id"])
    )[0]

    stopped = runtime.client.post(f"/api/v1/runs/{run['run_id']}/stop")
    assert stopped.status_code == 200
    records = _assert_cancelled_tool_run_closed(
        runtime,
        run,
        conversation["id"],
    )
    assert runtime.approval_manager.get(pending["id"]) is None
    assert not (runtime.home / "approval-marker.txt").exists()
    result = next(
        record for record in records if record["record_type"] == "tool_result_committed"
    )
    assert result["status"] == "cancelled"


def test_p0_16f_subagent_stop_during_tool_execution_closes_unknown_result(
    http_v3_runtime,
    monkeypatch,
):
    runtime = http_v3_runtime
    entered = threading.Event()

    async def blocked_read(self, **kwargs):
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(ReadFileTool, "execute", blocked_read)
    conversation = _create_conversation(runtime)
    run = _start_stop_test_subagent(
        runtime,
        conversation,
        "test3",
        permission_mode="bypass_permissions",
    )
    assert entered.wait(5)

    stopped = runtime.client.post(f"/api/v1/runs/{run['run_id']}/stop")
    assert stopped.status_code == 200
    records = _assert_cancelled_tool_run_closed(
        runtime,
        run,
        conversation["id"],
    )
    result = next(
        record for record in records if record["record_type"] == "tool_result_committed"
    )
    assert result["status"] == "failed"
    assert result["data"]["cause"] == "user_stop"


def test_http_subagent_limit_is_scoped_to_resolved_provider(http_v3_runtime):
    runtime = http_v3_runtime
    runtime.mock_state.config["first_token_delay_ms"] = 2000
    runtime.chat_manager.capability_registry.add_agents([
        AgentDefinition(name="implementer", tools=[]),
    ])
    mock_provider = runtime.app.state.config_manager.data["provider"]["mock"]
    configured = runtime.client.put("/api/v1/config", json={"provider_configs": {
        "mock": {**mock_provider, "max_concurrent_subagents": 1},
        "mock2": {**mock_provider, "name": "Mock 2", "max_concurrent_subagents": 1},
    }})
    assert configured.status_code == 200
    assert runtime.run_manager.subagent_concurrency_limits == {"mock": 1, "mock2": 1}
    assert runtime.app.state.config_manager._load_config()["provider"]["mock"]["max_concurrent_subagents"] == 1
    conversation = _create_conversation(runtime)
    url = f"/api/v1/conversations/{conversation['id']}/messages/runs"

    def start(key: str, provider_id: str):
        return runtime.client.post(
            url,
            headers={"Idempotency-Key": key},
            json={
                "content": "/fork test1",
                "parent_node_id": conversation["current_node_id"],
                "provider_id": provider_id,
                "model_id": "mock-model",
            },
        )

    first = start("provider-limit-first", "mock")
    assert first.status_code == 202
    replay = start("provider-limit-first", "mock")
    assert replay.status_code == 200
    assert replay.json()["run_id"] == first.json()["run_id"]

    blocked = start("provider-limit-blocked", "mock")
    assert blocked.status_code == 409
    error = blocked.json()["error"]
    assert error["code"] == "subagent_concurrency_limit"
    assert "mock" in error["message"] and "1" in error["message"]
    agent_blocked = runtime.client.post(
        f"/api/v1/conversations/{conversation['id']}/agents/implementer/runs",
        headers={"Idempotency-Key": "provider-limit-agent"},
        json={
            "input": "test1",
            "parent_node_id": conversation["current_node_id"],
            "provider_id": "mock",
            "model_id": "mock-model",
        },
    )
    assert agent_blocked.status_code == 409
    assert agent_blocked.json()["error"]["code"] == "subagent_concurrency_limit"
    assert len(runtime.run_manager.list_runs(conversation["id"])) == 1

    second = start("provider-limit-second", "mock2")
    assert second.status_code == 202
    assert runtime.run_manager.get_run(second.json()["run_id"])["metadata"]["provider_id"] == "mock2"
    assert len(runtime.run_manager.list_active(conversation["id"])) == 2

    _wait_finished(runtime, first.json()["run_id"])
    _wait_finished(runtime, second.json()["run_id"])
    resumed = start("provider-limit-blocked", "mock")
    assert resumed.status_code == 202
    _wait_finished(runtime, resumed.json()["run_id"])


@pytest.mark.skipif(os.name != "nt", reason="requires Windows PowerShell 7")
@pytest.mark.parametrize("scenario,status,exit_code,output", [
    ("test_command_quoting", "completed", 0, "MOCK_PWSH_QUOTES_OK"),
    ("test_command_invalid_quote", "failed", 1, "UNCLOSED"),
])
def test_http_powershell_quoting_and_syntax_failure(http_v3_runtime, scenario, status, exit_code, output):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime, "命令引号与失败状态验收")
    run = _start_run(runtime, conversation, scenario, scenario, permission_mode="bypass_permissions")
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"

    commands = [item for item in runtime.run_manager.list_runs(conversation["id"]) if item["kind"] == "command"]
    assert len(commands) == 1
    command = _wait_finished(runtime, commands[0]["run_id"])
    assert command["status"] == status
    result = runtime.app.state.command_executor.snapshot(command["run_id"])
    assert result["exit_code"] == exit_code
    assert output in result.get("stdout", "") + result.get("stderr", "")
    assert command["run_id"] not in runtime.app.state.command_executor._processes

    records = runtime.run_repository.read_records(command["run_id"])
    assert records[0]["context"]["shell_id"] == "pwsh"
    assert records[0]["context"]["shell"] == runtime.app.state.command_executor.shell_profile.executable
    assert runtime.run_repository.get_run(command["run_id"])["committed_at"] is not None
    assert sum(record["record_type"] == "run_finished" for record in records) == 1
    assert records[-1]["status"] == status

    requests = runtime.mock_state.snapshot()["requests"]
    shell_schema = next(tool["function"] for tool in requests[0]["tools"] if tool["function"]["name"] == "shell")
    assert runtime.app.state.command_executor.shell_profile.executable not in shell_schema["description"]
    assert "PowerShell 7.6" in shell_schema["description"]
    assert "executable" not in shell_schema["description"]
    assert "Path separator" not in shell_schema["description"]
    assert "examples" not in shell_schema["description"]
    assert "tools.code" not in shell_schema["description"]
    messages = requests[-1]["messages"]
    results = [json.loads(message["content"]) for message in messages if message["role"] == "tool"]
    assert len(results) == 1
    assert results[0]["status"] == status
    assert results[0]["exit_code"] == exit_code
    assert runtime.mock_state.stream_request_count == 2
    assert runtime.mock_state.errors == 0


@pytest.mark.skipif(os.name != "nt", reason="requires Windows PowerShell 7")
@pytest.mark.parametrize("scenario,status,exit_code,output", [
    ("test_command_quoting", "completed", 0, "MOCK_PWSH_QUOTES_OK"),
    ("test_command_invalid_quote", "failed", 1, "UNCLOSED"),
])
def test_http_powershell_quoting_and_syntax_failure(http_v3_runtime, scenario, status, exit_code, output):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime, "命令引号与失败状态验收")
    run = _start_run(runtime, conversation, scenario, scenario, permission_mode="bypass_permissions")
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"

    commands = [item for item in runtime.run_manager.list_runs(conversation["id"]) if item["kind"] == "command"]
    assert len(commands) == 1
    command = _wait_finished(runtime, commands[0]["run_id"])
    assert command["status"] == status
    result = runtime.app.state.command_executor.snapshot(command["run_id"])
    assert result["exit_code"] == exit_code
    assert output in result.get("stdout", "") + result.get("stderr", "")
    assert command["run_id"] not in runtime.app.state.command_executor._processes

    records = runtime.run_repository.read_records(command["run_id"])
    assert records[0]["context"]["shell_id"] == "pwsh"
    assert records[0]["context"]["shell"] == runtime.app.state.command_executor.shell_profile.executable
    assert runtime.run_repository.get_run(command["run_id"])["committed_at"] is not None
    assert sum(record["record_type"] == "run_finished" for record in records) == 1
    assert records[-1]["status"] == status

    messages = runtime.mock_state.snapshot()["requests"][-1]["messages"]
    results = [json.loads(message["content"]) for message in messages if message["role"] == "tool"]
    assert len(results) == 1
    assert results[0]["status"] == status
    assert results[0]["exit_code"] == exit_code
    assert runtime.mock_state.stream_request_count == 2
    assert runtime.mock_state.errors == 0


@pytest.mark.parametrize(
    ("scenario", "command_status", "exit_code", "output"),
    [
        ("test_command_stream", "completed", 0, "MOCK_STREAM_3"),
        ("test_command_nonzero", "failed", 7, "MOCK_COMMAND_NONZERO"),
        ("test_shell", "cancelled", None, None),
    ],
)
def test_http_subagent_commands_stay_foreground(
    http_v3_runtime,
    scenario,
    command_status,
    exit_code,
    output,
):
    runtime = http_v3_runtime
    runtime.tool_manager._command_tools_config["shell_initial_wait_seconds"] = 0.01
    runtime.chat_manager.capability_registry.add_agents([
        AgentDefinition(name="implementer", tools=["*"]),
    ])
    conversation = _create_conversation(runtime, "子代理命令同步验收")
    run = _start_run(
        runtime,
        conversation,
        f"/fork {scenario}",
        f"subagent-sync-{scenario}",
        permission_mode="bypass_permissions",
    )
    command = _wait_value(
        lambda: next(
            (
                child for child in runtime.run_manager.list_runs(conversation["id"])
                if child["kind"] == "command" and child["created_by_run_id"] == run["run_id"]
            ),
            None,
        )
    )
    if command_status == "cancelled":
        _wait_value(lambda: any(
            record["record_type"] == "command_started"
            for record in _records(runtime, command["run_id"])
        ))
        time.sleep(0.05)
        assert runtime.run_manager.get_run(run["run_id"])["status"] == "running"
        assert runtime.mock_state.stream_request_count == 1
        stopped = runtime.client.post(f"/api/v1/runs/{run['run_id']}/stop")
        assert stopped.status_code == 200
        records = _assert_cancelled_tool_run_closed(runtime, run, conversation["id"])
    else:
        assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
        records = _records(runtime, run["run_id"])

    command = _wait_finished(runtime, command["run_id"])
    assert command["status"] == command_status
    assert command["cancellation_parent_run_id"] == run["run_id"]
    assert not command["metadata"].get("shell_auto_backgrounded")
    assert command["run_id"] not in runtime.app.state.command_executor._processes
    calls = [
        call["name"] for record in records if record["record_type"] == "message_committed"
        for call in record.get("tool_calls") or []
    ]
    assert calls == ["shell"]
    results = [record for record in records if record["record_type"] == "tool_result_committed"]
    assert len(results) == 1
    requests = [request for request in runtime.mock_state.snapshot()["requests"] if request["stream"]]
    assert next(message["content"] for message in reversed(requests[0]["messages"]) if message["role"] == "user") == scenario
    assert "shell" in {tool["function"]["name"] for tool in requests[0]["tools"]}
    assert all(
        tool["function"]["name"] != "wait_command"
        for request in requests for tool in request["tools"]
    )
    assert runtime.mock_state.errors == 0
    if command_status == "cancelled":
        assert len(requests) == 1
        assert results[0]["data"]["cause"] == "user_stop"
        assert results[0]["data"]["outcome"] == "unknown"
    else:
        assert len(requests) == 2
        assert requests[1]["time"] >= command["finished_at"]
        assert results[0]["status"] == command_status
        tool_messages = [message for message in requests[1]["messages"] if message["role"] == "tool"]
        assert len(tool_messages) == 1
        assert output in tool_messages[0]["content"]
        assert "command_run_id" not in tool_messages[0]["content"]
        snapshot = runtime.app.state.command_executor.snapshot(command["run_id"])
        assert snapshot["exit_code"] == exit_code
        assert command["metadata"]["result_observed_by_run_id"] == run["run_id"]

    with runtime.persistence.connect() as connection:
        for run_id in (run["run_id"], command["run_id"]):
            stored = connection.execute("SELECT committed_at FROM runs WHERE id = ?", (run_id,)).fetchone()
            assert stored[0] is not None
            assert not runtime.run_manager.journal.path_for(conversation["id"], run_id).exists()
            assert _records(runtime, run_id)[-1]["record_type"] == "run_finished"


def test_p0_17_18_19_large_result_is_identical_active_and_completed_and_fails_closed(
    http_v3_runtime,
):
    runtime = http_v3_runtime
    sentinel = "MOCK_LARGE_RESULT_" + "数据" * 6000
    (runtime.home / "hello.txt").write_text(sentinel, encoding="utf-8")
    conversation = _create_conversation(runtime)
    run = _start_run(
        runtime,
        conversation,
        "test3 pause=0.5",
        "p0-large-result",
    )
    result = _wait_value(
        lambda: next(
            (
                record
                for record in runtime.run_manager.read_records(run["run_id"], 0)
                if record["record_type"] == "tool_result_committed"
            ),
            None,
        ),
        timeout=12,
    )
    assert "raw_ref" in result
    assert "raw_output" not in result
    assert len(result["output"]) <= 2000
    result_id = result["result_id"]

    active = runtime.client.get(
        f"/api/v1/tool-results/{result_id}",
        params={
            "conversation_id": conversation["id"],
            "offset": 0,
            "limit": 700,
        },
    )
    assert active.status_code == 200
    assert "MOCK_LARGE_RESULT_" in active.json()["content"]

    _wait_finished(runtime, run["run_id"], timeout=12)
    completed = runtime.client.get(
        f"/api/v1/tool-results/{result_id}",
        params={
            "conversation_id": conversation["id"],
            "offset": 0,
            "limit": 700,
        },
    )
    assert completed.status_code == 200
    assert completed.json() == active.json()

    other = _create_conversation(runtime, "Other conversation")
    cross_owner = runtime.client.get(
        f"/api/v1/tool-results/{result_id}",
        params={"conversation_id": other["id"]},
    )
    assert cross_owner.status_code == 404

    blob_id = result["raw_ref"]["blob_id"]
    blob_path = runtime.persistence.blobs_dir / blob_id[:2] / f"{blob_id}.gz"
    blob_path.write_bytes(b"corrupt")
    corrupt = runtime.client.get(
        f"/api/v1/tool-results/{result_id}",
        params={"conversation_id": conversation["id"]},
    )
    assert corrupt.status_code == 500


def test_http_initial_user_record_persists_skill_selection(tmp_path, mock_server):
    skill = load_skill_file(
        Path(__file__).resolve().parents[2] / "mock_provider" / "skills" / "mock-history" / "SKILL.md",
        source=CapabilitySource.SYSTEM,
    )
    assert skill is not None
    with _open_http_v3_runtime(tmp_path, mock_server) as runtime:
        runtime.chat_manager.capability_registry.add_capabilities([skill])
        conversation = _create_conversation(runtime, "技能持久化")
        first = _start_run(runtime, conversation, "test_skill_context $mock-history", "skill-first")
        assert _wait_finished(runtime, first["run_id"])["status"] == "completed"
        user = next(record for record in _records(runtime, first["run_id"])
                    if record["record_type"] == "message_committed" and record["role"] == "user")
        assert user["active_skill_names"] == ["mock-history"]

    # 关闭全部运行器并重建应用；继承只能来自持久化记录，不来自旧管理器。
    with _open_http_v3_runtime(tmp_path, mock_server) as runtime:
        runtime.chat_manager.capability_registry.add_capabilities([skill])
        second = _start_run(runtime, conversation, "test_skill_context 继续", "skill-second",
                            parent_node_id=first["target_node_id"])
        assert _wait_finished(runtime, second["run_id"])["status"] == "completed"
        user = next(record for record in _records(runtime, second["run_id"])
                    if record["record_type"] == "message_committed" and record["role"] == "user")
        assert user["active_skill_names"] == ["mock-history"]
        other = _start_run(runtime, conversation, "test_skill_isolation 继续", "skill-other-branch")
        assert _wait_finished(runtime, other["run_id"])["status"] == "completed"
        user = next(record for record in _records(runtime, other["run_id"])
                    if record["record_type"] == "message_committed" and record["role"] == "user")
        assert user.get("active_skill_names", []) == []
        assert runtime.mock_state.errors == 0


@pytest.mark.parametrize("content, branch_count", [
    ("echo:相同输入", 0),
    ("/prune-summary focus storage", 11),
])
def test_http_identical_messages_have_distinct_ids_but_retries_reuse_records(http_v3_runtime, content, branch_count):
    runtime = http_v3_runtime
    runtime.mock_state.config.update(script="test_prune_summary", chunk_size=4096)
    conversation = _create_conversation(runtime, "消息身份与请求幂等")
    for index in range(branch_count):
        branch = _start_run(runtime, conversation, f"echo:branch {index} " + "分支证据" * 1600, f"identity-branch-{index}")
        assert _wait_finished(runtime, branch["run_id"])["status"] == "completed"

    runs = []
    messages = []
    for key in ("identity-first", "identity-second"):
        run = _start_run(runtime, conversation, content, key)
        assert run["created"] is True
        assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
        records = _records(runtime, run["run_id"])
        replay = _start_run(runtime, conversation, content, key, expected_created=False)
        assert replay["created"] is False
        assert replay["run_id"] == run["run_id"]
        assert _records(runtime, run["run_id"]) == records
        runs.append(run)
        messages.append(next(record for record in records
                             if record["record_type"] == "message_committed"
                             and record["content"] == {"inline": content}))

    assert runs[0]["run_id"] != runs[1]["run_id"]
    assert _records(runtime, runs[0]["run_id"])[0]["request_fingerprint"] == _records(runtime, runs[1]["run_id"])[0]["request_fingerprint"]
    assert messages[0]["message_id"] != messages[1]["message_id"]
    for run in runs:
        items = runtime.client.get(
            f"/api/v1/conversations/{conversation['id']}/transcript",
            params={"node_id": run["target_node_id"]},
        ).json()["items"]
        assert len({item["id"] for item in items}) == len(items)
        commands = [item for item in items if item.get("content") == content]
        expected = [] if content.startswith("/prune-summary") else [messages[runs.index(run)]]
        assert [item["message_id"] for item in commands] == [message["message_id"] for message in expected]
        assert [item["created_at"] for item in commands] == [message["created_at"] for message in expected]
        if content.startswith("/prune-summary"):
            assert all(message["audience"] == "internal" for message in messages)
            assert [item["run_id"] for item in items if item["type"] == "prune_summary"] == [run["run_id"] for run in runs]
            assert not any(item["type"] in {"user_message", "assistant_answer"} for item in items)


def test_http_prune_summary_preserves_branch_digests(http_v3_runtime):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime, "剪枝摘要持久化")
    runtime.mock_state.config.update(script="test_prune_summary", chunk_size=4096)
    children = []
    # 每条用户/助手正文分别截取 6000 字，11 个真实分支超过 120000 字预算。
    for index in range(11):
        child = _start_run(runtime, conversation, f"echo:branch {index} " + "分支证据" * 1600, f"prune-child-{index}")
        assert _wait_finished(runtime, child["run_id"])["status"] == "completed"
        children.append(child["target_node_id"])
    request_count = runtime.mock_state.request_count
    run = _start_run(runtime, conversation, "/prune-summary focus storage", "prune-digests")
    assert _wait_finished(runtime, run["run_id"], timeout=15)["status"] == "completed"
    record = next(record for record in _records(runtime, run["run_id"])
                  if record.get("subtype") == "prune_summary")
    digests = record["data"]["branch_digests"]
    assert {digest["direct_child_node_id"] for digest in digests} == set(children)
    assert len(digests) == len(children)
    assert digests[0]["direct_child_node_id"] == children[-1]
    assert [digest["branch_order"] for digest in digests] == list(range(1, 12))
    assert all(digest["digest"] == f"MOCK_BRANCH_DIGEST {digest['direct_child_node_id']}" for digest in digests)
    assert record["data"]["user_instructions"] == "focus storage"
    requests = runtime.mock_state.snapshot()["requests"][request_count:]
    assert len(requests) == 12
    assert all(request["stream"] for request in requests)
    assert all(not request["tools"] for request in requests)
    sent_bundle = json.loads(requests[-1]["messages"][-1]["content"].split("\nPacket bundle:\n")[1].split("\nReturn only")[0])
    assert sent_bundle["branch_digests"] == digests
    assert "branch_packets" not in sent_bundle
    reopened = ChatRepository(runtime.persistence)
    summary = prune_summaries_by_node(
        reopened, conversation["id"], [conversation["current_node_id"]],
    )[conversation["current_node_id"]][0]
    assert summary["branch_digests"] == record["data"]["branch_digests"]


@pytest.mark.parametrize("entry", ["message", "direct"])
def test_http_prune_summary_uses_selected_node_and_real_provider_context(http_v3_runtime, entry):
    runtime = http_v3_runtime
    runtime.mock_state.config.update(script="test_prune_summary", chunk_size=4096)
    conversation = _create_conversation(runtime, "剪枝摘要注入位置")
    parent = _start_run(runtime, conversation, "echo:来源节点输出", "prune-parent")
    assert _wait_finished(runtime, parent["run_id"])["status"] == "completed"
    child = _start_run(runtime, conversation, "echo:原始分支内容", "prune-covered-child", parent_node_id=parent["target_node_id"])
    assert _wait_finished(runtime, child["run_id"])["status"] == "completed"
    if entry == "message":
        run = _start_run(runtime, conversation, f"/prune-summary node:{parent['target_node_id']}", "prune-selected",
                         parent_node_id=child["target_node_id"], focus_new_node=False)
    else:
        response = runtime.client.post(
            f"/api/v1/conversations/{conversation['id']}/nodes/{parent['target_node_id']}/prune-summary",
            json={"provider_id": "mock", "model_id": "mock-model"},
        )
        assert response.status_code == 200
        assert response.json()["parent_node_id"] == parent["target_node_id"]
        run = next(run for run in runtime.run_manager.list_runs(conversation["id"]) if run["kind"] == "direct_response")
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    assert run["target_node_id"] == run["anchor_node_id"] == parent["target_node_id"]
    records = _records(runtime, run["run_id"])
    assert not any(record.get("role") == "assistant" for record in records)
    restored = runtime.chat_manager.get_conversation(conversation["id"])
    assert restored.current_node_id == child["target_node_id"]
    assert len(restored.nodes) == 3
    transcript = runtime.client.get(f"/api/v1/conversations/{conversation['id']}/transcript",
                                    params={"node_id": child["target_node_id"]}).json()["items"]
    assert [item["type"] for item in transcript] == ["user_message", "assistant_answer", "prune_summary", "user_message", "assistant_answer"]
    assert transcript[2]["run_id"] == run["run_id"]
    followup = _start_run(runtime, conversation, "test_after_prune_summary", "prune-followup", parent_node_id=child["target_node_id"])
    assert _wait_finished(runtime, followup["run_id"])["status"] == "completed"
    sent = runtime.mock_state.snapshot()["requests"][-1]["messages"]
    contents = [message.get("content") for message in sent]
    summary = next(content for content in contents if "MOCK_PRUNE_SUMMARY" in str(content))
    assert sum("MOCK_PRUNE_SUMMARY" in str(content) for content in contents) == 1
    assert contents.index("来源节点输出") < contents.index(summary) < contents.index("原始分支内容")
    sibling = _start_run(runtime, conversation, "test_without_prune_summary", "prune-sibling")
    assert _wait_finished(runtime, sibling["run_id"])["status"] == "completed"
    assert runtime.mock_state.errors == 0


@pytest.mark.parametrize("phase", ["first_token", "partial_output", "retry"])
def test_http_prune_summary_stop_cancels_provider_and_discards_summary(http_v3_runtime, phase):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime, "剪枝摘要停止")
    branch = _start_run(runtime, conversation, "echo:保留原始分支", "prune-stop-branch")
    assert _wait_finished(runtime, branch["run_id"])["status"] == "completed"
    transport = runtime.app.state.config_manager.data["model_transport"]
    transport.update(retry_base_delay_seconds=0.3, retry_max_delay_seconds=0.3,
                     max_stream_retries=20)
    runtime.mock_state.config.update(
        script="test6" if phase == "retry" else "test_prune_summary",
        fail_first=1000,
        first_token_delay_ms=2000 if phase == "first_token" else 0,
        inter_chunk_delay_ms=100 if phase == "partial_output" else 0,
        chunk_size=1,
    )
    before = runtime.mock_state.snapshot()
    run = _start_run(runtime, conversation, "/prune-summary", "prune-stop")
    _wait_value(lambda: runtime.mock_state.request_count > before["request_count"])
    if phase == "partial_output":
        _wait_value(lambda: runtime.mock_state.bytes_sent > before["bytes_sent"] + 500)
    response = runtime.client.post(f"/api/v1/runs/{run['run_id']}/stop")
    assert response.status_code == 200
    assert _wait_finished(runtime, run["run_id"], timeout=1)["status"] == "cancelled"
    _wait_value(lambda: runtime.app.state.producer_registry.task_for(run["run_id"]) is None)
    _wait_value(lambda: runtime.mock_state.snapshot()["active_streams"] == 0)
    stopped_count = runtime.mock_state.request_count
    # 上游恢复后也不能重试、把晚到内容提交为摘要。
    runtime.mock_state.config.update(script="test_prune_summary", first_token_delay_ms=0,
                                     inter_chunk_delay_ms=0)
    time.sleep(0.4)
    assert stopped_count == before["request_count"] + 1 == runtime.mock_state.request_count
    assert runtime.mock_state.snapshot()["requests"][-1]["stream"] is True
    records = _records(runtime, run["run_id"])
    assert [record["record_type"] for record in records] == [
        "run_opened", "message_committed", "run_stop_requested",
        "run_status_changed", "run_finished",
    ]
    assert records[-1]["status"] == "cancelled"
    assert runtime.run_repository.get_run(run["run_id"])["committed_at"] is not None
    assert not runtime.run_manager.journal.path_for(conversation["id"], run["run_id"]).exists()
    assert runtime.client.get("/api/v1/runs/active").json() == []
    restored = TranscriptAssembler(runtime.persistence).snapshot(
        conversation["id"], branch["target_node_id"],
    )["items"]
    assert not any(item["type"] == "prune_summary" for item in restored)
    assert sum(item["type"] == "run_status" for item in restored) == 1
    assert any(item.get("content") == "保留原始分支" for item in restored)


def test_dialogue_history_is_fixed_for_conversation_and_its_branches(http_v3_runtime, monkeypatch):
    from mock_provider.scripts import Content, Finish, Reasoning, SCENARIOS, ToolCall, VerifyToolResult

    runtime = http_v3_runtime
    url = "/api/v1/config"
    runtime.app.state.config_manager.save()
    assert runtime.client.get(url).json()["experimental"]["dialogue_history_only"] is False
    assert runtime.client.put(url, json={
        "context_window": 200_000, "experimental": {"dialogue_history_only": True},
    }).status_code == 200
    assert Config(runtime.app.state.config_manager.config_path).data["experimental"]["dialogue_history_only"]
    (runtime.home / "evidence.txt").write_text("仅在工具结果中的证据", encoding="utf-8")
    scenario = "test_dialogue_history"
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [Content("现在开始检查"), ToolCall("read", '{"path":"evidence.txt"}'), Finish("tool_calls")],
        1: [VerifyToolResult("仅在工具结果中的证据"), Reasoning("不应跨轮的推理"),
            Content("选择第 2 个方案。"), Finish(prompt_tokens=179_999, completion_tokens=1)],
    })
    conversation = _create_conversation(runtime)
    assert conversation["dialogue_history_only"] is True
    first = _start_run(runtime, conversation, scenario, "inspect")
    finished = _wait_finished(runtime, first["run_id"])
    assert finished["status"] == "completed", finished.get("error")
    parent = first["target_node_id"]
    second = _start_run(runtime, conversation, "echo:执行刚才的方案", "apply", parent_node_id=parent)
    assert _wait_finished(runtime, second["run_id"])["status"] == "completed"
    requests = runtime.mock_state.snapshot()["requests"]
    assert len(requests) == 3  # 上轮报告的用量达到阈值，但没有为已舍去的工具历史生成摘要。
    messages = requests[-1]["messages"]
    assert any(m["role"] == "user" and scenario in m["content"] for m in messages)
    assert [m["content"] for m in messages if m["role"] == "assistant"] == ["选择第 2 个方案。"]
    assert not any(m["role"] == "tool" or m.get("tool_calls") or m.get("reasoning_content") for m in messages)

    assert runtime.client.put(url, json={"experimental": {"dialogue_history_only": False}}).status_code == 200
    third = _start_run(runtime, conversation, "echo:换条思路", "sibling", parent_node_id=parent)
    assert _wait_finished(runtime, third["run_id"])["status"] == "completed"
    messages = runtime.mock_state.snapshot()["requests"][-1]["messages"]
    assert [m["content"] for m in messages if m["role"] == "assistant"] == ["选择第 2 个方案。"]
    assert not any(m["role"] == "tool" or m.get("tool_calls") for m in messages)
    assert "执行刚才的方案" not in str(messages)
    path = f"/api/v1/conversations/{conversation['id']}"
    assert runtime.client.get(path).json()["dialogue_history_only"] is True
    assert runtime.client.post(path + "/sidebar").json()["dialogue_history_only"] is True
    assert _create_conversation(runtime)["dialogue_history_only"] is False


@pytest.mark.parametrize("focus_new_node", [False, True])
def test_http_auto_compact_uses_reported_usage_and_reparents_reserved_node(http_v3_runtime, focus_new_node):
    runtime = http_v3_runtime
    runtime.mock_state.config["script"] = "test_compact_summary"
    conversation = _create_conversation(runtime, "真实上游用量触发压缩")
    first = _start_run(runtime, conversation, "test_auto_compact", "compact-first")
    assert _wait_finished(runtime, first["run_id"])["status"] == "completed"
    # 升级前的记录没有模式标记；启用实验默认值后，仍按普通模式在新消息前压缩、重挂。
    with runtime.persistence.connect() as conn:
        conn.execute("UPDATE conversations SET settings_json=json_remove(settings_json, '$.dialogue_history_only') WHERE id=?",
                     (conversation["id"],))
    response = runtime.client.put("/api/v1/config", json={
        "context_window": 200_000, "experimental": {"dialogue_history_only": True},
    })
    assert response.status_code == 200
    assert runtime.client.get(f"/api/v1/conversations/{conversation['id']}").json()["dialogue_history_only"] is False
    other = _start_run(runtime, conversation, "echo:无关分支", "compact-other")
    assert _wait_finished(runtime, other["run_id"])["status"] == "completed"
    second = _start_run(runtime, conversation, "test_after_compact", "compact-second",
                        parent_node_id=first["target_node_id"], focus_new_node=focus_new_node)
    assert _wait_finished(runtime, second["run_id"])["status"] == "completed"
    child = next(record for record in _records(runtime, second["run_id"])
                 if record["record_type"] == "child_run_started")
    assert child["kind"] == "direct_response"
    compact_records = _records(runtime, child["child_run_id"])
    assert compact_records[0]["created_by_run_id"] == second["run_id"]
    assert compact_records[-1]["status"] == "completed"
    assert next(record for record in compact_records if record.get("subtype") == "compact_boundary")["data"]["trigger"] == "auto"
    compact_usage = next(record["usage"] for record in compact_records if "usage" in record)
    assert compact_usage["total_tokens"] == 42
    tree_response = runtime.client.get(f"/api/v1/conversations/{conversation['id']}/tree")
    assert tree_response.status_code == 200
    compact_node = next(node for node in tree_response.json()["nodes"] if node["id"] == child["target_node_id"])
    assert compact_node["user_subtype"] == "compact_summary"
    assert compact_node["user_content"] == ""

    restored = runtime.chat_manager.get_conversation(conversation["id"])
    assert restored.current_node_id == (second["target_node_id"] if focus_new_node else other["target_node_id"])
    chain = restored.get_node_chain(second["target_node_id"])
    assert [node["id"] for node in chain[-3:]] == [first["target_node_id"], child["target_node_id"], second["target_node_id"]]
    assert chain[-1]["depth"] == chain[-2]["depth"] + 1
    assert chain[-1]["usage"]["branch_usage"]["total_tokens"] == 180_057
    assert chain[-1]["usage"]["active_context_usage"]["total_tokens"] == 15

    third = _start_run(runtime, conversation, "test_after_compact", "compact-third",
                       parent_node_id=second["target_node_id"])
    assert _wait_finished(runtime, third["run_id"])["status"] == "completed"
    requests = runtime.mock_state.snapshot()["requests"]
    assert all(request["stream"] for request in requests)
    assert [run["run_id"] for run in runtime.run_manager.list_runs(conversation["id"])
            if run["kind"] == RunKind.DIRECT_RESPONSE.value] == [child["child_run_id"]]
    assert "MOCK_COMPACT_MEMORY" in json.dumps(requests[-1]["messages"], ensure_ascii=False)
    assert "仅用于生成摘要的草稿" not in json.dumps(requests[-1]["messages"], ensure_ascii=False)


@pytest.mark.parametrize("scenario,compact_count", [("test_auto_compact", 1), ("test_compact_loop", 2)])
def test_http_auto_compact_stays_in_original_run_and_node(http_v3_runtime, scenario, compact_count):
    runtime = http_v3_runtime
    assert runtime.client.put("/api/v1/config", json={"context_window": 200_000}).status_code == 200
    runtime.mock_state.config["script"] = "test_compact_summary" if compact_count == 1 else scenario
    runtime.mock_state.config["first_token_delay_ms"] = 50
    for name, sentinel in [("first", "FIRST"), ("second", "SECOND")]:
        (runtime.home / f"compact-loop-{name}.txt").write_text(f"MOCK_LOOP_FILE_{sentinel}", encoding="utf-8")
    conversation = _create_conversation(runtime, "运行内压缩与记录边界")
    run = _start_run(runtime, conversation, scenario, "compact-in-run")
    events = _stream_events(runtime, run["run_id"])
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    status_items = [operation["item"] for event in events if event["type"] == "transcript_patch"
                    for operation in event["operations"] if operation["op"] == "upsert"
                    and operation["item"]["type"] == "run_status"]
    assert status_items
    assert all(item.get("usage", {}).get("total_tokens") != 42 for item in status_items)
    if compact_count == 2:
        live_markers = set()
        for event in events:
            if event["type"] != "transcript_patch":
                continue
            for operation in event["operations"]:
                if operation["op"] != "upsert":
                    continue
                item = operation["item"]
                if item["type"] == "compact":
                    live_markers.add(item["id"])
                if item["type"] == "assistant_answer":
                    assert len(live_markers) == compact_count, "两次压缩边界必须在最终回答前实时送达"
        assert len(live_markers) == compact_count
    records = _records(runtime, run["run_id"])
    boundaries = [record for record in records if record.get("subtype") == "compact_boundary"]
    summaries = [record for record in records if record.get("subtype") == "compact_summary"]
    assert len(boundaries) == len(summaries) == compact_count
    assert not any(record["record_type"] == "child_run_started" for record in records)
    assert records[0]["target_node_id"] == run["target_node_id"]
    for boundary, summary in zip(boundaries, summaries):
        assert summary["data"]["boundary_message_id"] == boundary["message_id"]
        assert boundary["usage"]["total_tokens"] == 42
        before = records[:records.index(boundary)]
        declared = {call["ref"] for record in before for call in record.get("tool_calls", [])}
        committed = {record["ref"] for record in before if record["record_type"] == "tool_result_committed"}
        assert declared == committed
    restored = runtime.chat_manager.get_conversation(conversation["id"])
    assert len(restored.nodes) == 2
    usage = restored.nodes[run["target_node_id"]]["usage"]
    assert usage["branch_usage"]["total_tokens"] == 180_042 * compact_count + (15 if compact_count == 2 else 0)
    assert usage["active_context_usage"]["total_tokens"] < 180_000
    if compact_count == 2:
        assert usage["active_context_usage"]["total_tokens"] == 15
    transcript = runtime.client.get(f"/api/v1/conversations/{conversation['id']}/transcript",
                                    params={"node_id": run["target_node_id"]}).json()["items"]
    markers = [item for item in transcript if item["type"] == "compact"]
    assert len(markers) == compact_count
    assert len({item["id"] for item in markers}) == compact_count
    requests = runtime.mock_state.snapshot()["requests"]
    assert len(requests) == compact_count * 2 + (1 if compact_count == 2 else 0)
    assert all(request["stream"] for request in requests)
    assert runtime.mock_state.errors == 0


@pytest.mark.parametrize("independent_model", [False, True])
def test_http_subagent_global_model_and_compaction(http_v3_runtime, independent_model):
    runtime = http_v3_runtime
    registry = runtime.chat_manager.capability_registry
    registry.add_agents([AgentDefinition(name="implementer", tools=["read"])])
    parent_provider = dict(runtime.app.state.config_manager.data["provider"]["mock"])
    worker_provider = {**parent_provider, "name": "独立子代理接口", "models": ["mock-reviewer"]}
    settings = {
        "provider_id": "mock-worker" if independent_model else None,
        "model_id": "mock-reviewer" if independent_model else None,
        "compact_threshold": 100_000,
    }
    response = runtime.client.put("/api/v1/config", json={
        "provider_configs": {"mock-worker": worker_provider},
        "context_window": 200_000,
        "subagent": settings,
    })
    assert response.status_code == 200
    assert Config(runtime.app.state.config_manager.config_path).data["subagent"] == settings
    runtime.mock_state.config["script"] = "test_compact_loop"
    for name, sentinel in [("first", "FIRST"), ("second", "SECOND")]:
        (runtime.home / f"compact-loop-{name}.txt").write_text(f"MOCK_LOOP_FILE_{sentinel}", encoding="utf-8")
    conversation = _create_conversation(runtime, "子代理全局模型与独立压缩阈值")
    run = _start_run(runtime, conversation, "/fork test_compact_loop", "subagent-global-settings")
    finished = _wait_finished(runtime, run["run_id"])
    assert finished["status"] == "completed", finished
    records = _records(runtime, run["run_id"])
    expected_provider = "mock-worker" if independent_model else "mock"
    expected_model = "mock-reviewer" if independent_model else "mock-model"
    assert records[0]["kind"] == "subagent"
    assert records[0]["context"]["provider_id"] == expected_provider
    assert records[0]["context"]["model_id"] == expected_model
    requests = runtime.mock_state.snapshot()["requests"]
    assert len(requests) == 5
    assert all(request["model"] == expected_model and request["stream"] for request in requests)
    assert [bool(request["tools"]) for request in requests] == [True, False, True, False, True]
    boundaries = [record for record in records if record.get("subtype") == "compact_boundary"]
    summaries = [record for record in records if record.get("subtype") == "compact_summary"]
    assert len(boundaries) == len(summaries) == 2
    for boundary, summary in zip(boundaries, summaries):
        assert boundary["data"]["pre_tokens"] >= settings["compact_threshold"]
        assert summary["data"]["boundary_message_id"] == boundary["message_id"]
    transcript = runtime.client.get(f"/api/v1/runs/{run['run_id']}/transcript").json()["items"]
    assert len([item for item in transcript if item["type"] == "compact"]) == 2
    answer_index = next(index for index, item in enumerate(transcript) if item["type"] == "assistant_answer")
    assert answer_index > max(index for index, item in enumerate(transcript) if item["type"] == "compact")
    assert transcript[answer_index]["content"] == "同一运行内两次压缩完成，已读取最新摘要。"
    reloaded = RunManager(repository=SQLiteRunRepository(runtime.persistence))
    assert reloaded.timeline_snapshot(run["run_id"])["state"]["answer"] == "同一运行内两次压缩完成，已读取最新摘要。"
    restored = runtime.chat_manager.get_conversation(conversation["id"])
    assert len(restored.nodes) == 2
    assert not any(message.get("subtype") == "compact_summary"
                   for messages in runtime.chat_manager.canonical_messages_by_node(conversation["id"], list(restored.nodes)).values()
                   for message in messages)
    assert runtime.mock_state.errors == 0
    print(json.dumps({"independent_model": independent_model, "provider": expected_provider,
                      "models": [request["model"] for request in requests],
                      "compact_threshold": settings["compact_threshold"], "compact_count": len(boundaries),
                      "request_count": len(requests), "status": finished["status"]}, ensure_ascii=False))


def test_http_manual_compact_keeps_reported_summary_usage(http_v3_runtime):
    runtime = http_v3_runtime
    runtime.mock_state.config["script"] = "test_compact_summary"
    conversation = _create_conversation(runtime, "手动压缩用量")
    first = _start_run(runtime, conversation, "test_auto_compact", "manual-compact-first")
    assert _wait_finished(runtime, first["run_id"])["status"] == "completed"
    response = runtime.client.post(f"/api/v1/conversations/{conversation['id']}/compact", json={
        "model_id": "mock-model", "provider_id": "mock",
    })
    assert response.status_code == 200
    compact = response.json()
    assert compact["tokens_used"] == 42
    assert compact["trigger"] == "manual"
    tree_response = runtime.client.get(f"/api/v1/conversations/{conversation['id']}/tree")
    assert tree_response.status_code == 200
    compact_node = next(node for node in tree_response.json()["nodes"] if node["id"] == compact["node_id"])
    assert compact_node["user_subtype"] == "compact_summary"
    assert compact_node["user_content"] == ""
    second = _start_run(runtime, conversation, "test_after_compact", "manual-compact-second",
                        parent_node_id=compact["node_id"])
    assert _wait_finished(runtime, second["run_id"])["status"] == "completed"
    restored = runtime.chat_manager.get_conversation(conversation["id"])
    assert restored.nodes[compact["node_id"]]["usage"]["turn_usage"]["total_tokens"] == 42
    assert restored.nodes[second["target_node_id"]]["usage"]["branch_usage"]["total_tokens"] == 180_057


def test_http_native_reasoning_survives_runtime_reopen(tmp_path, mock_server):
    with _open_http_v3_runtime(tmp_path, mock_server) as runtime:
        (runtime.home / "hello.txt").write_text("MOCK_FILE_SENTINEL_HELLO", encoding="utf-8")
        conversation = _create_conversation(runtime, "原生推理续接")
        first = _start_run(runtime, conversation, "test_reasoning_history", "reasoning-first", model_id="kimi-k2.6")
        assert _wait_finished(runtime, first["run_id"])["status"] == "completed"
        assistants = [record for record in _records(runtime, first["run_id"])
                      if record["record_type"] == "message_committed" and record["role"] == "assistant"]
        assert [record["reasoning"]["inline"] for record in assistants] == ["MOCK_REASONING_STEP_1", "MOCK_REASONING_STEP_2"]
        continuation = runtime.mock_state.snapshot()["requests"][1]["messages"]
        tool_call = next(message for message in continuation if message.get("tool_calls"))
        assert tool_call["reasoning_content"] == "MOCK_REASONING_STEP_1"
        assert next(message for message in continuation if message["role"] == "tool")["tool_call_id"] == tool_call["tool_calls"][0]["id"]

    with _open_http_v3_runtime(tmp_path, mock_server) as runtime:
        second = _start_run(runtime, conversation, "test_reasoning_replay", "reasoning-second",
                            parent_node_id=first["target_node_id"], model_id="kimi-k2.6")
        assert _wait_finished(runtime, second["run_id"])["status"] == "completed"
        replayed = [message for message in runtime.mock_state.snapshot()["requests"][-1]["messages"]
                    if message["role"] == "assistant"]
        assert [message["reasoning_content"] for message in replayed] == ["MOCK_REASONING_STEP_1", "MOCK_REASONING_STEP_2"]
        assert runtime.mock_state.errors == 0


def test_http_prompt_commands_are_expanded_only_in_provider_requests(http_v3_runtime):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime, "斜杠命令真实请求")
    source = _start_run(runtime, conversation, "echo:MOCK_REFER_SOURCE", "refer-source")
    assert _wait_finished(runtime, source["run_id"])["status"] == "completed"
    for index, (script, command) in enumerate([
        ("test_review_context", "/review MOCK_REVIEW_TARGET"),
        ("test_refer_context", f"/refer node:{source['target_node_id']} MOCK_REFER_QUESTION"),
    ]):
        runtime.mock_state.config["script"] = script
        run = _start_run(runtime, conversation, command, f"prompt-{index}")
        assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
        user = next(record for record in _records(runtime, run["run_id"])
                    if record["record_type"] == "message_committed" and record["role"] == "user")
        assert user["content"] == {"inline": command}
        assert runtime.mock_state.snapshot()["requests"][-1]["messages"][-1]["content"] != command


def test_http_upstream_rejection_before_output_does_not_create_an_assistant(http_v3_runtime):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime, "上游拒绝缺失上下文")
    run = _start_run(runtime, conversation, "test_after_compact", "missing-summary")
    finished = _wait_finished(runtime, run["run_id"])
    assert finished["status"] == "failed"
    records = _records(runtime, run["run_id"])
    assert [record["role"] for record in records if record["record_type"] == "message_committed"] == ["user"]
    assert records[-1]["record_type"] == "run_finished"
    assert "MOCK_COMPACT_MEMORY" in json.dumps(records[-1], ensure_ascii=False)
    # 现有适配器会精简参数重发；三种请求都不能绕过缺失上下文的校验。
    assert runtime.mock_state.errors == runtime.mock_state.stream_request_count == 3


@pytest.mark.parametrize("request_limit,continuation_limit", [(0, 0), (2, 0), (0, 2)])
def test_http_retry_limits_apply_without_restarting_and_preserve_partial_updates(
    http_v3_runtime, request_limit, continuation_limit,
):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime, "按错误类型重试")
    warmup = _start_run(runtime, conversation, "test1", "warmup")
    assert _wait_finished(runtime, warmup["run_id"])["status"] == "completed"
    previous_requests = runtime.mock_state.stream_request_count

    endpoint = "/api/v1/config"
    assert runtime.client.get(endpoint).json()["model_retries"] == {"request": {}, "continuation": {}}
    for stage, limit in (("request", request_limit), ("continuation", continuation_limit)):
        response = runtime.client.put(endpoint, json={"model_retries": {stage: {"rate_limit": limit}}})
        assert response.status_code == 200
    assert runtime.client.get(endpoint).json()["model_retries"] == {
        "request": {"rate_limit": request_limit}, "continuation": {"rate_limit": continuation_limit},
    }

    runtime.mock_state.config.update(script="test6", fail_first=100)
    run = _start_run(runtime, conversation, "test6", "rate-limit")
    assert _wait_finished(runtime, run["run_id"])["status"] == "failed"
    expected_retries = request_limit + continuation_limit
    assert runtime.mock_state.stream_request_count - previous_requests == 1 + expected_retries
    records = _records(runtime, run["run_id"])
    assert [
        record["retry_count"] for record in records
        if record["record_type"] == "provider_status" and record["phase"] == "retrying"
    ] == list(range(1, expected_retries + 1))
    assert [record["role"] for record in records if record["record_type"] == "message_committed"] == ["user"]

    response = runtime.client.put(endpoint, json={"model_retries": {"request": {"rate_limit": None}}})
    assert response.status_code == 200
    assert runtime.client.get(endpoint).json()["model_retries"] == {
        "request": {"rate_limit": None}, "continuation": {"rate_limit": continuation_limit},
    }


def test_http_idle_timeout_retries_last_complete_loop_in_same_run(http_v3_runtime):
    runtime = http_v3_runtime
    response = runtime.client.put("/api/v1/config", json={
        "model_transport": {"stream_idle_timeout_seconds": 0.2},
    })
    assert response.status_code == 200
    (runtime.home / "hello.txt").write_text("MOCK_RETRY_FIRST_FILE", encoding="utf-8")
    (runtime.home / "retry.txt").write_text("MOCK_RETRY_SECOND_FILE", encoding="utf-8")
    conversation = _create_conversation(runtime, "流式超时从完整轮次重试")
    run = _start_run(runtime, conversation, "test_retry_same_run stop_window=1", "timeout-retry")
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    events = _stream_events(runtime, run["run_id"])
    records = _records(runtime, run["run_id"])
    assert len(runtime.run_manager.list_runs(conversation["id"])) == 1
    assert not any(event["type"] == "run_discovered" for event in events)
    assert any(record["record_type"] == "provider_status" and record["phase"] == "retrying" for record in records)
    assert [record["ref"] for record in records if record["record_type"] == "tool_result_committed"] == [0, 1]
    assert [record["role"] for record in records if record["record_type"] == "message_committed"] == [
        "user", "assistant", "assistant", "assistant",
    ]
    assert len([record for record in records if record["record_type"] == "usage_committed"]) == 1
    expected_tokens = sum(
        record["usage"]["total_tokens"] for record in records
        if record["record_type"] == "usage_committed"
        or (record["record_type"] == "message_committed" and record["role"] == "assistant")
    )
    usage = runtime.client.get("/api/v1/usage/stats", params={"period": "total"}).json()["totals"]
    assert usage["calls"] == 4
    assert usage["total_tokens"] == expected_tokens
    node = runtime.chat_manager.get_conversation(conversation["id"]).nodes[run["target_node_id"]]
    assert node["usage"]["turn_usage"]["total_tokens"] == expected_tokens
    assert not any("中断的思考不应保留。" in json.dumps(record, ensure_ascii=False) for record in records)
    assert records[-1]["record_type"] == "run_finished"

    requests = runtime.mock_state.snapshot()["requests"]
    assert len(requests) == 4
    assert runtime.mock_state.errors == 0
    retry_messages = requests[2]["messages"]
    assert [message["content"] for message in retry_messages if message["role"] == "user"][-1] == "test_retry_same_run stop_window=1"
    assert any(message["role"] == "tool" and "MOCK_RETRY_FIRST_FILE" in message["content"] for message in retry_messages)
    assert "中断的思考不应保留。" not in json.dumps(retry_messages, ensure_ascii=False)
    assert "Continue from where you left off." not in json.dumps(retry_messages, ensure_ascii=False)
    items = []
    for event in events:
        if event["type"] != "transcript_patch":
            continue
        if event["reset"]:
            items = []
        for operation in event["operations"]:
            if operation["op"] == "remove":
                items = [item for item in items if item["id"] != operation["id"]]
            elif operation["op"] == "append_text":
                item = next(item for item in items if item["id"] == operation["id"])
                block = next(block for block in item["blocks"] if block["id"] == operation["block_id"])
                block["content"] += operation["text"]
            else:
                items = [item for item in items if item["id"] != operation["item"]["id"]]
                items.insert(operation["index"], operation["item"])
    live_answers = "".join(item["content"] for item in items if item["type"] == "assistant_answer")
    assert live_answers == "同一运行重试完成。"
    assert "中断的思考不应保留。" not in json.dumps(items, ensure_ascii=False)
    assert not any(item["type"] == "run_status" for item in items)
    snapshot = TranscriptAssembler(runtime.persistence).snapshot(conversation["id"], run["target_node_id"])
    assert snapshot["items"] == items


@pytest.mark.parametrize("failures,manual_retries,total_calls", [(2, 1, 5), (4, 2, 7)])
def test_http_manual_retry_reuses_failed_run_and_counts_usage_once(
    http_v3_runtime, failures, manual_retries, total_calls,
):
    runtime = http_v3_runtime
    response = runtime.client.put("/api/v1/config", json={
        "model_transport": {"stream_idle_timeout_seconds": 0.2},
    })
    assert response.status_code == 200
    (runtime.home / "hello.txt").write_text("MOCK_RETRY_FIRST_FILE", encoding="utf-8")
    (runtime.home / "retry.txt").write_text("MOCK_RETRY_SECOND_FILE", encoding="utf-8")
    conversation = _create_conversation(runtime, "手动重试保留运行编号")
    run = _start_run(runtime, conversation, f"test_retry_same_run failures={failures} stop_window=1", "manual-retry")
    assert _wait_finished(runtime, run["run_id"])["status"] == "failed"
    before = _records(runtime, run["run_id"])
    assert sum(record["record_type"] == "usage_committed" for record in before) == 2
    assert runtime.client.get("/api/v1/usage/stats", params={"period": "total"}).json()["totals"]["calls"] == 3

    for attempt in range(manual_retries):
        retried = runtime.client.post(f"/api/v1/runs/{run['run_id']}/retry")
        assert retried.status_code == 202
        assert retried.json()["run_id"] == run["run_id"]
        assert retried.json()["target_node_id"] == run["target_node_id"]
        expected_status = "completed" if attempt == manual_retries - 1 else "failed"
        assert _wait_finished(runtime, run["run_id"])["status"] == expected_status
    records = _records(runtime, run["run_id"])
    assert len(runtime.run_manager.list_runs(conversation["id"])) == 1
    assert len([record for record in records if record["record_type"] == "run_finished"]) == 1
    assert [record["ref"] for record in records if record["record_type"] == "tool_result_committed"] == [0, 1]
    assert sum(record["record_type"] == "usage_committed" for record in records) == failures
    usage_stats = runtime.client.get("/api/v1/usage/stats", params={"period": "total"}).json()["totals"]
    assert usage_stats["calls"] == total_calls
    assert usage_stats["total_tokens"] == sum(
        record["usage"]["total_tokens"] for record in records
        if record["record_type"] == "usage_committed"
        or (record["record_type"] == "message_committed" and record["role"] == "assistant")
    )
    assert runtime.client.post(f"/api/v1/runs/{run['run_id']}/retry").status_code == 409
    requests = runtime.mock_state.snapshot()["requests"]
    assert len(requests) == total_calls
    assert runtime.mock_state.errors == 0
    manual_request = requests[-2]["messages"]
    assert any(message["role"] == "tool" and "MOCK_RETRY_FIRST_FILE" in message["content"] for message in manual_request)
    assert "中断的思考不应保留。" not in json.dumps(manual_request, ensure_ascii=False)
    assert "Continue from where you left off." not in json.dumps(manual_request, ensure_ascii=False)
    snapshot = TranscriptAssembler(runtime.persistence).snapshot(conversation["id"], run["target_node_id"])
    assert "同一运行重试完成。" in json.dumps(snapshot, ensure_ascii=False)
    assert "中断的思考不应保留。" not in json.dumps(snapshot, ensure_ascii=False)


def test_http_continue_reuses_stopped_run(http_v3_runtime):
    runtime = http_v3_runtime
    (runtime.home / "hello.txt").write_text("MOCK_RETRY_FIRST_FILE", encoding="utf-8")
    (runtime.home / "retry.txt").write_text("MOCK_RETRY_SECOND_FILE", encoding="utf-8")
    conversation = _create_conversation(runtime, "停止后沿原运行继续")
    run = _start_run(runtime, conversation, "test_retry_same_run stop_window=3", "stopped-continue")
    _wait_value(lambda: len(runtime.mock_state.snapshot()["requests"]) == 2)
    assert runtime.client.post(f"/api/v1/runs/{run['run_id']}/stop").status_code == 200
    assert _wait_finished(runtime, run["run_id"])["status"] == "cancelled"
    _wait_value(lambda: runtime.mock_state.snapshot()["active_streams"] == 0)
    records = _records(runtime, run["run_id"])
    permission_mode = records[0]["context"]["permission_mode"]
    snapshot = TranscriptAssembler(runtime.persistence).snapshot(conversation["id"], run["target_node_id"])
    assert snapshot["items"][-1]["status"] == "stopped"

    continued = runtime.client.post(f"/api/v1/runs/{run['run_id']}/retry")
    assert continued.status_code == 202
    assert continued.json()["run_id"] == run["run_id"]
    assert continued.json()["target_node_id"] == run["target_node_id"]
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    records = _records(runtime, run["run_id"])
    assert len(runtime.run_manager.list_runs(conversation["id"])) == 1
    assert records[0]["context"]["permission_mode"] == permission_mode
    assert sum(record["record_type"] == "message_committed" and record["role"] == "user" for record in records) == 1
    assert sum(record["record_type"] == "run_finished" for record in records) == 1
    assert not any(record["record_type"] == "run_stop_requested" for record in records)
    assert [record["ref"] for record in records if record["record_type"] == "tool_result_committed"] == [0, 1]
    snapshot = TranscriptAssembler(runtime.persistence).snapshot(conversation["id"], run["target_node_id"])
    assert "同一运行重试完成。" in json.dumps(snapshot, ensure_ascii=False)
    assert not any(item["type"] == "run_status" for item in snapshot["items"])
    requests = runtime.mock_state.snapshot()["requests"]
    assert [sum("本次请求发送时间：" in message["content"] for message in request["messages"])
            for request in requests] == [1, *([0] * (len(requests) - 1))]
    assert runtime.mock_state.errors == 0


@pytest.mark.parametrize("command,expected_tokens,partial_text", [
    ("test9 prompt_tokens=123 completion_tokens=17", 140, "test9 不完整输出。"),
    ("test10", None, None),
])
def test_p1_01_failed_chat_keeps_canonical_records_and_node_binding(http_v3_runtime, command, expected_tokens, partial_text):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime, "P1 chat failure")
    run = _start_run(runtime, conversation, command, "p1-chat-failed")

    finished = _wait_finished(runtime, run["run_id"])
    records = _records(runtime, run["run_id"])

    assert finished["kind"] == RunKind.CHAT.value
    assert finished["status"] == RunStatus.FAILED.value
    assert [
        record["role"]
        for record in records
        if record["record_type"] == "message_committed"
    ] == (["user", "assistant"] if partial_text else ["user"])
    if partial_text:
        partial = next(record for record in records if record.get("role") == "assistant")
        assert partial["content"]["inline"] == partial_text
        assert partial["audience"] == "transcript" and partial["interrupted"]
        assert not partial.get("tool_calls") and not partial.get("model_state_items")
    failed_usage = next(record for record in records if record["record_type"] == "usage_committed")
    if expected_tokens is not None:
        assert failed_usage["usage"]["total_tokens"] == expected_tokens
        assert failed_usage["usage"]["input_tokens"] == 123
        assert failed_usage["usage"]["output_tokens"] == 17
    else:
        # 断流没有上游 usage；保留现有适配器的估算值，不伪造供应商用量。
        assert failed_usage["usage"]["total_tokens"] > 0
        assert failed_usage["usage"]["output_tokens"] > 0
    assert records[-1]["record_type"] == "run_finished"
    assert records[-1]["status"] == RunStatus.FAILED.value
    assert runtime.mock_state.stream_request_count == 1
    transcript = runtime.client.get(
        f"/api/v1/conversations/{conversation['id']}/transcript",
        params={"node_id": run["target_node_id"]},
    )
    assert transcript.status_code == 200
    assert not any(item["type"] == "assistant_answer" for item in transcript.json()["items"])
    reopened = TranscriptAssembler(runtime.persistence).snapshot(conversation["id"], run["target_node_id"])
    assert not any(item["type"] == "assistant_answer" for item in reopened["items"])
    if partial_text:
        assert partial_text in json.dumps(reopened["items"], ensure_ascii=False)
    assert transcript.json()["items"][-1]["type"] == "run_status"
    with runtime.persistence.connect() as connection:
        binding = connection.execute(
            "SELECT node_id, ordinal FROM node_runs WHERE run_id = ?",
            (run["run_id"],),
        ).fetchone()
    assert dict(binding) == {"node_id": run["target_node_id"], "ordinal": 0}


def test_p1_02_side_question_stays_in_run_without_creating_tree_node(
    http_v3_runtime,
):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime, "P1 side question")
    anchor_node_id = conversation["current_node_id"]
    main_run = _start_run(runtime, conversation, "test1", "p1-side-question-main")
    _wait_finished(runtime, main_run["run_id"])
    tree_before = runtime.client.get(f"/api/v1/conversations/{conversation['id']}/tree").json()
    assert tree_before["current_node_id"] == main_run["target_node_id"]
    assembler = TranscriptAssembler(runtime.persistence)
    anchor_before = assembler.snapshot(conversation["id"], anchor_node_id)
    requests_before = runtime.mock_state.stream_request_count
    run = _start_run(runtime, conversation, "/btw test1", "p1-side-question")

    finished = _wait_finished(runtime, run["run_id"])
    records = runtime.run_manager.read_records(run["run_id"], 0)
    run_snapshot = assembler.run_snapshot(finished, records)
    anchor_after = assembler.snapshot(conversation["id"], anchor_node_id)
    tree = runtime.client.get(f"/api/v1/conversations/{conversation['id']}/tree")

    assert finished["kind"] == RunKind.SIDE_QUESTION.value
    assert finished["status"] == RunStatus.COMPLETED.value
    assert run["anchor_node_id"] == anchor_node_id
    assert run["target_node_id"] is None
    assert runtime.mock_state.stream_request_count == requests_before + 1
    with runtime.persistence.connect() as conn:
        assert conn.execute("SELECT 1 FROM node_runs WHERE run_id = ?", (run["run_id"],)).fetchone() is None
    assert next(record for record in records if record.get("role") == "user")["content"] == {"inline": "/btw test1"}
    assert [item["type"] for item in run_snapshot["items"]] == ["assistant_answer"]
    assert "这是 test1 的固定回答。" in run_snapshot["items"][0]["content"]
    assert anchor_after["items"] == anchor_before["items"]
    assert tree.status_code == 200
    assert tree.json() == tree_before


def test_p1_03_direct_response_bypasses_model_and_reloads_from_completed_sql(
    http_v3_runtime,
    monkeypatch,
):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime, "P1 direct response")
    request_count = runtime.mock_state.stream_request_count

    async def forbidden_model_stream(*args, **kwargs):
        raise AssertionError("direct response must not call ChatManager model stream")
        yield

    monkeypatch.setattr(runtime.chat_manager, "send_message_stream", forbidden_model_stream)
    run = _start_run(runtime, conversation, "/status", "p1-direct-response")
    finished = _wait_finished(runtime, run["run_id"])
    reloaded = TranscriptAssembler(runtime.persistence).snapshot(
        conversation["id"], run["target_node_id"]
    )

    assert finished["kind"] == RunKind.DIRECT_RESPONSE.value
    assert finished["status"] == RunStatus.COMPLETED.value
    assert runtime.mock_state.stream_request_count == request_count
    assert [item["type"] for item in reloaded["items"]] == [
        "user_message",
        "assistant_answer",
    ]
    assert "ChatTree status" in reloaded["items"][1]["content"]
    assert not runtime.run_manager.journal.path_for(
        conversation["id"], run["run_id"]
    ).exists()


def test_p1_08_same_node_continuation_orders_runs_and_hides_model_only_message(
    http_v3_runtime,
):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime, "P1 same node continuation")
    first = _start_run(runtime, conversation, "test1", "p1-continuation-first")
    _wait_finished(runtime, first["run_id"])
    node_id = first["target_node_id"]
    assembler = TranscriptAssembler(runtime.persistence)
    visible_before = assembler.snapshot(conversation["id"], node_id)

    async def create_continuation():
        continued = await runtime.run_manager.create_run(
            conversation_id=conversation["id"],
            kind=RunKind.CHAT,
            anchor_node_id=node_id,
            target_node_id=node_id,
            created_by_run_id=first["run_id"],
            summary="自动续写",
            metadata={
                "provider_id": "mock",
                "model_id": "mock-model",
                "permission_mode": "default",
                "task_context_mode": "attached",
            },
            initial_records=[canonical_run_record("message_committed", {
                "message_id": "p1-hidden-continuation",
                "role": "user",
                "content": runtime.run_manager.stored_text("Continue from where you left off."),
                "audience": "model",
                "created_at": 1.0,
            })],
        )
        await runtime.run_manager.append_event(
            continued.run_id,
            canonical_run_record("message_committed", {
                "message_id": "p1-continuation-answer",
                "role": "assistant",
                "content": runtime.run_manager.stored_text("续写回答"),
                "audience": "both",
                "round_index": 0,
                "created_at": 2.0,
            }),
        )
        await runtime.run_manager.finish_run(continued.run_id, RunStatus.COMPLETED)
        return continued.run_id

    continued_run_id = runtime.client.portal.call(create_continuation)
    visible_after = TranscriptAssembler(runtime.persistence).snapshot(
        conversation["id"], node_id
    )
    continued_records = _records(runtime, continued_run_id)
    with runtime.persistence.connect() as connection:
        bindings = connection.execute(
            "SELECT run_id, ordinal FROM node_runs WHERE node_id = ? ORDER BY ordinal",
            (node_id,),
        ).fetchall()

    assert [(row["run_id"], row["ordinal"]) for row in bindings] == [
        (first["run_id"], 0),
        (continued_run_id, 1),
    ]
    assert continued_records[1]["record_type"] == "message_committed"
    assert continued_records[1]["audience"] == "model"
    assert visible_after["items"][0] == visible_before["items"][0]
    assert [item["content"] for item in visible_after["items"] if item["type"] == "assistant_answer"] == [
        visible_before["items"][-1]["content"] + "续写回答",
    ]
    assert "Continue from where you left off." not in json.dumps(
        visible_after["items"], ensure_ascii=False
    )


@pytest.mark.parametrize("operation", ["replace", "create", "overwrite", "patch"])
def test_mock_provider_file_diffs_persist_full_snapshots_and_arguments(
    http_v3_runtime, monkeypatch, operation,
):
    from mock_provider.scripts import Content, Finish, SCENARIOS, ToolCall

    runtime = http_v3_runtime
    runtime.mock_state.config["chunk_size"] = 256
    target = runtime.home / "large.txt"
    before = "".join(f"原始第{i:04d}行，用于核对完整文件差异附件。\n" for i in range(1, 1201))
    after = before.replace("原始第0600行，用于核对完整文件差异附件。\n", "修改行\n\n")
    if operation != "create":
        target.write_text(before, encoding="utf-8", newline="\n")
    if operation == "replace":
        arguments = {"operation": operation, "path": target.name, "replacements": [{
            "old": "原始第0600行，用于核对完整文件差异附件。\n", "new": "修改行\n\n",
        }]}
    elif operation in {"create", "overwrite"}:
        after = before + "完整创建或覆盖参数末尾标记\n"
        arguments = {"operation": operation, "path": target.name, "content": after}
    else:
        other = runtime.home / "other.txt"
        other.write_text("补丁原始行\n", encoding="utf-8", newline="\n")
        arguments = {"operation": operation, "patch": (
            "--- a/large.txt\n+++ b/large.txt\n@@ -600 +600,2 @@\n"
            "-原始第0600行，用于核对完整文件差异附件。\n+修改行\n+\n"
            "--- a/other.txt\n+++ b/other.txt\n@@ -1 +1 @@\n-补丁原始行\n+补丁修改行\n"
        )}
    expected = {str(target): {
        "before": "" if operation == "create" else before,
        "after": after,
        "existed": operation != "create",
    }}
    if operation == "patch":
        expected[str(other)] = {"before": "补丁原始行\n", "after": "补丁修改行\n", "existed": True}
    encoded_arguments = json.dumps(arguments, ensure_ascii=False)
    calls = [ToolCall("edit", encoded_arguments)]
    if operation == "overwrite":
        calls.insert(0, ToolCall("read", json.dumps({"path": target.name, "line_count": 1200})))
    scenario = {index: [call, Finish("tool_calls")] for index, call in enumerate(calls)}
    scenario[len(calls)] = [Content("文件差异验收完成。"), Finish()]
    monkeypatch.setitem(SCENARIOS, "test_file_diff", scenario)

    conversation = _create_conversation(runtime, "文件差异模拟提供方验收")
    run = _start_run(runtime, conversation, "test_file_diff", "file-diff-" + operation, permission_mode="full_allow")
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    records = _records(runtime, run["run_id"])
    results = [record for record in records if record["record_type"] == "tool_result_committed"]
    assert len(results) == len(calls) and all(result["status"] == "completed" for result in results)
    result = results[-1]
    assert "before" not in json.loads(result["output"])
    assert "after" not in json.loads(result["output"])
    response = runtime.client.get(
        f"/api/v1/tool-results/{result['result_id']}",
        params={"conversation_id": conversation["id"], "offset": 0, "limit": 1},
    )
    assert response.status_code == 200
    assert response.json()["diff_before"] == expected
    assert len(response.json()["content"]) == 1
    transcript = runtime.client.get(
        f"/api/v1/conversations/{conversation['id']}/transcript",
        params={"node_id": run["target_node_id"]},
    ).json()
    block = next(block for item in transcript["items"] if item["type"] == "assistant_process"
                 for block in item["blocks"] if block.get("tool_result_id") == result["result_id"])
    assert block["args_preview"] == encoded_arguments
    assert target.read_text(encoding="utf-8") == after
    if operation in {"create", "overwrite"}:
        assert len(block["args_preview"]) > 4096
    model_tool_message = next(message for message in reversed(runtime.mock_state.requests[-1]["messages"])
                              if message["role"] == "tool")
    assert "before" not in json.loads(model_tool_message["content"])
    assert "after" not in json.loads(model_tool_message["content"])
    assert records[-1]["record_type"] == "run_finished"
    assert not runtime.run_manager.journal.path_for(conversation["id"], run["run_id"]).exists()
    assert runtime.mock_state.errors == 0


def test_request_time_follows_new_user_message_without_changing_history(http_v3_runtime, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from backend.core.prompts import types as prompt_types
    from mock_provider.scripts import Content, Finish, SCENARIOS, ToolCall, VerifyToolResult

    runtime = http_v3_runtime
    now = datetime(2026, 11, 14, 23, 59, 59, tzinfo=timezone(timedelta(hours=8)))
    def request_now():
        nonlocal now
        value = now
        now += timedelta(seconds=1)
        return SimpleNamespace(astimezone=lambda: value)
    monkeypatch.setattr(prompt_types, "datetime", SimpleNamespace(now=request_now))
    (runtime.home / "clock.txt").write_text("时间验证", encoding="utf-8")
    scenario = "test_request_time_cache_prefix"
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [ToolCall("read", '{"path":"clock.txt"}'), Finish("tool_calls")],
        1: [VerifyToolResult("时间验证"), Content("完成"), Finish("stop")],
    })
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, scenario, scenario)
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    requests = runtime.mock_state.snapshot()["requests"]
    assert len(requests) == 2
    first, second = [request["messages"] for request in requests]
    assert first[-1] == {"role": "system", "content": "本次请求发送时间：2026-11-14 23:59:59 UTC+8"}
    assert all("本次请求发送时间：" not in message["content"] for message in second)
    assert second[:len(first) - 1] == first[:-1]
    assert second[-1]["role"] == "tool"
    assert not any("本次请求发送时间" in json.dumps(record, ensure_ascii=False) for record in _records(runtime, run["run_id"]))

    followup = _start_run(
        runtime, conversation, "echo:继续核对", scenario + "-followup",
        parent_node_id=run["target_node_id"],
    )
    assert _wait_finished(runtime, followup["run_id"])["status"] == "completed"
    assert followup["target_node_id"] != run["target_node_id"]
    requests = runtime.mock_state.snapshot()["requests"]
    assert len(requests) == 3
    third = requests[2]["messages"]
    assert third[-1] == {"role": "system", "content": "本次请求发送时间：2026-11-15 00:00:00 UTC+8"}
    assert third[:len(first) - 1] == first[:-1]
    assert all("本次请求发送时间：" not in message["content"] for message in third[:-1])
    assert requests[2]["tools"] == requests[1]["tools"]
