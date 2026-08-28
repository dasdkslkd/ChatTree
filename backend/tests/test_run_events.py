from __future__ import annotations

from copy import deepcopy

import pytest

from backend.core.runs.events import (
    EVENT_TYPES,
    RunEventSequence,
    ToolRefRegistry,
    canonical_run_event,
    canonical_stream_text_event,
    canonical_usage_event,
    decode_event_row,
    encode_event_row,
    indexed_run_event,
    validate_event_payload,
    validate_event_rows,
    validate_journal_header,
)
from backend.core.runs.timeline import RunTimelineReducer


def test_stream_content_is_process_content_until_run_finishes():
    assert canonical_stream_text_event("content_delta", "answer") == {
        "event_type": "process_content_delta",
        "text": "answer",
    }
    assert canonical_stream_text_event("reasoning_delta", "think") == {
        "event_type": "reasoning_delta",
        "text": "think",
    }
    assert canonical_stream_text_event("content_delta", "") is None


def test_event_sequence_rejects_duplicate_tool_identity_and_progress():
    sequence = RunEventSequence(kind="subagent")
    sequence.append([0, "tool_call_declared", {
        "ref": 0,
        "tool_call_id": "call-1",
        "name": "read",
    }])
    with pytest.raises(ValueError, match="tool_call_id"):
        sequence.append([1, "tool_call_declared", {
            "ref": 1,
            "tool_call_id": "call-1",
            "name": "read",
        }])

    sequence = RunEventSequence(kind="subagent")
    sequence.append([0, "tool_call_declared", {
        "ref": 0,
        "tool_call_id": "call-1",
        "name": "read",
    }])
    sequence.append([1, "tool_calls_committed", {"refs": [0]}])
    with pytest.raises(ValueError, match="committed only once"):
        sequence.append([2, "tool_calls_committed", {"refs": [0]}])

    sequence = RunEventSequence(kind="subagent")
    sequence.append([0, "tool_call_declared", {
        "ref": 0,
        "tool_call_id": "call-1",
        "name": "read",
    }])
    sequence.append([1, "tool_calls_committed", {"refs": [0]}])
    sequence.append([2, "tool_execution_started", {"ref": 0}])
    progress = {"ref": 0, "phase": "reading", "message": "file"}
    sequence.append([3, "tool_progress", progress])
    with pytest.raises(ValueError, match="duplicate tool progress"):
        sequence.append([4, "tool_progress", progress])


def test_event_sequence_requires_cumulative_usage_to_advance():
    sequence = RunEventSequence(kind="subagent")
    sequence.append([0, "usage_updated", {
        "input_tokens": 5,
        "output_tokens": 3,
        "total_tokens": 8,
        "cached_tokens": 2,
    }])
    sequence.append([1, "usage_updated", {
        "input_tokens": 9,
        "output_tokens": 5,
        "total_tokens": 14,
        "cached_tokens": 2,
    }])

    with pytest.raises(ValueError, match="duplicate cumulative usage"):
        sequence.append([2, "usage_updated", {
            "input_tokens": 9,
            "output_tokens": 5,
            "total_tokens": 14,
            "cached_tokens": 2,
        }])

    with pytest.raises(ValueError, match="cached_tokens"):
        sequence.append([2, "usage_updated", {
            "input_tokens": 10,
            "output_tokens": 6,
            "total_tokens": 16,
        }])


def test_event_sequence_and_reducer_share_lifecycle_transitions():
    events = [
        indexed_run_event(0, canonical_run_event(
            "run_status_changed",
            {"status": "waiting_approval"},
        )),
        indexed_run_event(1, canonical_run_event(
            "run_status_changed",
            {"status": "running"},
        )),
        indexed_run_event(2, canonical_run_event(
            "run_status_changed",
            {"status": "stopping"},
        )),
        indexed_run_event(3, canonical_run_event("run_stop_requested", {})),
        indexed_run_event(4, canonical_run_event(
            "run_finished",
            {"status": "cancelled", "finished_at": 123.0},
        )),
    ]
    sequence = RunEventSequence(kind="subagent")
    reducer = RunTimelineReducer("run-1", run_kind="subagent")

    expected_statuses = [
        "waiting_approval",
        "running",
        "stopping",
        "stopping",
        "stopped",
    ]
    for event, expected_status in zip(events, expected_statuses):
        sequence.append(encode_event_row(event))
        reducer.apply(event)
        assert reducer.status == expected_status


