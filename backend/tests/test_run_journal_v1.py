from __future__ import annotations

import asyncio
import json

import pytest

from backend.core.runs import RunJournal, RunManager


def _event(index, event_type, data=None, *, target="node-a"):
    payload = {
        "type": event_type,
        "run_id": "run-current",
        "conversation_id": "conv-current",
        "kind": "subagent",
        "target_node_id": target,
        **(data or {}),
    }
    return {"event_index": index, "payload": payload, "created_at": 123.0}


def test_v1_codec_is_compact_and_reconstructs_context_and_target(tmp_path):
    journal = RunJournal(tmp_path)
    journal.append_event("conv-current", "run-current", _event(0, "run_started"))
    journal.append_event("conv-current", "run-current", {
        "event_index": 1,
        "payload": {
            "status": "reasoning",
            "reasoning": "inspect",
            "tokens_used": 0,
            "run_id": "run-current",
            "conversation_id": "conv-current",
            "kind": "subagent",
            "target_node_id": "node-a",
        },
    })
    journal.append_event("conv-current", "run-current", _event(
        2,
        "child_run_started",
        {"child_run": {
            "run_id": "run-child",
            "conversation_id": "conv-current",
            "kind": "subagent",
            "status": "running",
        }},
    ))
    journal.append_event("conv-current", "run-current", _event(
        3,
        "run_target_bound",
        {"target_node_id": "node-b"},
    ))
    journal.append_event("conv-current", "run-current", _event(
        4,
        "tool_result",
        {
            "node_id": "node-b",
            "created_at": 789.0,
            "tool_call": {"run_id": "tool-run"},
        },
        target="node-b",
    ))

    path = journal.list_run_files()[0]
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    raw = path.read_text(encoding="utf-8")

    assert rows[0] == {"v": 1, "kind": "subagent", "target_node_id": "node-a"}
    assert rows[2] == [1, "reasoning_delta", {"text": "inspect"}]
    assert rows[3][2]["child_run"] == {
        "run_id": "run-child",
        "kind": "subagent",
        "status": "running",
    }
    assert rows[4] == [3, "run_target_bound", {"target_node_id": "node-b"}]
    assert "run-current" not in raw
    assert "conv-current" not in raw
    assert rows[5][2] == {
        "created_at": 789.0,
        "tool_call": {"run_id": "tool-run"},
    }

    events = journal.read_events("conv-current", "run-current")
    assert events[1]["payload"]["content"] == "inspect"
    assert events[1]["payload"]["event_index"] == 1
    assert events[4]["payload"]["target_node_id"] == "node-b"


def test_v1_reader_discards_only_one_incomplete_torn_tail(tmp_path):
    journal = RunJournal(tmp_path)
    journal.append_event("conv-current", "run-current", _event(0, "run_started"))
    path = journal.list_run_files()[0]
    with path.open("ab") as fh:
        fh.write(b'[1,"content_delta",{"text":"torn')

    events = RunJournal(tmp_path).read_events("conv-current", "run-current")

    assert len(events) == 1
    assert path.read_bytes().endswith(b"\n")


def test_v1_reader_rejects_other_header_versions(tmp_path):
    path = tmp_path / "conv-current" / "runs" / "run-current.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"v":2,"kind":"subagent"}\n')

    with pytest.raises(ValueError, match="header"):
        RunJournal(tmp_path).read_events("conv-current", "run-current")


@pytest.mark.parametrize(
    "raw",
    [
        b'{"v":1,"kind":"subagent","target_node_id":""}\n',
        b'{"v":1,"kind":"subagent","target_node_id":1}\n',
        b'{"v":1,"kind":"subagent"}\r',
    ],
)
def test_v1_reader_rejects_invalid_target_and_bare_cr(tmp_path, raw):
    path = tmp_path / "conv-current" / "runs" / "run-current.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)

    with pytest.raises(ValueError):
        RunJournal(tmp_path).read_events("conv-current", "run-current")


def test_v1_writer_rejects_non_string_initial_target(tmp_path):
    journal = RunJournal(tmp_path)
    event = _event(0, "run_started", target=1)

    with pytest.raises(ValueError, match="target_node_id"):
        journal.append_event("conv-current", "run-current", event)


def test_v1_first_event_encoding_failure_does_not_create_journal(tmp_path):
    journal = RunJournal(tmp_path)

    with pytest.raises(ValueError, match="empty text delta"):
        journal.append_event(
            "conv-current",
            "run-current",
            _event(0, "text", {"content": ""}),
        )

    assert journal.list_run_files() == []


@pytest.mark.parametrize(
    "bad_row",
    [
        '[2,"content_delta",{"text":"gap"}]\n',
        '[0,"content_delta",{"text":"duplicate"}]\n',
        '[1,"run_finished",{"status":"completed"}]\n'
        '[2,"content_delta",{"text":"after"}]\n',
    ],
)
def test_v1_reader_rejects_corruption_without_deleting_file(tmp_path, bad_row):
    journal = RunJournal(tmp_path)
    journal.append_event("conv-current", "run-current", _event(0, "run_started"))
    path = journal.list_run_files()[0]
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(bad_row)

    with pytest.raises(ValueError):
        RunJournal(tmp_path).read_events("conv-current", "run-current")

    assert path.exists()


def test_v1_terminal_is_idempotent_and_blocks_later_events(tmp_path):
    journal = RunJournal(tmp_path)
    journal.append_event("conv-current", "run-current", _event(0, "run_started"))
    terminal = _event(
        1,
        "run_finished",
        {
            "status": "completed",
            "finished_at": 456.0,
            "terminal_result": {"content": "done"},
        },
    )

    journal.append_terminal_event("conv-current", "run-current", terminal)
    journal.append_terminal_event("conv-current", "run-current", terminal)

    assert len(journal.read_events("conv-current", "run-current")) == 2
    with pytest.raises(ValueError, match="already has a terminal"):
        journal.append_event(
            "conv-current",
            "run-current",
            _event(2, "content_delta", {"content": "late"}),
        )

    conflicting = _event(
        1,
        "run_finished",
        {
            "status": "completed",
            "finished_at": 456.0,
            "terminal_result": {"content": "different", "exit_code": 7},
        },
    )
    with pytest.raises(ValueError, match="conflicting terminal"):
        journal.append_terminal_event("conv-current", "run-current", conflicting)


def test_text_event_is_content_delta_and_empty_delta_is_explicit_noop(tmp_path):
    async def scenario():
        manager = RunManager(journal=RunJournal(tmp_path))
        run = await manager.create_run(conversation_id="conv", kind="subagent")
        before = manager.get_run(run.run_id)["event_count"]

        skipped = await manager.append_event(
            run.run_id,
            {"event_type": "text", "content": ""},
        )
        appended = await manager.append_event(
            run.run_id,
            {"event_type": "text", "content": "hello"},
        )

        assert skipped is None
        assert appended is not None
        assert manager.get_run(run.run_id)["event_count"] == before + 1
        rows = [
            json.loads(line)
            for line in manager.journal.list_run_files()[0]
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        assert rows[-1] == [before, "content_delta", {"text": "hello"}]

    asyncio.run(scenario())
