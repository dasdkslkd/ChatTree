import pytest

from backend.core.runs.timeline import (
    RunTimelineReducer,
    build_terminal_snapshot,
    terminal_run_result,
    validate_terminal_timeline_snapshot,
)


def test_run_timeline_snapshot_round_trips_semantic_state():
    run = {
        "run_id": "run-child",
        "conversation_id": "conv-1",
        "kind": "subagent",
        "target_node_id": None,
        "event_count": 7,
    }
    events = [
        {"event_type": "reasoning_delta", "text": "inspect"},
        {"event_type": "tool_call_declared", "ref": 0, "tool_call_id": "call-1", "name": "read"},
        {"event_type": "tool_call_arguments", "ref": 0, "mode": "replace", "text": "{}"},
        {"event_type": "tool_calls_committed", "refs": [0]},
        {"event_type": "tool_execution_started", "ref": 0},
        {"event_type": "tool_result", "ref": 0, "status": "completed", "output": "ok"},
        {"event_type": "process_content_delta", "text": "done"},
    ]

    snapshot, terminal_event = build_terminal_snapshot(
        run,
        events,
        "completed",
    )
    restored = RunTimelineReducer.restore(snapshot)

    assert snapshot["revision"] == 8
    assert terminal_event["event_index"] == 7
    assert restored.export(8) == snapshot
    assert restored.snapshot()["status"] == "complete"
    assert restored.snapshot()["answer"] == "done"
    stored_call_id = restored.snapshot()["tool_calls"][0]["id"]
    assert restored.snapshot()["result_overrides_by_call_id"][stored_call_id]["output_preview"] == "ok"


def test_run_timeline_filters_housekeeping_tools_from_live_entries():
    reducer = RunTimelineReducer("run-child", run_kind="subagent")

    reducer.apply({
        "event_type": "tool_call_declared",
        "ref": 0,
        "tool_call_id": "call-memory",
        "name": "memory",
    })

    assert reducer.snapshot()["tool_calls"] == []
    assert reducer.snapshot()["entries"] == []


def test_terminal_timeline_snapshot_rejects_semantic_status_mismatch():
    run = {
        "run_id": "run-child",
        "conversation_id": "conv-1",
        "kind": "subagent",
        "status": "completed",
        "event_count": 1,
    }
    snapshot, _terminal = build_terminal_snapshot(
        {**run, "event_count": 0},
        [],
        "failed",
        "broken",
    )

    with pytest.raises(ValueError, match="status mismatch"):
        validate_terminal_timeline_snapshot(run, snapshot)


def test_command_timeline_reduces_channels_result_and_terminal_status():
    run = {
        "run_id": "run-command",
        "conversation_id": "conv-1",
        "kind": "command",
        "event_count": 3,
    }
    snapshot, terminal = build_terminal_snapshot(
        run,
        [
            {"event_type": "command_output", "channel": "stdout", "text": "out\n"},
            {"event_type": "command_output", "channel": "stderr", "text": "err\n"},
            {
                "event_type": "run_result",
                "data": {"exit_code": 7, "duration_seconds": 0.25},
            },
        ],
        "failed",
        "command exited with code 7",
    )

    state = snapshot["state"]
    assert state["command_output"] == {"stdout": "out\n", "stderr": "err\n"}
    assert state["run_result"]["data"] == {
        "exit_code": 7,
        "duration_seconds": 0.25,
    }
    assert state["status"] == "error"
    assert terminal["event_type"] == "run_finished"
    assert "terminal_result" not in terminal


def test_workflow_timeline_reduces_phases_logs_and_structured_result():
    run = {
        "run_id": "run-workflow",
        "conversation_id": "conv-1",
        "kind": "workflow",
        "event_count": 4,
    }
    snapshot, _terminal = build_terminal_snapshot(
        run,
        [
            {"event_type": "workflow_phase", "state": "started", "name": "collect"},
            {"event_type": "workflow_log", "message": "collected", "data": {"count": 2}},
            {"event_type": "workflow_phase", "state": "finished", "name": "collect"},
            {"event_type": "run_result", "content": "done", "data": {"items": 2}},
        ],
        "completed",
    )

    state = snapshot["state"]
    assert state["workflow_phases"] == [
        {"state": "started", "name": "collect"},
        {"state": "finished", "name": "collect"},
    ]
    assert state["workflow_logs"] == [
        {"message": "collected", "data": {"count": 2}},
    ]
    assert state["run_result"] == {"content": "done", "data": {"items": 2}}


def test_terminal_run_result_is_the_minimal_snapshot_projection():
    run = {
        "run_id": "run-workflow",
        "conversation_id": "conv-1",
        "kind": "workflow",
        "status": "completed",
        "event_count": 2,
        "metadata": {
            "task_outcome": {"status": "completed", "step": 1},
            "agent_name": "must-not-leak",
        },
        "finished_at": 999.0,
    }
    snapshot, _terminal = build_terminal_snapshot(
        {**run, "event_count": 1},
        [{
            "event_type": "run_result",
            "content": "done",
            "data": {"items": 2},
        }],
        "completed",
    )

    assert terminal_run_result(run, snapshot) == {
        "status": "completed",
        "content": "done",
        "result": {"items": 2},
        "task_outcome": {"status": "completed", "step": 1},
    }