def test_event_sequence_rejects_duplicate_and_invalid_lifecycle_status():
    duplicate = RunEventSequence(kind="subagent")
    with pytest.raises(ValueError, match="duplicate run lifecycle status"):
        duplicate.append([0, "run_status_changed", {"status": "running"}])

    invalid = RunEventSequence(kind="subagent")
    invalid.append([0, "run_status_changed", {"status": "stopping"}])
    with pytest.raises(ValueError, match="invalid run lifecycle transition"):
        invalid.append([1, "run_status_changed", {"status": "running"}])


def test_command_sequence_requires_started_output_and_exact_terminal_result():
    before_start = RunEventSequence(kind="command")
    with pytest.raises(ValueError, match="requires command_started"):
        before_start.append([0, "command_output", {
            "channel": "stdout",
            "text": "too early",
        }])

    invalid_result = RunEventSequence(kind="command")
    with pytest.raises(ValueError, match="unknown fields"):
        invalid_result.append([0, "run_result", {"data": {
            "exit_code": None,
            "duration_seconds": 0.1,
            "status": "completed",
        }}])

    missing_start = RunEventSequence(kind="command")
    with pytest.raises(ValueError, match="requires command_started"):
        missing_start.append([0, "run_result", {"data": {
            "exit_code": 0,
            "duration_seconds": 0.1,
        }}])

    failed_to_start = RunEventSequence(kind="command")
    failed_to_start.append([0, "run_result", {"data": {
        "exit_code": None,
        "duration_seconds": 0.1,
    }}])
    failed_to_start.append([1, "run_finished", {
        "status": "failed",
        "finished_at": 123.0,
        "error": "spawn failed",
    }])


def test_command_and_workflow_result_is_unique_and_terminal_in_order():
    command = RunEventSequence(kind="command")
    command.append([0, "command_started", {"pid": 1234}])
    command.append([1, "run_result", {"data": {
        "exit_code": 0,
        "duration_seconds": 0.1,
    }}])
    with pytest.raises(ValueError, match="only once"):
        command.append([2, "run_result", {"data": {
            "exit_code": 0,
            "duration_seconds": 0.1,
        }}])
    with pytest.raises(ValueError, match="followed by run_finished"):
        command.append([2, "command_output", {
            "channel": "stdout",
            "text": "too late",
        }])

    workflow = RunEventSequence(kind="workflow")
    workflow.append([0, "workflow_phase", {
        "state": "started",
        "name": "collect",
    }])
    with pytest.raises(ValueError, match="phases must finish"):
        workflow.append([1, "run_result", {"data": {"ok": True}}])
    workflow.append([1, "workflow_phase", {
        "state": "finished",
        "name": "collect",
    }])
    workflow.append([2, "run_result", {"data": {"ok": True}}])
    workflow.append([3, "run_finished", {
        "status": "completed",
        "finished_at": 123.0,
    }])


@pytest.mark.parametrize("kind", ["command", "workflow"])
def test_completed_command_and_workflow_requires_run_result(kind):
    sequence = RunEventSequence(kind=kind)
    with pytest.raises(ValueError, match="requires run_result"):
        sequence.append([0, "run_finished", {
            "status": "completed",
            "finished_at": 123.0,
        }])


VALID_EVENTS = {
    "run_anchor_bound": {"anchor_node_id": "node-a"},
    "run_target_bound": {"target_node_id": None},
    "run_cancellation_parent_updated": {"parent_run_id": None},
    "run_status_changed": {"status": "waiting_approval"},
    "run_stop_requested": {},
    "permission_mode_changed": {"permission_mode": "plan"},
    "assistant_message_bound": {"assistant_message_id": "message-a"},
    "run_finished": {"status": "completed", "finished_at": 123.0},
    "reasoning_delta": {"text": "inspect"},
    "process_content_delta": {"text": "working"},
    "usage_updated": {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8},
    "tool_call_declared": {"ref": 0, "tool_call_id": "call-1", "name": "read"},
    "tool_call_arguments": {"ref": 0, "mode": "replace", "text": "{}"},
    "tool_calls_committed": {"refs": [0]},
    "tool_execution_started": {"ref": 0},
    "tool_progress": {"ref": 0, "phase": "reading", "data": {"path": "a.txt"}},
    "tool_approval": {
        "ref": 0,
        "phase": "requested",
        "approval_id": "approval-1",
        "risk_level": "high",
        "reason": "confirmation required",
        "suggested_actions": ["approve_once", "deny"],
        "created_at": 123.0,
    },
    "tool_result": {"ref": 0, "status": "completed", "output": "ok"},
    "child_run_started": {
        "child_run_id": "run-child",
        "kind": "subagent",
        "summary": "child",
        "created_at": 123.0,
    },
    "command_started": {"pid": 1234},
    "command_output": {"channel": "stdout", "text": "ok\n"},
    "workflow_phase": {"state": "started", "name": "collect"},
    "workflow_log": {"message": "collected"},
    "run_result": {"data": {"exit_code": 0, "duration_seconds": 0.1}},
}


