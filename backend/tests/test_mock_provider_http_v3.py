from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
from types import SimpleNamespace
import time
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api.errors import RequestBoundaryMiddleware, install_error_handlers
from backend.api.router import api_v1_router
from backend.core.agents import AgentMailbox, SubagentExecutor
from backend.core.capabilities.registry import CapabilityRegistry
from backend.core.capabilities.types import AgentDefinition
from backend.core.chat.canonical_reader import tool_history_by_node
from backend.core.chat.chat_manager import ChatManager
from backend.core.command_runtime import CommandExecutor
from backend.core.config.config import Config, DEFAULT_MODEL_TRANSPORT, cfg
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


@pytest.fixture()
def http_v3_runtime(tmp_path: Path, mock_server):
    base_url, mock_state = mock_server
    previous_config = cfg.data
    runtime_config = {
        "provider": {
            "mock": {
                "name": "Mock",
                "base_url": base_url,
                "api_key": "mock",
                "models": ["mock-model"],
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
    run_repository = SQLiteRunRepository(persistence)
    task_repository = SQLiteTaskRepository(persistence)
    run_manager = RunManager(repository=run_repository)
    producer_registry = ProducerRegistry.for_run_manager(run_manager)
    coordinator = RunStartCoordinator(run_manager, producer_registry)
    plan_ledger = PlanLedger(repository=SQLitePlanRepository(persistence))
    task_service = ActiveTaskService(repository=task_repository)
    task_service.run_manager = run_manager
    run_manager.task_service = task_service

    tool_manager = ToolManager(runtime_config, chat_repository=chat_repository)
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
) -> dict:
    payload = {
        "content": content,
        "parent_node_id": parent_node_id or conversation["current_node_id"],
        "provider_id": "mock",
        "model_id": "mock-model",
    }
    if permission_mode is not None:
        payload["tool_permission_mode"] = permission_mode
    response = runtime.client.post(
        f"/api/v1/conversations/{conversation['id']}/messages/runs",
        headers={"Idempotency-Key": key},
        json=payload,
    )
    assert response.status_code == 202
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
    revisions = [
        event["revision"]
        for event in [*first_events, *resumed]
        if event.get("type") == "transcript_patch"
    ]
    assert revisions == list(range(revisions[0], revisions[0] + len(revisions)))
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


def test_p1_01_failed_chat_keeps_canonical_records_and_node_binding(http_v3_runtime):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime, "P1 chat failure")
    run = _start_run(runtime, conversation, "test9", "p1-chat-failed")

    finished = _wait_finished(runtime, run["run_id"])
    records = _records(runtime, run["run_id"])

    assert finished["kind"] == RunKind.CHAT.value
    assert finished["status"] == RunStatus.FAILED.value
    assert [
        record["role"]
        for record in records
        if record["record_type"] == "message_committed"
    ] == ["user"]
    assert records[-1]["record_type"] == "run_finished"
    assert records[-1]["status"] == RunStatus.FAILED.value
    with runtime.persistence.connect() as connection:
        binding = connection.execute(
            "SELECT node_id, ordinal FROM node_runs WHERE run_id = ?",
            (run["run_id"],),
        ).fetchone()
    assert dict(binding) == {"node_id": run["target_node_id"], "ordinal": 0}


def test_p1_02_side_question_uses_visible_side_node_without_polluting_anchor_transcript(
    http_v3_runtime,
):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime, "P1 side question")
    anchor_node_id = conversation["current_node_id"]
    assembler = TranscriptAssembler(runtime.persistence)
    anchor_before = assembler.snapshot(conversation["id"], anchor_node_id)
    run = _start_run(runtime, conversation, "/btw test1", "p1-side-question")

    finished = _wait_finished(runtime, run["run_id"])
    side_snapshot = assembler.snapshot(conversation["id"], run["target_node_id"])
    anchor_after = assembler.snapshot(conversation["id"], anchor_node_id)

    assert finished["kind"] == RunKind.SIDE_QUESTION.value
    assert finished["status"] == RunStatus.COMPLETED.value
    assert run["target_node_id"] != anchor_node_id
    assert [item["type"] for item in side_snapshot["items"]] == [
        "user_message",
        "assistant_answer",
    ]
    assert side_snapshot["items"][0]["content"] == "/btw test1"
    assert "这是 test1 的固定回答。" in side_snapshot["items"][1]["content"]
    assert anchor_after["items"] == anchor_before["items"]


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
    assert visible_after["items"][:len(visible_before["items"])] == visible_before["items"]
    assert visible_after["items"][-1]["type"] == "assistant_answer"
    assert visible_after["items"][-1]["content"] == "续写回答"
    assert "Continue from where you left off." not in json.dumps(
        visible_after["items"], ensure_ascii=False
    )
