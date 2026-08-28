from __future__ import annotations

import asyncio
import json

import pytest

from backend.core.runs import RunJournal, RunManager


_HEADER = {
    "v": 2,
    "kind": "subagent",
    "created_at": 123.0,
    "summary": "inspect",
    "target_node_id": "node-a",
    "context": {
        "task": "inspect",
        "agent_name": "implementer",
        "context_mode": "fresh",
        "task_context_mode": "detached",
        "delivery_policy": "notify",
        "permission_mode": "default",
    },
}


def _event(index, event_type, data=None):
    return {
        "event_index": index,
        "event_type": event_type,
        **(data or {}),
    }


def _journal(tmp_path) -> RunJournal:
    journal = RunJournal(tmp_path)
    journal.create_journal("conv-current", "run-current", _HEADER)
    return journal


def test_v2_header_is_created_before_events_and_context_is_not_repeated(tmp_path):
    journal = _journal(tmp_path)
    journal.append_event("conv-current", "run-current", _event(
        0, "reasoning_delta", {"text": "inspect"},
    ))
    journal.append_event("conv-current", "run-current", _event(
        1,
        "child_run_started",
        {
            "child_run_id": "run-child",
            "kind": "subagent",
            "summary": "inspect",
            "created_at": 456.0,
        },
    ))
    journal.append_event("conv-current", "run-current", _event(
        2, "run_target_bound", {"target_node_id": "node-b"},
    ))

    path = journal.list_run_files()[0]
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    raw = path.read_text(encoding="utf-8")
    assert rows[0] == _HEADER
    assert rows[1] == [0, "reasoning_delta", {"text": "inspect"}]
    assert rows[2][2]["child_run_id"] == "run-child"
    assert rows[3] == [2, "run_target_bound", {"target_node_id": "node-b"}]
    assert "run-current" not in raw
    assert "conv-current" not in raw
    events = journal.read_events("conv-current", "run-current")
    assert events[0]["payload"]["event_index"] == 0
    assert events[2]["payload"]["target_node_id"] == "node-b"


def test_v2_codec_writes_one_tool_identity_and_ref_chain(tmp_path):
    journal = _journal(tmp_path)
    tool_rows = [
        ("tool_call_declared", {"ref": 0, "tool_call_id": "provider-call", "name": "read"}),
        ("tool_call_arguments", {"ref": 0, "mode": "replace", "text": '{"path":"a.txt"}'}),
        ("tool_calls_committed", {"refs": [0]}),
        ("tool_execution_started", {"ref": 0}),
        ("tool_result", {"ref": 0, "status": "completed", "output": "ok"}),
    ]
    for index, (event_type, payload) in enumerate(tool_rows):
        journal.append_event("conv-current", "run-current", _event(index, event_type, payload))

    path = journal.list_run_files()[0]
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert rows[1:] == [
        [index, event_type, payload]
        for index, (event_type, payload) in enumerate(tool_rows)
    ]
    raw = path.read_text(encoding="utf-8")
    assert raw.count("provider-call") == 1
    assert "tool_run_id" not in raw
    assert "tool_round_id" not in raw
    assert '"function"' not in raw


def test_v2_reader_discards_only_one_incomplete_torn_tail(tmp_path):
    journal = _journal(tmp_path)
    journal.append_event("conv-current", "run-current", _event(
        0, "process_content_delta", {"text": "ok"},
    ))
    path = journal.list_run_files()[0]
    with path.open("ab") as fh:
        fh.write(b'[1,"process_content_delta",{"text":"torn')
    events = RunJournal(tmp_path).read_events("conv-current", "run-current")
    assert len(events) == 1
    assert path.read_bytes().endswith(b"\n")


def test_v2_reader_rejects_v1_header(tmp_path):
    path = tmp_path / "conv-current" / "runs" / "run-current.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"v":1,"kind":"subagent"}\n')
    with pytest.raises(ValueError, match="header|journal"):
        RunJournal(tmp_path).read_events("conv-current", "run-current")