def test_every_v2_event_has_one_strict_valid_schema():
    assert set(VALID_EVENTS) == EVENT_TYPES
    for event_type, payload in VALID_EVENTS.items():
        validate_event_payload(event_type, payload)
        assert canonical_run_event(event_type, payload) == {
            "event_type": event_type,
            **payload,
        }


@pytest.mark.parametrize("event_type", sorted(VALID_EVENTS))
def test_every_v2_event_rejects_unknown_fields(event_type):
    payload = {**deepcopy(VALID_EVENTS[event_type]), "legacy_alias": True}
    with pytest.raises(ValueError, match="unknown fields"):
        validate_event_payload(event_type, payload)


@pytest.mark.parametrize(
    "kind,context",
    [
        ("chat", {}),
        ("side_question", {"provider_id": "test", "model_id": "mock"}),
        ("direct_response", {"permission_mode": "default"}),
        (
            "subagent",
            {
                "task": "test_child_timeline",
                "agent_name": "implementer",
                "context_mode": "fresh",
                "task_context_mode": "detached",
                "delivery_policy": "notify",
                "permission_mode": "default",
            },
        ),
        (
            "workflow_step",
            {
                "task": "collect",
                "agent_name": "workflow-worker",
                "context_mode": "fork",
                "task_context_mode": "attached",
                "delivery_policy": "silent",
                "permission_mode": "default",
            },
        ),
        ("command", {"command": "echo ok", "cwd": "D:/work", "shell": "powershell"}),
        ("workflow", {"script": "collect.mjs", "args": {}, "budget": {"max_seconds": 60}}),
    ],
)
def test_v2_header_context_is_exact_for_each_run_kind(kind, context):
    validate_journal_header({
        "v": 2,
        "kind": kind,
        "created_at": 123.0,
        "summary": "test",
        "context": context,
    })


def test_v2_header_rejects_identity_and_unknown_context_fields():
    with pytest.raises(ValueError, match="unknown fields"):
        validate_journal_header({
            "v": 2,
            "kind": "chat",
            "created_at": 123.0,
            "summary": "test",
            "run_id": "run-1",
            "context": {},
        })
    with pytest.raises(ValueError, match="unknown fields"):
        validate_journal_header({
            "v": 2,
            "kind": "chat",
            "created_at": 123.0,
            "summary": "test",
            "context": {"agent_name": "duplicate"},
        })


def test_tool_sequence_uses_one_declaration_and_local_refs():
    validate_event_rows([
        [0, "tool_call_declared", VALID_EVENTS["tool_call_declared"]],
        [1, "tool_call_arguments", VALID_EVENTS["tool_call_arguments"]],
        [2, "tool_calls_committed", VALID_EVENTS["tool_calls_committed"]],
        [3, "tool_execution_started", VALID_EVENTS["tool_execution_started"]],
        [4, "tool_result", VALID_EVENTS["tool_result"]],
        [5, "run_finished", VALID_EVENTS["run_finished"]],
    ], kind="subagent")


