from backend.core.runs.timeline import RunTimelineReducer, build_terminal_snapshot


def test_run_timeline_snapshot_round_trips_semantic_state():
    run = {
        "run_id": "run-child",
        "conversation_id": "conv-1",
        "kind": "subagent",
        "target_node_id": None,
        "event_count": 4,
    }
    events = [
        {"status": "reasoning", "reasoning": "inspect"},
        {
            "type": "tool_calls_committed",
            "tool_calls": [{
                "id": "call-1",
                "function": {"name": "read", "arguments": "{}"},
            }],
        },
        {"type": "tool_result", "tool_call": {"id": "call-1"}},
        {"status": "content", "content": "done"},
    ]

    snapshot, terminal_event = build_terminal_snapshot(
        run,
        events,
        "completed",
    )
    restored = RunTimelineReducer.restore(snapshot)

    assert snapshot["revision"] == 5
    assert terminal_event["event_index"] == 4
    assert restored.export(5) == snapshot
    assert restored.snapshot()["status"] == "complete"
    assert restored.snapshot()["answer"] == "done"


def test_run_timeline_filters_housekeeping_tools_from_live_entries():
    reducer = RunTimelineReducer("run-child", run_kind="subagent")

    reducer.apply({
        "type": "tool_calls_committed",
        "tool_calls": [{
            "id": "call-memory",
            "function": {"name": "memory", "arguments": "{}"},
        }],
    })

    assert reducer.snapshot()["tool_calls"] == []
    assert reducer.snapshot()["entries"] == []