def test_v2_header_validation_rejects_invalid_target(tmp_path):
    with pytest.raises(ValueError, match="target_node_id"):
        RunJournal(tmp_path).create_journal(
            "conv-current", "run-current", {**_HEADER, "target_node_id": 1},
        )


def test_v2_failed_first_event_keeps_running_header(tmp_path):
    journal = _journal(tmp_path)
    with pytest.raises(ValueError, match="non-empty string"):
        journal.append_event(
            "conv-current",
            "run-current",
            _event(0, "process_content_delta", {"text": ""}),
        )
    assert len(journal.list_run_files()[0].read_text(encoding="utf-8").splitlines()) == 1


def test_v2_writer_accepts_only_indexed_canonical_events(tmp_path):
    journal = _journal(tmp_path)
    wrapped = {
        "run_id": "run-current",
        "event_index": 0,
        "payload": {
            "event_type": "process_content_delta",
            "text": "legacy wrapper",
        },
        "created_at": 123.0,
    }

    with pytest.raises(ValueError):
        journal.append_event("conv-current", "run-current", wrapped)

    assert len(journal.list_run_files()[0].read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.parametrize(
    "bad_row",
    [
        '[2,"process_content_delta",{"text":"gap"}]\n',
        '[0,"process_content_delta",{"text":"duplicate"}]\n',
        '[1,"run_finished",{"status":"completed","finished_at":456.0}]\n'
        '[2,"process_content_delta",{"text":"after"}]\n',
    ],
)
def test_v2_reader_rejects_corruption_without_deleting_file(tmp_path, bad_row):
    journal = _journal(tmp_path)
    journal.append_event("conv-current", "run-current", _event(
        0, "process_content_delta", {"text": "ok"},
    ))
    path = journal.list_run_files()[0]
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(bad_row)
    with pytest.raises(ValueError):
        RunJournal(tmp_path).read_events("conv-current", "run-current")
    assert path.exists()


def test_v2_terminal_is_idempotent_last_and_has_no_nested_result(tmp_path):
    journal = _journal(tmp_path)
    journal.append_event("conv-current", "run-current", _event(
        0, "process_content_delta", {"text": "done"},
    ))
    terminal = _event(
        1, "run_finished", {"status": "completed", "finished_at": 456.0},
    )
    journal.append_terminal_event("conv-current", "run-current", terminal)
    journal.append_terminal_event("conv-current", "run-current", terminal)

    events = journal.read_events("conv-current", "run-current")
    assert len(events) == 2
    assert "terminal_result" not in events[-1]["payload"]
    with pytest.raises(ValueError, match="last journal event"):
        journal.append_event(
            "conv-current",
            "run-current",
            _event(2, "process_content_delta", {"text": "late"}),
        )


def test_process_content_empty_delta_is_noop_after_immediate_header(tmp_path):
    async def scenario():
        manager = RunManager(journal=RunJournal(tmp_path))
        run = await manager.create_run(
            conversation_id="conv",
            kind="subagent",
            metadata={
                "delegated_task": "hello",
                "agent_name": "implementer",
                "context_mode": "fresh",
                "task_context_mode": "detached",
                "delivery_policy": "notify",
                "permission_mode": "default",
            },
        )
        assert manager.get_run(run.run_id)["event_count"] == 0
        assert await manager.append_event(
            run.run_id,
            {"event_type": "process_content_delta", "text": ""},
        ) is None
        await manager.append_event(
            run.run_id,
            {"event_type": "process_content_delta", "text": "hello"},
        )
        rows = [
            json.loads(line)
            for line in manager.journal.list_run_files()[0].read_text(encoding="utf-8").splitlines()
        ]
        assert rows[-1] == [0, "process_content_delta", {"text": "hello"}]

    asyncio.run(scenario())