def test_tool_ref_registry_assigns_run_local_refs_once_across_rounds():
    registry = ToolRefRegistry()
    first_events, first_refs = registry.declare_round([
        {
            "id": "provider-call-a",
            "function": {"name": "read", "arguments": {"path": "a.txt"}},
        },
        {
            "id": "provider-call-b",
            "function": {"name": "search", "arguments": ""},
        },
    ])
    second_events, second_refs = registry.declare_round([
        {
            "id": "provider-call-c",
            "function": {"name": "write", "arguments": '{"path":"b.txt"}'},
        },
    ])

    assert first_refs == [0, 1]
    assert second_refs == [2]
    assert first_events == [
        {
            "event_type": "tool_call_declared",
            "ref": 0,
            "tool_call_id": "provider-call-a",
            "name": "read",
        },
        {
            "event_type": "tool_call_arguments",
            "ref": 0,
            "mode": "replace",
            "text": '{"path":"a.txt"}',
        },
        {
            "event_type": "tool_call_declared",
            "ref": 1,
            "tool_call_id": "provider-call-b",
            "name": "search",
        },
        {
            "event_type": "tool_call_arguments",
            "ref": 1,
            "mode": "replace",
            "text": "{}",
        },
        {"event_type": "tool_calls_committed", "refs": [0, 1]},
    ]
    assert second_events[-1] == {
        "event_type": "tool_calls_committed",
        "refs": [2],
    }
    assert registry.ref_for("provider-call-c") == 2

    with pytest.raises(ValueError, match="declared only once"):
        registry.declare_round([
            {
                "id": "provider-call-a",
                "function": {"name": "read", "arguments": "{}"},
            },
        ])

    atomic_registry = ToolRefRegistry()
    with pytest.raises(ValueError, match="declared only once"):
        atomic_registry.declare_round([
            {"id": "same", "function": {"name": "read", "arguments": "{}"}},
            {"id": "same", "function": {"name": "write", "arguments": "{}"}},
        ])
    _, refs = atomic_registry.declare_round([
        {"id": "same", "function": {"name": "read", "arguments": "{}"}},
    ])
    assert refs == [0]


def test_tool_sequence_rejects_undeclared_duplicate_and_late_events():
    sequence = RunEventSequence(kind="subagent")
    with pytest.raises(ValueError, match="declared first"):
        sequence.append([0, "tool_call_arguments", VALID_EVENTS["tool_call_arguments"]])

    sequence.append([0, "tool_call_declared", VALID_EVENTS["tool_call_declared"]])
    sequence.append([1, "tool_calls_committed", VALID_EVENTS["tool_calls_committed"]])
    sequence.append([2, "tool_execution_started", VALID_EVENTS["tool_execution_started"]])
    sequence.append([3, "tool_result", VALID_EVENTS["tool_result"]])
    with pytest.raises(ValueError, match="terminal tool result"):
        sequence.append([4, "tool_result", VALID_EVENTS["tool_result"]])

    terminal = RunEventSequence(kind="subagent")
    terminal.append([0, "run_finished", VALID_EVENTS["run_finished"]])
    with pytest.raises(ValueError, match="last journal event"):
        terminal.append([1, "process_content_delta", VALID_EVENTS["process_content_delta"]])


def test_tool_sequence_enforces_approval_phase_identity():
    sequence = RunEventSequence(kind="subagent")
    sequence.append([0, "tool_call_declared", VALID_EVENTS["tool_call_declared"]])
    sequence.append([1, "tool_calls_committed", VALID_EVENTS["tool_calls_committed"]])
    sequence.append([2, "tool_execution_started", VALID_EVENTS["tool_execution_started"]])
    sequence.append([3, "tool_approval", VALID_EVENTS["tool_approval"]])
    with pytest.raises(ValueError, match="matching request"):
        sequence.append([4, "tool_approval", {
            "ref": 0,
            "phase": "resolved",
            "approval_id": "approval-other",
            "decision": "approved",
            "scope": "once",
        }])

    sequence.append([4, "tool_approval", {
        "ref": 0,
        "phase": "resolved",
        "approval_id": "approval-1",
        "decision": "approved",
        "scope": "once",
    }])
    with pytest.raises(ValueError, match="mutually exclusive"):
        sequence.append([5, "tool_approval", {
            "ref": 0,
            "phase": "reused",
            "scope": "session",
        }])


def test_elapsed_only_tool_progress_is_profiler_telemetry_not_timeline():
    with pytest.raises(ValueError, match="heartbeat"):
        validate_event_payload(
            "tool_progress",
            {"ref": 0, "phase": "running", "data": {"elapsed_ms": 1000}},
        )


def test_usage_projection_discards_provider_specific_aliases():
    event = canonical_usage_event({
        "input_tokens": 5,
        "output_tokens": 3,
        "total_tokens": 8,
        "source": "openai",
        "raw": {"prompt_tokens": 5},
    })
    assert event == {
        "event_type": "usage_updated",
        "input_tokens": 5,
        "output_tokens": 3,
        "total_tokens": 8,
    }


@pytest.mark.parametrize(
    "event_type,payload",
    [
        ("process_content_delta", {"text": ""}),
        ("reasoning_delta", {"reasoning": "legacy"}),
        ("usage_updated", {"input_tokens": 1, "output_tokens": 1, "total_tokens": True}),
        ("tool_calls_committed", {"refs": [0, 0]}),
        ("tool_result", {"ref": 0, "status": "completed", "output": "ok", "raw_output": "ok"}),
        ("tool_progress", {"ref": 0, "phase": "reading", "data": {"tool_call_id": "duplicate"}}),
    ],
)
def test_v2_rejects_empty_alias_duplicate_and_non_json_values(event_type, payload):
    with pytest.raises(ValueError):
        validate_event_payload(event_type, payload)


def test_v2_codec_round_trip_preserves_reducer_state():
    source_events = [
        canonical_run_event("assistant_message_bound", {
            "assistant_message_id": "assistant-1",
        }),
        canonical_run_event("reasoning_delta", {"text": "inspect"}),
        canonical_run_event("process_content_delta", {"text": "answer"}),
        canonical_run_event("run_finished", {
            "status": "completed",
            "finished_at": 123.0,
        }),
    ]
    indexed = [
        indexed_run_event(index, event)
        for index, event in enumerate(source_events)
    ]
    rows = [encode_event_row(event) for event in indexed]
    validate_event_rows(rows, kind="chat")
    decoded = [decode_event_row(row) for row in deepcopy(rows)]

    before = RunTimelineReducer(
        "run-1",
        conversation_id="conversation-1",
        node_id="node-1",
        run_kind="chat",
    )
    after = RunTimelineReducer(
        "run-1",
        conversation_id="conversation-1",
        node_id="node-1",
        run_kind="chat",
    )
    for event in indexed:
        before.apply(event)
    for event in decoded:
        after.apply(event)

    assert decoded == indexed
    assert after.export(len(decoded)) == before.export(len(indexed))


def test_run_manager_replay_preserves_canonical_extension_data(tmp_path):
    async def scenario():
        import asyncio

        from backend.core.persistence.database import SQLitePersistence
        from backend.core.persistence.repository import ChatRepository
        from backend.core.persistence.run_repository import SQLiteRunRepository
        from backend.core.runs import RunJournal, RunManager

        persistence = SQLitePersistence(tmp_path)
        persistence.initialize()
        conversation_id = ChatRepository(persistence).create_conversation(
            title="canonical fidelity",
        )
        repository = SQLiteRunRepository(persistence)
        manager = RunManager(
            repository=repository,
            journal=RunJournal(tmp_path / "journal"),
        )
        record = await manager.create_run(
            conversation_id=conversation_id,
            kind="workflow",
            metadata={"script": "test.mjs", "args": {}, "budget": {}},
        )
        source = canonical_run_event("workflow_log", {
            "message": "inspect",
            "data": {
                "id": "domain-id",
                "metadata": {
                    "task_generation_id": "domain-generation",
                    "kept": True,
                },
            },
        })
        subscription = manager.subscribe(record.run_id, 0)
        live_event = asyncio.create_task(anext(subscription))
        indexed = await manager.append_event(record.run_id, source)
        assert await asyncio.wait_for(live_event, timeout=1) == indexed
        await subscription.aclose()

        assert manager.read_events(record.run_id) == [indexed]
        await manager.append_event(record.run_id, canonical_run_event(
            "run_result",
            {"data": {"ok": True}},
        ))
        await manager.finish_run(record.run_id, "completed")
        snapshot = repository.get_timeline_snapshot(record.run_id)
        assert snapshot is not None
        assert snapshot["state"]["workflow_logs"] == [{
            "message": "inspect",
            "data": source["data"],
        }]
        stored = repository.read_events(record.run_id, 0)
        assert len(stored) == 1
        assert stored[0]["event_index"] == 2
        assert stored[0]["payload"] == manager.read_events(record.run_id, 2)[0]

        restarted = RunManager(
            repository=repository,
            journal=RunJournal(tmp_path / "restart-journal"),
        )
        assert restarted.timeline_snapshot(record.run_id) == snapshot

    import asyncio
    asyncio.run(scenario())
