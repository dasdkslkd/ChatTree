from __future__ import annotations

import asyncio
import json
import time

from backend.api.routes import messages as messages_route
from backend.api.routes import runs as runs_route
from backend.core.chat.tool_result_format import persist_model_visible_tool_result
from backend.core.persistence.database import SQLitePersistence
from backend.core.persistence.repository import ChatRepository
from backend.core.persistence.run_repository import SQLiteRunRepository
from backend.core.config.types import StreamStatus
from backend.core.runs import RunKind, RunManager, RunStatus
from backend.core.slash import SlashCommandDispatcher
from backend.core.transcript import TranscriptAssembler
from backend.tests.run_test_support import finish_repository_run


TRANSCRIPT_ITEM_TYPES = {
    "user_message",
    "assistant_process",
    "assistant_answer",
    "plan_question",
    "plan_approval",
    "tool_approval",
    "task_notification",
    "compact",
    "run_status",
}


def _repo(tmp_path):
    persistence = SQLitePersistence(tmp_path)
    persistence.initialize()
    repository = ChatRepository(persistence)
    return persistence, repository


def _conversation(repository: ChatRepository):
    conversation_id = repository.create_conversation(title="transcript")
    root_id = repository.create_node(conversation_id, parent_id=None, child_order=0)
    return conversation_id, root_id


def _snapshot(persistence: SQLitePersistence, conversation_id: str, node_id: str):
    return TranscriptAssembler(persistence).snapshot(conversation_id, node_id)


def test_snapshot_assembles_user_message_and_assistant_answer_from_canonical_rows(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    user_id = repository.add_message(conversation_id, node_id, "user", "你好")
    assistant_id = repository.add_message(conversation_id, node_id, "assistant", "可以。")

    payload = _snapshot(persistence, conversation_id, node_id)

    assert [(item["type"], item["id"], item["content"]) for item in payload["items"]] == [
        ("user_message", f"message:{user_id}", "你好"),
        ("assistant_answer", f"message:{assistant_id}", "可以。"),
    ]


def test_snapshot_assembles_assistant_process_tool_blocks(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="tools",
    )
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-shell",
        name="shell_command",
        arguments={"command": "pwd"},
        run_id=run_id,
    )
    repository.add_tool_result(
        conversation_id,
        node_id,
        tool_result_id="result-shell",
        tool_call_id="call-shell",
        output="D:\\Workspace\\ChatTree",
        run_id=run_id,
    )

    process = next(item for item in _snapshot(persistence, conversation_id, node_id)["items"] if item["type"] == "assistant_process")

    assert process["run_id"] == run_id
    assert process["id"] == f"process:{node_id}:0"
    assert process["blocks"] == [
        {
            "type": "tool_call",
            "id": "tool-call:call-shell",
            "tool_call_id": "call-shell",
            "tool_name": "shell_command",
            "args_preview": "{\"command\": \"pwd\"}",
            "result_preview": "D:\\Workspace\\ChatTree",
            "status": "complete",
        }
    ]


def test_snapshot_marks_failed_tool_call_block_as_error(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="tools",
    )
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-fail",
        name="read",
        arguments={"path": "missing.txt"},
        run_id=run_id,
    )
    repository.add_tool_result(
        conversation_id,
        node_id,
        tool_result_id="result-fail",
        tool_call_id="call-fail",
        output=json.dumps({"error": {"type": "not_found", "message": "file not found"}}, ensure_ascii=False),
        run_id=run_id,
    )

    process = next(item for item in _snapshot(persistence, conversation_id, node_id)["items"] if item["type"] == "assistant_process")
    block = next(block for block in process["blocks"] if block["tool_call_id"] == "call-fail")

    assert block["status"] == "error"
    assert block["result_preview"] == json.dumps({"error": {"type": "not_found", "message": "file not found"}}, ensure_ascii=False)


def test_snapshot_restores_process_reasoning_and_content_from_canonical_messages(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    repository.add_message(
        conversation_id,
        node_id,
        "assistant",
        "先想清楚。",
        subtype="assistant_process_reasoning",
        hidden=True,
        transcript_only=True,
        message_id="reasoning-row",
    )
    repository.add_message(
        conversation_id,
        node_id,
        "assistant",
        "我先检查文件。",
        subtype="assistant_round",
        hidden=True,
        transcript_only=True,
        message_id="content-row",
    )
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-files",
        name="list_files",
        arguments={"path": "."},
    )
    repository.add_message(conversation_id, node_id, "assistant", "检查完成。")

    items = TranscriptAssembler(persistence).snapshot(conversation_id, node_id)["items"]

    assert [item["type"] for item in items] == ["assistant_process", "assistant_answer"]
    assert items[0]["blocks"][:2] == [
        {
            "type": "reasoning",
            "id": "reasoning:reasoning-row",
            "content": "先想清楚。",
            "streaming": False,
        },
        {
            "type": "content",
            "id": "content:content-row",
            "content": "我先检查文件。",
            "streaming": False,
        },
    ]
    assert items[0]["blocks"][2]["tool_call_id"] == "call-files"
    assert items[1]["content"] == "检查完成。"


def test_snapshot_outputs_persisted_approved_tool_as_tool_approval_item(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-shell",
        name="shell_command",
        arguments={"command": "pwd"},
        status="approved",
    )
    repository.add_tool_result(
        conversation_id,
        node_id,
        tool_result_id="result-shell",
        tool_call_id="call-shell",
        output="D:\\Workspace\\ChatTree",
    )

    item = _snapshot(persistence, conversation_id, node_id)["items"][0]

    assert item["type"] == "tool_approval"
    assert item["id"] == "tool-approval:call-shell"
    assert item["status"] == "approved"
    assert item["result_preview"] == "D:\\Workspace\\ChatTree"


def test_snapshot_assembles_plan_question_and_answer_with_same_id(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-question",
        name="ask_user_question",
        arguments={"questions": [{"question": "默认显示什么？", "options": [{"label": "默认显示"}]}]},
    )
    repository.add_tool_result(
        conversation_id,
        node_id,
        tool_result_id="result-question",
        tool_call_id="call-question",
        output=json.dumps({"answers": ["默认显示"]}, ensure_ascii=False),
    )

    question = _snapshot(persistence, conversation_id, node_id)["items"][0]

    assert question["type"] == "plan_question"
    assert question["id"] == "plan-question:call-question"
    assert question["status"] == "answered"
    assert question["questions"] == [{"question": "默认显示什么？", "options": [{"label": "默认显示"}]}]
    assert question["answers"] == ["默认显示"]


def test_snapshot_assembles_multiple_plan_questions_and_answers(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-question",
        name="ask_user_question",
        arguments={
            "questions": [
                {"question": "目标是什么？", "options": [{"label": "A"}, {"label": "B"}]},
                {"question": "范围多大？"},
            ]
        },
    )
    repository.add_tool_result(
        conversation_id,
        node_id,
        tool_result_id="result-question",
        tool_call_id="call-question",
        output=json.dumps({"answers": ["A", "整个仓库"], "plan_id": "plan-multi"}, ensure_ascii=False),
    )

    question = _snapshot(persistence, conversation_id, node_id)["items"][0]

    assert question["type"] == "plan_question"
    assert question["status"] == "answered"
    assert question["plan_id"] == "plan-multi"
    assert question["questions"] == [
        {"question": "目标是什么？", "options": [{"label": "A"}, {"label": "B"}]},
        {"question": "范围多大？", "options": []},
    ]
    assert question["answers"] == ["A", "整个仓库"]


def test_snapshot_reads_plan_question_answer_from_tool_result_blob(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-question",
        name="ask_user_question",
        arguments={"questions": [{"question": "请详细确认？"}]},
    )
    long_answer = "A" * 5000
    repository.add_tool_result(
        conversation_id,
        node_id,
        tool_result_id="result-question",
        tool_call_id="call-question",
        output=json.dumps({"answers": [long_answer], "plan_id": "plan-long"}, ensure_ascii=False),
    )

    question = _snapshot(persistence, conversation_id, node_id)["items"][0]

    assert question["type"] == "plan_question"
    assert question["status"] == "answered"
    assert question["plan_id"] == "plan-long"
    assert question["answers"] == [long_answer]


def test_repository_replaces_tool_result_by_tool_call_id(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-exit",
        name="exit_plan_mode",
        arguments={"plan": "执行计划"},
    )

    first_id = repository.add_tool_result(
        conversation_id,
        node_id,
        tool_result_id="result-old",
        tool_call_id="call-exit",
        output=json.dumps({"status": "approved"}, ensure_ascii=False),
    )
    second_id = repository.add_tool_result(
        conversation_id,
        node_id,
        tool_result_id="result-new",
        tool_call_id="call-exit",
        output=json.dumps({"status": "rejected", "feedback": "不要执行"}, ensure_ascii=False),
    )

    with persistence.connect() as conn:
        rows = conn.execute(
            """
            SELECT id, output_preview
            FROM tool_results
            WHERE conversation_id = ? AND tool_call_id = ?
            """,
            (conversation_id, "call-exit"),
        ).fetchall()

    approval = _snapshot(persistence, conversation_id, node_id)["items"][0]
    assert first_id == second_id == "result-old"
    assert len(rows) == 1
    assert json.loads(rows[0]["output_preview"])["status"] == "rejected"
    assert approval["status"] == "rejected"
    assert approval["feedback"] == "不要执行"


def test_snapshot_keeps_plan_cards_at_tool_call_position(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-before",
        name="shell_command",
        arguments={"command": "pwd"},
        call_index=0,
    )
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-question",
        name="ask_user_question",
        arguments={"question": "继续吗？"},
        call_index=1,
    )
    repository.add_tool_result(
        conversation_id,
        node_id,
        tool_result_id="result-question",
        tool_call_id="call-question",
        output=json.dumps({"plan_id": "plan-1", "status": "awaiting_question", "message": "ok"}, ensure_ascii=False),
    )
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-after",
        name="shell_command",
        arguments={"command": "whoami"},
        call_index=2,
    )

    items = _snapshot(persistence, conversation_id, node_id)["items"]

    assert [item["type"] for item in items] == [
        "assistant_process",
        "plan_question",
        "assistant_process",
    ]
    assert items[0]["blocks"][0]["tool_call_id"] == "call-before"
    assert items[1]["id"] == "plan-question:call-question"
    assert items[2]["blocks"][0]["tool_call_id"] == "call-after"


def test_snapshot_renders_failed_plan_tools_as_process_tools(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-question-error",
        name="ask_user_question",
        arguments={"question": "继续吗？"},
        call_index=0,
    )
    repository.add_tool_result(
        conversation_id,
        node_id,
        tool_result_id="result-question-error",
        tool_call_id="call-question-error",
        output=json.dumps({"error": {"type": "invalid_arguments", "message": "active plan session is required"}}, ensure_ascii=False),
    )
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-exit-error",
        name="exit_plan_mode",
        arguments={"plan": "计划"},
        call_index=1,
    )
    repository.add_tool_result(
        conversation_id,
        node_id,
        tool_result_id="result-exit-error",
        tool_call_id="call-exit-error",
        output=json.dumps({"error": {"type": "invalid_arguments", "message": "active plan session is required"}}, ensure_ascii=False),
    )

    items = _snapshot(persistence, conversation_id, node_id)["items"]

    assert [item["type"] for item in items] == ["assistant_process"]
    assert [block["tool_call_id"] for block in items[0]["blocks"]] == ["call-question-error", "call-exit-error"]


def test_snapshot_uses_canonical_timeline_for_process_segments_around_plan_card(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_repository = SQLiteRunRepository(persistence)
    first_run = run_repository.create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="before",
    )
    second_run = run_repository.create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="after",
    )
    repository.add_message(
        conversation_id,
        node_id,
        "assistant",
        "先确认计划。",
        subtype="assistant_round",
        hidden=True,
        transcript_only=True,
        metadata={"run_id": first_run},
        message_id="process-before",
    )
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-exit",
        name="exit_plan_mode",
        arguments={"plan": "执行计划"},
        run_id=first_run,
    )
    repository.add_tool_result(
        conversation_id,
        node_id,
        tool_result_id="result-exit",
        tool_call_id="call-exit",
        output=json.dumps({"plan_id": "plan-1", "status": "awaiting_approval", "message": "ok"}, ensure_ascii=False),
    )
    repository.add_message(
        conversation_id,
        node_id,
        "assistant",
        "批准后继续。",
        subtype="assistant_round",
        hidden=True,
        transcript_only=True,
        metadata={"run_id": second_run},
        message_id="process-after",
    )
    with persistence.connect() as conn:
        conn.execute("UPDATE runs SET created_at = 10 WHERE id = ?", (first_run,))
        conn.execute("UPDATE runs SET created_at = 20 WHERE id = ?", (second_run,))
        conn.execute("UPDATE messages SET created_at = 100 WHERE id = 'process-before'")
        conn.execute("UPDATE tool_calls SET created_at = 100, call_index = 0 WHERE id = 'call-exit'")
        conn.execute("UPDATE messages SET created_at = 100 WHERE id = 'process-after'")

    items = _snapshot(persistence, conversation_id, node_id)["items"]

    assert [item["type"] for item in items] == [
        "assistant_process",
        "plan_approval",
        "assistant_process",
    ]
    assert items[0]["run_id"] == first_run
    assert items[0]["blocks"][0]["content"] == "先确认计划。"
    assert items[1]["id"] == "plan-approval:call-exit"
    assert items[2]["run_id"] == second_run
    assert items[2]["blocks"][0]["content"] == "批准后继续。"


def test_live_patch_keeps_canonical_tool_card_when_stream_entries_exist(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="live",
    )
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-exit",
        name="exit_plan_mode",
        arguments={"plan": "plan"},
        run_id=run_id,
    )
    repository.add_tool_result(
        conversation_id,
        node_id,
        tool_result_id="result-exit",
        tool_call_id="call-exit",
        output=json.dumps({"plan_id": "plan-1", "status": "awaiting_approval", "message": "ok"}, ensure_ascii=False),
    )

    patch = TranscriptAssembler(persistence).patch_session(run_id).feed({
        "type": "message_delta",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "assistant_message_id": "assistant-live",
        "content": "running text",
    })

    items = [operation["item"] for operation in patch["operations"] if operation["op"] == "upsert"]
    assert [item["type"] for item in items] == ["plan_approval", "assistant_process"]
    assert items[0]["id"] == "plan-approval:call-exit"
    assert items[1]["blocks"][-1]["type"] == "content"
    assert items[1]["blocks"][-1]["content"] == "running text"


def test_snapshot_splits_same_node_process_items_by_run_id(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_repository = SQLiteRunRepository(persistence)
    first_run = run_repository.create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="first",
    )
    second_run = run_repository.create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="second",
    )
    finish_repository_run(run_repository, first_run, "completed")
    finish_repository_run(run_repository, second_run, "failed", "boom")
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-first",
        name="shell_command",
        arguments={"command": "one"},
        run_id=first_run,
        call_index=0,
    )
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-second",
        name="shell_command",
        arguments={"command": "two"},
        run_id=second_run,
        call_index=1,
    )
    with persistence.connect() as conn:
        conn.execute("UPDATE tool_calls SET created_at = 10 WHERE id = 'call-first'")
        conn.execute("UPDATE tool_calls SET created_at = 20 WHERE id = 'call-second'")

    process_items = [
        item for item in _snapshot(persistence, conversation_id, node_id)["items"]
        if item["type"] == "assistant_process"
    ]

    assert [item["run_id"] for item in process_items] == [first_run, second_run]
    assert [item["status"] for item in process_items] == ["complete", "error"]


def test_live_stream_aggregates_previous_run_blocks_into_single_process_item(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_repository = SQLiteRunRepository(persistence)
    first_run = run_repository.create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="round-1",
    )
    second_run = run_repository.create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="round-2",
    )
    finish_repository_run(run_repository, first_run, "completed")
    repository.add_message(
        conversation_id,
        node_id,
        "assistant",
        "先思考。",
        subtype="assistant_process_reasoning",
        hidden=True,
        transcript_only=True,
        metadata={"run_id": first_run},
        message_id="reasoning-1",
    )
    repository.add_message(
        conversation_id,
        node_id,
        "assistant",
        "读文件。",
        subtype="assistant_round",
        hidden=True,
        transcript_only=True,
        metadata={"run_id": first_run},
        message_id="content-1",
    )
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-read",
        name="read",
        arguments={"path": "a"},
        run_id=first_run,
        call_index=0,
    )
    repository.add_tool_result(
        conversation_id,
        node_id,
        tool_result_id="result-read",
        tool_call_id="call-read",
        output="content",
        run_id=first_run,
    )
    with persistence.connect() as conn:
        conn.execute("UPDATE runs SET created_at = 10 WHERE id = ?", (first_run,))
        conn.execute("UPDATE runs SET created_at = 20 WHERE id = ?", (second_run,))
        conn.execute("UPDATE messages SET created_at = 100 WHERE id = 'reasoning-1'")
        conn.execute("UPDATE messages SET created_at = 100 WHERE id = 'content-1'")
        conn.execute("UPDATE tool_calls SET created_at = 100 WHERE id = 'call-read'")

    session = TranscriptAssembler(persistence).patch_session(second_run)
    first_patch = session.feed({
        "status": "start",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "assistant_message_id": "assistant-2",
    })
    second_patch = session.feed({
        "event_type": "tool_call",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "tool_call": {"id": "call-write", "name": "write", "arguments": "{}"},
    })

    first_process = next(
        operation["item"]
        for operation in first_patch["operations"]
        if operation["op"] == "upsert" and operation["item"]["type"] == "assistant_process"
    )
    assert first_process["run_id"] == first_run
    assert [block["type"] for block in first_process["blocks"]] == ["reasoning", "content", "tool_call"]
    assert first_process["status"] == "complete"

    second_process = next(
        operation["item"]
        for operation in second_patch["operations"]
        if operation["op"] == "upsert" and operation["item"]["type"] == "assistant_process"
    )
    assert second_process["run_id"] == second_run
    assert [block["type"] for block in second_process["blocks"]] == ["tool_call"]
    assert second_process["blocks"][0]["tool_call_id"] == "call-write"
    assert second_process["status"] == "running"


def test_snapshot_restores_assistant_answer_status_from_corresponding_run(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_repository = SQLiteRunRepository(persistence)
    run_id = run_repository.create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="answer",
    )
    finish_repository_run(run_repository, run_id, "failed", "boom")
    repository.add_message(
        conversation_id,
        node_id,
        "assistant",
        "部分回答",
        subtype="assistant_answer",
        metadata={"run_id": run_id},
        message_id="assistant-failed",
    )

    items = _snapshot(persistence, conversation_id, node_id)["items"]
    answer = next(item for item in items if item["type"] == "assistant_answer")
    error = next(item for item in items if item["type"] == "run_status")

    assert answer["type"] == "assistant_answer"
    assert answer["status"] == "error"
    assert error["message"] == "boom"


def test_snapshot_does_not_read_removed_projection_tables(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    repository.add_message(conversation_id, node_id, "user", "canonical")
    with persistence.connect() as conn:
        removed_tables = (
            "transcript_" + "items",
            "plan_" + "proposals",
            "plan_" + "events",
        )
        for table in removed_tables:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
            assert exists is None

    types = {item["type"] for item in _snapshot(persistence, conversation_id, node_id)["items"]}

    assert types <= TRANSCRIPT_ITEM_TYPES


def test_patch_streams_plain_text_as_process_content_until_complete(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="stream",
    )
    session = TranscriptAssembler(persistence).patch_session(run_id)
    session.feed({
        "status": "start",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "assistant_message_id": "assistant-1",
    })

    first = session.feed({"type": "message_delta", "conversation_id": conversation_id, "node_id": node_id, "content": "A"})
    second = session.feed({"type": "message_delta", "conversation_id": conversation_id, "node_id": node_id, "content": "B"})

    first_process = next(operation for operation in first["operations"] if operation["item"]["type"] == "assistant_process")
    second_process = next(operation for operation in second["operations"] if operation["item"]["type"] == "assistant_process")
    assert "assistant_answer" not in {operation["item"]["type"] for operation in first["operations"] if operation["op"] == "upsert"}
    assert first_process["item"]["blocks"] == [
        {
            "type": "content",
            "id": f"content:{run_id}:0",
            "content": "A",
            "streaming": True,
        }
    ]
    assert second_process["item"]["blocks"][0]["content"] == "AB"
    assert second_process["op"] == "upsert"
    repository.add_message(
        conversation_id,
        node_id,
        "assistant",
        "AB",
        subtype="assistant_answer",
        metadata={"run_id": run_id},
        message_id="assistant-1",
    )

    final = session.feed({
        "status": "complete",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "assistant_message_id": "assistant-1",
    })

    final_answer = next(
        operation
        for operation in final["operations"]
        if operation["op"] == "upsert" and operation["item"]["type"] == "assistant_answer"
    )
    assert final_answer["item"]["content"] == "AB"
    assert final_answer["item"]["status"] == "complete"
    assert len([
        operation for operation in final["operations"]
        if operation["op"] == "upsert" and operation["item"]["id"] == "message:assistant-1"
    ]) == 1


def test_patch_accumulates_plan_process_content_in_one_block(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="plan stream",
    )
    session = TranscriptAssembler(persistence).patch_session(run_id)
    session.feed({
        "status": "start",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "assistant_message_id": "assistant-plan",
    })

    first = session.feed({
        "event_type": "process_content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "content": "计划",
    })
    second = session.feed({
        "event_type": "process_content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "content": "内容",
    })

    first_process = next(operation["item"] for operation in first["operations"] if operation["item"]["type"] == "assistant_process")
    second_process = next(operation["item"] for operation in second["operations"] if operation["item"]["type"] == "assistant_process")
    assert len(first_process["blocks"]) == 1
    assert first_process["blocks"][0]["content"] == "计划"
    assert len(second_process["blocks"]) == 1
    assert second_process["blocks"][0]["id"] == first_process["blocks"][0]["id"]
    assert second_process["blocks"][0]["content"] == "计划内容"


def test_complete_patch_uses_trailing_live_content_as_answer_before_sqlite_assistant_is_persisted(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="stream",
    )
    session = TranscriptAssembler(persistence).patch_session(run_id)
    session.feed({
        "status": "start",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "assistant_message_id": "assistant-late",
    })
    session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "reasoning": "thinking",
    })
    session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "content": "final ",
    })
    live_content = session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "content": "answer",
    })

    final = session.feed({
        "status": "complete",
        "conversation_id": conversation_id,
        "node_id": node_id,
    })

    live_items = [
        operation["item"]
        for operation in live_content["operations"]
        if operation["op"] == "upsert"
    ]
    assert live_items[-1]["type"] == "assistant_process"
    assert [block["type"] for block in live_items[-1]["blocks"]] == ["reasoning", "content"]
    assert live_items[-1]["blocks"][-1]["content"] == "final answer"

    items = [
        operation["item"]
        for operation in final["operations"]
        if operation["op"] == "upsert"
    ]
    assert [item["type"] for item in items] == ["assistant_process", "assistant_answer"]
    assert items[0]["blocks"] == [
        {
            "type": "reasoning",
            "id": f"reasoning:{run_id}:0",
            "content": "thinking",
            "streaming": False,
        }
    ]
    assert items[1]["id"] == "message:assistant-late"
    assert items[1]["content"] == "final answer"


def test_terminal_error_patch_keeps_live_answer_without_canonical_message(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="stream",
    )
    session = TranscriptAssembler(persistence).patch_session(run_id)
    session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "assistant_message_id": "assistant-error",
        "content": "部分回答",
    })

    final = session.feed({
        "type": "run_finished",
        "status": "failed",
        "conversation_id": conversation_id,
        "target_node_id": node_id,
        "assistant_message_id": "assistant-error",
    })

    operations = final["operations"]
    assert not any(operation["op"] == "remove" and operation["id"] == "message:assistant-error" for operation in operations)
    answer = next(
        operation["item"]
        for operation in operations
        if operation["op"] == "upsert" and operation["item"]["id"] == "message:assistant-error"
    )
    assert answer["type"] == "assistant_answer"
    assert answer["content"] == "部分回答"
    assert answer["status"] == "error"


def test_terminal_stopped_patch_keeps_live_answer_without_canonical_message(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="stream",
    )
    session = TranscriptAssembler(persistence).patch_session(run_id)
    session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "assistant_message_id": "assistant-stopped",
        "content": "已生成内容",
    })

    final = session.feed({
        "type": "run_finished",
        "status": "cancelled",
        "conversation_id": conversation_id,
        "target_node_id": node_id,
        "assistant_message_id": "assistant-stopped",
    })

    answer = next(
        operation["item"]
        for operation in final["operations"]
        if operation["op"] == "upsert" and operation["item"]["id"] == "message:assistant-stopped"
    )
    assert answer["content"] == "已生成内容"
    assert answer["status"] == "stopped"


def test_complete_patch_does_not_emit_temporary_answer_without_message_id(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="stream",
    )
    session = TranscriptAssembler(persistence).patch_session(run_id)
    session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "content": "最终答案",
    })

    final = session.feed({
        "status": "complete",
        "conversation_id": conversation_id,
        "node_id": node_id,
    })

    assert final is None or "assistant_answer" not in {
        operation["item"]["type"]
        for operation in final["operations"]
        if operation["op"] == "upsert"
    }


def test_final_patch_uses_canonical_process_blocks_instead_of_live_buffer(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_repository = SQLiteRunRepository(persistence)
    run_id = run_repository.create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="final",
    )
    repository.add_message(
        conversation_id,
        node_id,
        "assistant",
        "已经持久化的过程。",
        subtype="assistant_process_reasoning",
        hidden=True,
        transcript_only=True,
        metadata={"run_id": run_id},
        message_id="reasoning-final",
    )
    finish_repository_run(run_repository, run_id, "completed")
    assembler = TranscriptAssembler(persistence)
    session = assembler.patch_session(run_id)
    session.feed({
        "event_type": "reasoning",
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "reasoning": "已经持久化的过程。",
    }, emit=False)

    patch = session.feed({
        "type": "run_finished",
        "status": "completed",
        "conversation_id": conversation_id,
        "target_node_id": node_id,
    })

    process_items = [
        operation["item"]
        for operation in patch["operations"]
        if operation["op"] == "upsert" and operation["item"]["type"] == "assistant_process"
    ]
    snapshot_process = next(
        item
        for item in assembler.snapshot(conversation_id, node_id)["items"]
        if item["type"] == "assistant_process"
    )
    assert process_items == [snapshot_process]
    assert process_items[0]["blocks"] == [
        {
            "type": "reasoning",
            "id": "reasoning:reasoning-final",
            "content": "已经持久化的过程。",
            "streaming": False,
        }
    ]


def test_sse_attach_from_event_primes_full_stream_state_without_revision_floor(tmp_path):
    async def scenario():
        persistence, _repository = _repo(tmp_path)
        conversation_id, node_id = _conversation(_repository)
        manager = RunManager(repository=SQLiteRunRepository(persistence))
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind=RunKind.CHAT,
            target_node_id=node_id,
            summary="resume",
        )
        await manager.append_event(run.run_id, {
            "status": "content",
            "conversation_id": conversation_id,
            "node_id": node_id,
            "assistant_message_id": "assistant-resume",
            "content": "A",
        })
        await manager.append_event(run.run_id, {
            "status": "content",
            "conversation_id": conversation_id,
            "node_id": node_id,
            "content": "B",
        })

        stream = runs_route._subscribe_sse(
            manager,
            TranscriptAssembler(persistence),
            run.run_id,
            from_event=2,
        )
        line = await asyncio.wait_for(anext(stream), timeout=1)
        await stream.aclose()

        patch = json.loads(line.removeprefix("data: "))
        process = next(
            operation["item"]
            for operation in patch["operations"]
            if operation["op"] == "upsert"
            and operation["item"]["type"] == "assistant_process"
        )
        assert patch["revision"] == 1
        assert process["blocks"][-1]["type"] == "content"
        assert process["blocks"][-1]["content"] == "AB"

    asyncio.run(scenario())


def test_chat_producer_withholds_error_chunk_until_run_finished(tmp_path):
    class ErrorAfterContentManager:
        def __init__(self):
            self.finalized = False

        async def send_message_stream(self, **kwargs):
            yield {
                "status": StreamStatus.CONTENT,
                "content": "live text",
                "node_id": "node-a",
                "conversation_id": kwargs["conversation_id"],
                "run_id": kwargs["run_id"],
                "tokens_used": 0,
            }
            yield {
                "status": StreamStatus.ERROR,
                "content": "",
                "node_id": "node-a",
                "conversation_id": kwargs["conversation_id"],
                "run_id": kwargs["run_id"],
                "error": "boom",
                "tokens_used": 0,
            }
            self.finalized = True

    async def scenario():
        manager = RunManager()
        chat_manager = ErrorAfterContentManager()
        run = await manager.create_run(
            conversation_id="conv-1",
            kind=RunKind.CHAT,
            target_node_id="node-a",
            summary="error",
        )

        await messages_route._produce_chat_run(
            run=run,
            conversation_id="conv-1",
            request=messages_route.SendMessageRequest(
                content="hello",
                parent_node_id="node-a",
            ),
            chat_manager=chat_manager,
            run_manager=manager,
        )

        events = manager.read_events(run.run_id)
        assert chat_manager.finalized is True
        assert [event.get("status") for event in events].count("error") == 0
        assert events[-1]["type"] == "run_finished"
        assert events[-1]["status"] == RunStatus.FAILED.value
        assert events[-1]["error"] == "boom"

    asyncio.run(scenario())


def test_direct_response_persists_canonical_assistant_answer(tmp_path):
    class RouteChatManager:
        def __init__(self, repository):
            self.chat_repository = repository

        def get_conversation(self, conversation_id):
            return None

    async def scenario():
        persistence, repository = _repo(tmp_path)
        conversation_id, node_id = _conversation(repository)
        manager = RunManager(repository=SQLiteRunRepository(persistence))
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind=RunKind.DIRECT_RESPONSE,
            anchor_node_id=node_id,
            summary="/status",
        )
        slash_result = SlashCommandDispatcher().dispatch("/status")

        await messages_route._produce_direct_response(
            run=run,
            conversation_id=conversation_id,
            request=messages_route.SendMessageRequest(
                content="/status",
                parent_node_id=node_id,
            ),
            slash_result=slash_result,
            chat_manager=RouteChatManager(repository),
            run_manager=manager,
        )

        items = TranscriptAssembler(persistence).snapshot(conversation_id, node_id)["items"]
        answer = next(item for item in items if item["type"] == "assistant_answer")
        events = manager.read_events(run.run_id)
        assert "ChatTree" in answer["content"]
        assert answer["message_id"] == f"{run.run_id}:assistant"
        assert not any(event.get("status") == "complete" for event in events)
        assert events[-1]["type"] == "run_finished"

    asyncio.run(scenario())


def test_prune_summary_persists_canonical_assistant_answer(tmp_path):
    class RouteChatManager:
        def __init__(self, repository):
            self.chat_repository = repository

        def get_conversation(self, conversation_id):
            return None

        async def prune_summary(self, conversation_id, parent_node_id, **kwargs):
            return {
                "conversation_id": conversation_id,
                "parent_node_id": parent_node_id,
                "summary_id": "summary-1",
                "covered_node_count": 3,
                "covered_direct_child_count": 2,
                "summary_preview": "durable preview",
            }

    async def scenario():
        persistence, repository = _repo(tmp_path)
        conversation_id, node_id = _conversation(repository)
        manager = RunManager(repository=SQLiteRunRepository(persistence))
        run = await manager.create_run(
            conversation_id=conversation_id,
            kind=RunKind.DIRECT_RESPONSE,
            anchor_node_id=node_id,
            summary="/prune-summary",
        )
        slash_result = SlashCommandDispatcher().dispatch(f"/prune-summary node:{node_id}")

        await messages_route._produce_prune_summary(
            run=run,
            conversation_id=conversation_id,
            request=messages_route.SendMessageRequest(
                content=f"/prune-summary node:{node_id}",
                parent_node_id=node_id,
            ),
            slash_result=slash_result,
            chat_manager=RouteChatManager(repository),
            run_manager=manager,
        )

        items = TranscriptAssembler(persistence).snapshot(conversation_id, node_id)["items"]
        answer = next(item for item in items if item["type"] == "assistant_answer")
        events = manager.read_events(run.run_id)
        assert "剪枝摘要已生成" in answer["content"]
        assert "durable preview" in answer["content"]
        assert answer["message_id"] == f"{run.run_id}:assistant"
        assert not any(event.get("status") == "complete" for event in events)
        assert events[-1]["type"] == "run_finished"

    asyncio.run(scenario())


def test_patch_starts_new_turn_with_canonical_user_message(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    user_id = repository.add_message(conversation_id, node_id, "user", "测试真实流")
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="stream",
    )
    session = TranscriptAssembler(persistence).patch_session(run_id)

    first = session.feed({
        "type": "message_delta",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "assistant_message_id": "assistant-1",
        "content": "OK",
    })
    second = session.feed({
        "type": "message_delta",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "content": "。",
    })

    first_items = [operation["item"] for operation in first["operations"]]
    assert (first["operations"][0]["op"], first_items[0]["type"], first_items[0]["id"]) == (
        "upsert",
        "user_message",
        f"message:{user_id}",
    )
    assert {item["type"] for item in first_items} == {
        "user_message",
        "assistant_process",
    }
    assert "user_message" not in {operation["item"]["type"] for operation in second["operations"]}
    process = next(item for item in first_items if item["type"] == "assistant_process")
    assert process["blocks"][-1]["type"] == "content"


def test_patch_revisions_are_monotonic_per_conversation_node_across_sessions(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_repository = SQLiteRunRepository(persistence)
    first_run = run_repository.create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="first",
    )
    second_run = run_repository.create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="second",
    )
    assembler = TranscriptAssembler(persistence)

    first = assembler.patch_session(first_run).feed({
        "type": "message_delta",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "assistant_message_id": "assistant-1",
        "content": "一",
    })
    second = assembler.patch_session(second_run).feed({
        "type": "message_delta",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "assistant_message_id": "assistant-2",
        "content": "二",
    })
    action_revision = assembler.next_revision(conversation_id, node_id)

    assert [first["revision"], second["revision"], action_revision] == [1, 2, 3]


def test_patch_uses_stable_process_ids_without_running_assistant_answer(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="stream",
    )
    session = TranscriptAssembler(persistence).patch_session(run_id)

    patch = session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "assistant_message_id": "assistant-1",
        "content": "done",
        "reasoning": "idea",
    })

    items = [operation["item"] for operation in patch["operations"]]
    assert {item["type"]: item["id"] for item in items} == {
        "assistant_process": f"process:{node_id}:0",
    }
    assert items[0]["blocks"] == [
        {
            "type": "reasoning",
            "id": f"reasoning:{run_id}:0",
            "content": "idea",
            "streaming": True,
        },
        {
            "type": "content",
            "id": f"content:{run_id}:1",
            "content": "done",
            "streaming": True,
        },
    ]


def test_patch_moves_text_before_tool_call_into_process_content(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="stream",
    )
    session = TranscriptAssembler(persistence).patch_session(run_id)
    session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "content": "我先检查。",
    })
    patch = session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "event_type": "tool_call",
        "tool_calls": [
            {"id": "call-files", "function": {"name": "list_files", "arguments": "{\"path\":\".\"}"}},
        ],
    })

    items = [operation["item"] for operation in patch["operations"] if operation["op"] == "upsert"]

    assert [item["type"] for item in items] == ["assistant_process"]
    assert [block["type"] for block in items[0]["blocks"]] == ["content", "tool_call"]
    assert items[0]["blocks"][0]["content"] == "我先检查。"


def test_patch_drops_whitespace_only_process_content_blocks(tmp_path):
    """流式时模型在思考/工具调用之间输出的纯空白内容不得生成空白 content 块。"""
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="stream",
    )
    session = TranscriptAssembler(persistence).patch_session(run_id)
    session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "reasoning": "先思考。",
    })
    session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "event_type": "process_content",
        "content": "\n",
    })
    session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "event_type": "process_content",
        "content": "  ",
    })
    patch = session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "event_type": "tool_calls_committed",
        "tool_calls": [
            {"id": "call-files", "function": {"name": "list_files", "arguments": "{}"}},
        ],
    })

    process = next(
        operation["item"]
        for operation in patch["operations"]
        if operation["op"] == "upsert" and operation["item"]["type"] == "assistant_process"
    )
    assert [block["type"] for block in process["blocks"]] == ["reasoning", "tool_call"]

    # 中段空白必须保留：hello + \n + world 应合并为一个 content 块
    session2 = TranscriptAssembler(persistence).patch_session("run-whitespace-middle")
    for part in ("hello", "\n", "world"):
        session2.feed({
            "status": "content",
            "conversation_id": conversation_id,
            "node_id": node_id,
            "event_type": "process_content",
            "content": part,
        })
    patch2 = session2.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "event_type": "tool_calls_committed",
        "tool_calls": [
            {"id": "call-shell", "function": {"name": "shell_command", "arguments": "{}"}},
        ],
    })
    process2 = next(
        operation["item"]
        for operation in patch2["operations"]
        if operation["op"] == "upsert" and operation["item"]["type"] == "assistant_process"
    )
    assert [block["type"] for block in process2["blocks"]] == ["content", "tool_call"]
    assert process2["blocks"][0]["content"] == "hello\nworld"


def test_patch_keeps_tool_before_later_reasoning_after_tool_update(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="stream",
    )
    session = TranscriptAssembler(persistence).patch_session(run_id)
    session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "reasoning": "先分析。",
    })
    session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "content": "我先检查。",
    })
    session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "event_type": "tool_calls_committed",
        "tool_calls": [
            {"id": "call-files", "function": {"name": "list_files", "arguments": "{\"path\":\".\"}"}},
        ],
    })
    session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "event_type": "tool_progress",
        "tool_call": {
            "id": "call-files",
            "tool_call_id": "call-files",
            "name": "list_files",
            "status": "running",
            "function": {"name": "list_files", "arguments": "{\"path\":\".\"}"},
        },
    })
    patch = session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "reasoning": "工具后继续分析。",
    })

    process = next(
        operation["item"]
        for operation in patch["operations"]
        if operation["op"] == "upsert" and operation["item"]["type"] == "assistant_process"
    )

    assert [block["type"] for block in process["blocks"]] == [
        "reasoning",
        "content",
        "tool_call",
        "reasoning",
    ]
    assert process["blocks"][2]["tool_call_id"] == "call-files"
    assert process["blocks"][3]["content"] == "工具后继续分析。"


def test_patch_reads_canonical_results_when_live_tool_events_are_slimmed(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="stream",
    )
    session = TranscriptAssembler(persistence).patch_session(run_id)
    cases = [
        (
            "call-files",
            "list_files",
            json.dumps({"files": ["alpha.ts"], "count": 1}),
            "files",
        ),
        (
            "call-shell",
            "shell_command",
            json.dumps({
                "command": "Write-Output ready",
                "cwd": "D:\\Workspace\\ChatTree",
                "exit_code": 0,
                "stdout": "ready\n",
                "stderr": "",
                "timed_out": False,
            }),
            "stdout",
        ),
    ]

    for call_index, (call_id, name, raw_result, expected_key) in enumerate(cases):
        arguments = {"path": "."} if name == "list_files" else {"command": "Write-Output ready"}
        repository.add_tool_call(
            conversation_id,
            node_id,
            tool_call_id=call_id,
            name=name,
            arguments=arguments,
            call_index=call_index,
            status="running",
            run_id=run_id,
        )
        session.feed({
            "status": "content",
            "conversation_id": conversation_id,
            "node_id": node_id,
            "event_type": "tool_calls_committed",
            "tool_calls": [{
                "id": call_id,
                "function": {
                    "name": name,
                    "arguments": json.dumps(arguments),
                },
            }],
        })
        persisted = persist_model_visible_tool_result(
            repository,
            raw_result=raw_result,
            name=name,
            conversation_id=conversation_id,
            node_id=node_id,
            tool_call_id=call_id,
        )
        public_event = messages_route.build_stream_chunk_data({
            "status": StreamStatus.CONTENT,
            "conversation_id": conversation_id,
            "node_id": node_id,
            "run_id": run_id,
            "event_type": "tool_result",
            "tool_call": {
                "tool_call_id": call_id,
                "name": name,
                "content": persisted["content"],
                "raw_content": raw_result,
                "model_visible_content": persisted["content"],
                "tool_result_id": persisted["tool_result_id"],
            },
        }, conversation_id)

        assert "raw_content" not in public_event["tool_call"]
        assert "model_visible_content" not in public_event["tool_call"]
        assert public_event["tool_call"]["content"] == persisted["content"]
        if name == "list_files":
            assert persisted["content"] == raw_result
        else:
            assert persisted["content"] == "Exit code: 0\nStdout:\nready\n"
        assert public_event["status"] == "content"

        patch = session.feed(public_event)
        process = next(
            operation["item"]
            for operation in patch["operations"]
            if operation["op"] == "upsert" and operation["item"]["type"] == "assistant_process"
        )
        block = next(
            block
            for block in process["blocks"]
            if block.get("tool_call_id") == call_id
        )

        assert block["result_preview"] == raw_result
        assert expected_key in json.loads(block["result_preview"])
        assert block["status"] == "complete"


def test_parallel_tool_results_keep_committed_order_and_call_boundaries(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="parallel tools",
    )
    calls = [
        ("call-first", "src/first.py"),
        ("call-second", "src/second.py"),
    ]
    for call_index, (call_id, path) in enumerate(calls):
        repository.add_tool_call(
            conversation_id,
            node_id,
            tool_call_id=call_id,
            name="read",
            arguments={"path": path},
            call_index=call_index,
            status="running",
            run_id=run_id,
        )
    session = TranscriptAssembler(persistence).patch_session(run_id)
    session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "event_type": "tool_calls_committed",
        "tool_calls": [
            {
                "id": call_id,
                "call_index": call_index,
                "function": {"name": "read", "arguments": json.dumps({"path": path})},
            }
            for call_index, (call_id, path) in enumerate(calls)
        ],
    })

    patch = None
    for call_id, path in reversed(calls):
        repository.add_tool_result(
            conversation_id,
            node_id,
            tool_call_id=call_id,
            output=json.dumps({"path": path, "start_line": 1, "line_count": 1, "content": path}),
            run_id=run_id,
        )
        patch = session.feed({
            "status": "done",
            "conversation_id": conversation_id,
            "node_id": node_id,
            "event_type": "tool_result",
            "tool_call": {"tool_call_id": call_id},
        })

    process = next(
        operation["item"]
        for operation in patch["operations"]
        if operation["op"] == "upsert" and operation["item"]["type"] == "assistant_process"
    )
    blocks = [block for block in process["blocks"] if block["type"] == "tool_call"]
    assert [block["tool_call_id"] for block in blocks] == ["call-first", "call-second"]
    assert [json.loads(block["result_preview"])["path"] for block in blocks] == [
        "src/first.py",
        "src/second.py",
    ]


def test_large_structured_tool_result_stays_renderable_in_live_and_saved_transcripts(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="large read",
    )
    call_id = "call-large-read"
    expected_paths = [f"src/large-{index}.py" for index in range(8)]
    arguments = {
        "targets": [
            {"path": path, "start_line": index * 40 + 1, "line_count": 37}
            for index, path in enumerate(expected_paths)
        ],
    }
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id=call_id,
        name="read",
        arguments=arguments,
        run_id=run_id,
    )
    session = TranscriptAssembler(persistence).patch_session(run_id)
    session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "event_type": "tool_calls_committed",
        "tool_calls": [{
            "id": call_id,
            "function": {"name": "read", "arguments": json.dumps(arguments)},
        }],
    })
    raw_result = json.dumps({
        "files": [
            {
                "path": path,
                "start_line": index * 40 + 1,
                "line_count": 37,
                "total_lines": 400,
                "truncated": True,
                "content": f"{index * 40 + 1}\t" + (str(index) * 20_000),
            }
            for index, path in enumerate(expected_paths)
        ],
    })
    persisted = persist_model_visible_tool_result(
        repository,
        raw_result=raw_result,
        name="read",
        conversation_id=conversation_id,
        node_id=node_id,
        tool_call_id=call_id,
    )

    with persistence.connect() as conn:
        row = conn.execute(
            "SELECT output_preview, output_blob_id FROM tool_results WHERE tool_call_id = ?",
            (call_id,),
        ).fetchone()
        stored_preview = json.loads(row["output_preview"])
        assert len(row["output_preview"]) <= 4096
        assert row["output_blob_id"]
        assert stored_preview["files"][0]["line_count"] == 37
        assert [file["path"] for file in stored_preview["files"]] == expected_paths
        conn.execute(
            "UPDATE tool_results SET output_preview = ? WHERE tool_call_id = ?",
            (raw_result[:4096], call_id),
        )

    public_event = messages_route.build_stream_chunk_data({
        "status": StreamStatus.CONTENT,
        "conversation_id": conversation_id,
        "node_id": node_id,
        "run_id": run_id,
        "event_type": "tool_result",
        "tool_call": {
            "tool_call_id": call_id,
            "name": "read",
            "content": persisted["content"],
            "raw_content": raw_result,
            "model_visible_content": persisted["content"],
            "tool_result_id": persisted["tool_result_id"],
        },
    }, conversation_id)
    patch = session.feed(public_event)
    process = next(
        operation["item"]
        for operation in patch["operations"]
        if operation["op"] == "upsert" and operation["item"]["type"] == "assistant_process"
    )
    live_block = next(block for block in process["blocks"] if block.get("tool_call_id") == call_id)
    live_preview = json.loads(live_block["result_preview"])
    assert live_preview["files"][0]["line_count"] == 37
    assert live_preview["files"][0]["content"].endswith("…")
    assert [file["path"] for file in live_preview["files"]] == expected_paths

    saved_process = next(
        item
        for item in _snapshot(persistence, conversation_id, node_id)["items"]
        if item["type"] == "assistant_process"
    )
    saved_preview = json.loads(saved_process["blocks"][0]["result_preview"])
    assert saved_preview["files"][0]["start_line"] == 1
    assert saved_preview["files"][0]["line_count"] == 37
    assert [file["path"] for file in saved_preview["files"]] == expected_paths


def test_patch_updates_live_tool_approval_request_and_result_with_stable_id(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="approval",
    )
    session = TranscriptAssembler(persistence).patch_session(run_id)

    request_patch = session.feed({
        "event_type": "tool_approval_request",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "approval": {
            "tool_call_id": "call-shell",
            "tool_name": "shell_command",
            "arguments_preview": "{\"command\":\"pwd\"}",
            "status": "pending",
        },
    })
    result_patch = session.feed({
        "event_type": "tool_approval_result",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "approval": {
            "tool_call_id": "call-shell",
            "tool_name": "shell_command",
            "status": "approved",
        },
    })

    request_item = request_patch["operations"][0]["item"]
    result_item = result_patch["operations"][0]["item"]
    assert request_item["id"] == "tool-approval:call-shell"
    assert request_item["status"] == "awaiting_approval"
    assert result_item["id"] == "tool-approval:call-shell"
    assert result_item["status"] == "approved"


def test_patch_only_upserts_changed_items(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="approval",
    )
    session = TranscriptAssembler(persistence).patch_session(run_id)
    session.feed({
        "status": "start",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "assistant_message_id": "assistant-approval",
    })
    session.feed({
        "event_type": "tool_approval_request",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "approval": {
            "tool_call_id": "call-shell",
            "tool_name": "shell_command",
            "arguments_preview": '{"command":"pwd"}',
            "status": "pending",
        },
    })

    patch = session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "content": "waiting explanation",
    })

    items = [
        operation["item"]
        for operation in patch["operations"]
        if operation["op"] == "upsert"
    ]
    assert [item["type"] for item in items] == ["assistant_process"]
    assert items[0]["blocks"][-1]["type"] == "content"
    assert items[0]["blocks"][-1]["content"] == "waiting explanation"


def test_patch_keeps_stopping_out_of_assistant_process_status(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="stop",
    )

    patch = TranscriptAssembler(persistence).patch_session(run_id).feed({
        "status": 'stopping',
        "conversation_id": conversation_id,
        "node_id": node_id,
        "reasoning": "还在收尾",
    })
    items = [operation["item"] for operation in patch["operations"]]

    assert next(item for item in items if item["type"] == "assistant_process")["status"] == "stopped"
    assert next(item for item in items if item["type"] == "run_status")["status"] == 'stopping'


def test_patch_upsert_carries_global_transcript_index(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, root_id = _conversation(repository)
    child_id = repository.create_node(conversation_id, parent_id=root_id, child_order=0)
    root_message_id = repository.add_message(conversation_id, root_id, "user", "first")
    child_message_id = repository.add_message(conversation_id, child_id, "user", "second")
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=child_id,
        summary="index",
    )

    patch = TranscriptAssembler(persistence).patch_session(run_id).feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": child_id,
        "assistant_message_id": "assistant-1",
        "content": "answer",
    })

    index_by_id = {
        operation["item"]["id"]: operation["index"]
        for operation in patch["operations"]
        if operation["op"] == "upsert"
    }
    assert index_by_id == {
        f"message:{child_message_id}": 1,
        f"process:{child_id}:0": 2,
    }
    assert f"message:{root_message_id}" not in index_by_id


def test_patch_emits_run_status_for_empty_terminal_failure_or_stop(tmp_path):
    for terminal_status, expected in (
        ("failed", "error"),
        ("error", "error"),
        ("stopped", "stopped"),
        ("cancelled", "stopped"),
        ("interrupted", "stopped"),
    ):
        persistence, repository = _repo(tmp_path / terminal_status)
        conversation_id, node_id = _conversation(repository)
        run_id = SQLiteRunRepository(persistence).create_run(
            conversation_id,
            kind="chat",
            target_node_id=node_id,
            summary=terminal_status,
        )

        event = {
            "type": "run_finished",
            "status": terminal_status,
            "conversation_id": conversation_id,
            "target_node_id": node_id,
            "run_id": run_id,
        }
        if expected == "error":
            event["error"] = "upstream quota exceeded"
        patch = TranscriptAssembler(persistence).patch_session(run_id).feed(event)

        items = [
            operation["item"]
            for operation in patch["operations"]
            if operation["op"] == "upsert"
        ]
        expected_item = {
            "type": "run_status",
            "id": f"run-status:{run_id}",
            "conversation_id": conversation_id,
            "node_id": node_id,
            "run_id": run_id,
            "status": expected,
        }
        if expected == "error":
            expected_item["message"] = "upstream quota exceeded"
        assert items == [expected_item]
        assert patch["operations"][0]["index"] == 0


def test_snapshot_assembles_plan_approval_from_exit_plan_mode_tool(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    repository.add_tool_call(
        conversation_id,
        node_id,
        tool_call_id="call-exit",
        name="exit_plan_mode",
        arguments={"plan": "1. 改后端\n2. 跑测试"},
    )
    repository.add_tool_result(
        conversation_id,
        node_id,
        tool_result_id="result-exit",
        tool_call_id="call-exit",
        output=json.dumps({"plan_id": "plan-1", "status": "approved"}, ensure_ascii=False),
    )

    approval = _snapshot(persistence, conversation_id, node_id)["items"][0]

    assert approval["type"] == "plan_approval"
    assert approval["id"] == "plan-approval:call-exit"
    assert approval["tool_call_id"] == "call-exit"
    assert approval["plan_id"] == "plan-1"
    assert approval["status"] == "approved"
    assert approval["plan"] == "1. 改后端\n2. 跑测试"


def test_snapshot_assembles_bound_task_notification_from_canonical_table(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="workflow",
        anchor_node_id=node_id,
        summary="workflow finished",
    )
    with persistence.connect() as conn:
        conn.execute(
            """
            INSERT INTO task_notifications (
              id,
              conversation_id,
              source_run_id,
              source_run_kind,
              status,
              summary,
              content,
              delivery_node_id,
              created_at,
              updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, strftime('%s', 'now'), strftime('%s', 'now'))
            """,
            (
                "notification-1",
                conversation_id,
                run_id,
                "workflow",
                "bound",
                "工作流完成",
                "产物已生成",
                node_id,
            ),
        )

    notification = _snapshot(persistence, conversation_id, node_id)["items"][0]

    assert notification["type"] == "task_notification"
    assert notification["id"] == "task-notification:notification-1"
    assert notification["node_id"] == node_id
    assert notification["source_run_id"] == run_id
    assert notification["source_run_kind"] == "workflow"
    assert notification["summary"] == "工作流完成"
    assert notification["content"] == "产物已生成"


def test_snapshot_omits_unbound_task_notification(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="subagent",
        anchor_node_id=node_id,
        summary="background agent",
    )
    with persistence.connect() as conn:
        conn.execute(
            """
            INSERT INTO task_notifications (
              id,
              conversation_id,
              source_run_id,
              source_run_kind,
              status,
              summary,
              content,
              created_at,
              updated_at
            )
            VALUES (?, ?, ?, ?, 'unbound', ?, ?, strftime('%s', 'now'), strftime('%s', 'now'))
            """,
            (
                "notification-unbound",
                conversation_id,
                run_id,
                "subagent",
                "agent finished",
                "result",
            ),
        )

    snapshot = _snapshot(persistence, conversation_id, node_id)

    assert all(item["type"] != "task_notification" for item in snapshot["items"])


def test_unbound_child_notification_does_not_shift_parent_process_patch(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, root_id = _conversation(repository)
    node_id = repository.create_node(
        conversation_id,
        parent_id=root_id,
        child_order=0,
    )
    repository.add_message(conversation_id, node_id, "user", "test_wait_agent")
    run_repository = SQLiteRunRepository(persistence)
    parent_run_id = run_repository.create_run(
        conversation_id,
        kind="chat",
        anchor_node_id=root_id,
        target_node_id=node_id,
        summary="test_wait_agent",
    )
    session = TranscriptAssembler(persistence).patch_session(parent_run_id)
    first = session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "run_id": parent_run_id,
        "reasoning": "spawn and wait",
    })
    first_process = next(
        operation
        for operation in first["operations"]
        if operation["op"] == "upsert"
        and operation["item"]["type"] == "assistant_process"
    )
    assert first_process["index"] == 1

    child_run_id = run_repository.create_run(
        conversation_id,
        kind="subagent",
        created_by_run_id=parent_run_id,
        anchor_node_id=root_id,
        summary="slow child",
    )
    with persistence.connect() as conn:
        conn.execute(
            """
            INSERT INTO task_notifications (
              id,
              conversation_id,
              source_run_id,
              source_run_kind,
              status,
              summary,
              content,
              created_at,
              updated_at
            )
            VALUES (?, ?, ?, 'subagent', 'unbound', ?, ?, strftime('%s', 'now'), strftime('%s', 'now'))
            """,
            (
                "notification-child",
                conversation_id,
                child_run_id,
                "child finished",
                "result",
            ),
        )

    second = session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "run_id": parent_run_id,
        "content": "continue after wait",
    })
    second_process = next(
        operation
        for operation in second["operations"]
        if operation["op"] == "upsert"
        and operation["item"]["type"] == "assistant_process"
    )

    assert second_process["index"] == first_process["index"]
    assert all(
        operation.get("item", {}).get("type") != "task_notification"
        for operation in second["operations"]
    )


def test_patch_on_child_node_after_error_keeps_user_message_at_branch_index(tmp_path):
    """出错后续发"继续"：子节点流式 patch 必须把用户消息插在分支正确位置，而非回退到末尾。"""
    persistence, repository = _repo(tmp_path)
    conversation_id, root_id = _conversation(repository)
    repository.add_message(conversation_id, root_id, "user", "first question")
    child_id = repository.create_node(conversation_id, parent_id=root_id, child_order=0)
    repository.add_message(conversation_id, child_id, "user", "继续")
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=child_id,
        summary="continue after error",
    )
    session = TranscriptAssembler(persistence).patch_session(run_id)
    patch = session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": child_id,
        "content": "retry answer",
    })
    assert patch is not None

    upserts = [
        (operation["item"], operation["index"])
        for operation in patch["operations"]
        if operation["op"] == "upsert"
    ]
    types = [item["type"] for item, _ in upserts]
    assert "user_message" in types
    assert "assistant_process" in types

    user_item, user_index = next(
        (item, idx) for item, idx in upserts if item["type"] == "user_message"
    )
    _, process_index = next(
        (item, idx) for item, idx in upserts if item["type"] == "assistant_process"
    )
    # 用户消息"继续"必须在 assistant_process 之前
    assert user_item["content"] == "继续"
    assert user_index < process_index

    # index 必须来自 index_by_id（分支绝对位置），不能回退到 len(snapshot_items)
    stream = session._stream_state()
    stream["node_id"] = child_id
    stream["target_node_id"] = child_id
    snapshot_items = TranscriptAssembler(persistence).snapshot(
        conversation_id, child_id, active_streams=[stream],
    )["items"]
    index_by_id = {
        str(item.get("id") or ""): idx
        for idx, item in enumerate(snapshot_items)
        if item.get("id")
    }
    for item, index in upserts:
        item_id = str(item.get("id") or "")
        assert item_id in index_by_id, f"item {item_id} missing from snapshot"
        assert index == index_by_id[item_id], (
            f"item {item_id} patch index {index} != snapshot index {index_by_id[item_id]}"
        )


def test_patch_fallback_anchors_user_message_before_stream_items(tmp_path):
    """snapshot 因时序竞态缺少用户消息时，patch 也不得把它排到流式内容之后。"""
    persistence, repository = _repo(tmp_path)
    conversation_id, root_id = _conversation(repository)
    repository.add_message(conversation_id, root_id, "user", "first question")
    child_id = repository.create_node(conversation_id, parent_id=root_id, child_order=0)
    repository.add_message(conversation_id, child_id, "user", "继续")
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=child_id,
        summary="fallback ordering",
    )
    assembler = TranscriptAssembler(persistence)
    original_snapshot = assembler.snapshot

    def snapshot_without_user_messages(*args, **kwargs):
        result = original_snapshot(*args, **kwargs)
        result["items"] = [
            item for item in result["items"] if item.get("type") != "user_message"
        ]
        return result

    assembler.snapshot = snapshot_without_user_messages
    session = assembler.patch_session(run_id)
    patch = session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": child_id,
        "content": "answer",
    })
    assert patch is not None

    upserts = [
        (operation["item"], operation["index"])
        for operation in patch["operations"]
        if operation["op"] == "upsert"
    ]
    user_index = next(
        idx for item, idx in upserts if item["type"] == "user_message"
    )
    process_index = next(
        idx for item, idx in upserts if item["type"] == "assistant_process"
    )
    # 同索引时前端按操作顺序顺延，此处只需保证用户消息不在流式内容之后
    assert user_index <= process_index


def test_snapshot_revision_continues_patch_chain_after_reload(tmp_path):
    """流式期间重载快照后，revision 必须停留在 patch 前沿，
    否则前端会因 revision !== state.revision + 1 拒绝后续所有 patch。"""
    persistence, repository = _repo(tmp_path)
    conversation_id, root_id = _conversation(repository)
    repository.add_message(conversation_id, root_id, "user", "继续")
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=root_id,
        summary="revision frontier",
    )
    assembler = TranscriptAssembler(persistence)
    session = assembler.patch_session(run_id)
    patch = session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": root_id,
        "content": "answer",
    })
    assert patch is not None

    snapshot = assembler.snapshot(conversation_id, root_id)
    assert snapshot["revision"] == patch["revision"]

    # 前端重载快照后，下一个 patch 恰好是 revision + 1，可以继续应用
    next_patch = session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": root_id,
        "content": "answer more",
    })
    assert next_patch is not None
    assert next_patch["revision"] == snapshot["revision"] + 1


def test_continuation_session_clears_stale_run_status_error(tmp_path):
    """同一节点上失败 run 残留的 run_status 错误项，必须被续写子 run 的首帧 diff 清除，
    无需刷新快照（回归：跨 run 会话共享节点基线）。"""
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    repository.add_message(conversation_id, node_id, "user", "生成内容")
    run_repository = SQLiteRunRepository(persistence)

    failed_run = run_repository.create_run(
        conversation_id, kind="chat", target_node_id=node_id, summary="原始"
    )
    finish_repository_run(run_repository, failed_run, "failed", "ConnectTimeout")

    assembler = TranscriptAssembler(persistence)
    # 失败 run 自身会话：落一条 run_status 错误项
    failed_patch = assembler.patch_session(failed_run).feed({
        "type": "run_finished",
        "run_id": failed_run,
        "status": "failed",
        "error": "ConnectTimeout",
        "conversation_id": conversation_id,
        "target_node_id": node_id,
    })
    error_item = next(
        operation["item"] for operation in failed_patch["operations"]
        if operation["op"] == "upsert" and operation["item"]["type"] == "run_status"
    )
    assert error_item["status"] == "error"
    assert error_item["message"] == "ConnectTimeout"

    with persistence.connect() as conn:
        conn.execute("UPDATE runs SET created_at = 10 WHERE id = ?", (failed_run,))

    # 续写子 run 在同一节点：首帧即应将该陈旧错误项作为 remove 发回
    continue_run = run_repository.create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="自动续写",
        created_by_run_id=failed_run,
    )
    with persistence.connect() as conn:
        conn.execute("UPDATE runs SET created_at = 20 WHERE id = ?", (continue_run,))
    continue_session = assembler.patch_session(continue_run)
    continue_patch = continue_session.feed({
        "status": "content",
        "run_id": continue_run,
        "conversation_id": conversation_id,
        "target_node_id": node_id,
        "content": "续写内容",
    })
    removed = [
        operation for operation in continue_patch["operations"]
        if operation["op"] == "remove"
    ]
    assert {operation["id"] for operation in removed} == {f"run-status:{failed_run}"}


def test_snapshot_run_status_not_shadowed_by_later_tool_run(tmp_path):
    """后启动的工具 run 不得遮蔽失败 chat run 的状态：快照与实时 patch 必须产出
    同一个 run-status 错误项（回归：此前快照漏掉该项，前后列表相差一项）。"""
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_repository = SQLiteRunRepository(persistence)
    chat_run = run_repository.create_run(
        conversation_id, kind="chat", target_node_id=node_id, summary="main"
    )
    tool_run = run_repository.create_run(
        conversation_id, kind="subagent", anchor_node_id=node_id, target_node_id=None, summary="tool"
    )
    with persistence.connect() as conn:
        conn.execute(
            "UPDATE runs SET status='failed', created_at=10, metadata_json=? WHERE id=?",
            (json.dumps({"error": "模型调用失败"}), chat_run),
        )
        conn.execute("UPDATE runs SET status='running', created_at=20 WHERE id=?", (tool_run,))

    assembler = TranscriptAssembler(persistence)
    patch = assembler.patch_session(chat_run).feed({
        "type": "run_finished",
        "run_id": chat_run,
        "status": "failed",
        "error": "模型调用失败",
        "conversation_id": conversation_id,
        "target_node_id": node_id,
    })
    error_item = next(
        operation["item"] for operation in patch["operations"]
        if operation["op"] == "upsert" and operation["item"]["type"] == "run_status"
    )
    assert error_item["status"] == "error"
    assert error_item["run_id"] == chat_run

    snapshot_status = [
        item for item in _snapshot(persistence, conversation_id, node_id)["items"]
        if item["type"] == "run_status"
    ]
    assert len(snapshot_status) == 1
    assert snapshot_status[0]["id"] == error_item["id"]
    assert snapshot_status[0]["status"] == error_item["status"] == "error"
    assert snapshot_status[0]["message"] == error_item["message"] == "模型调用失败"


def test_patch_reports_live_duration_for_running_process(tmp_path):
    """运行中的 assistant_process 必须携带动态 duration_ms，
    让前端"已处理"标签在流式期间即可显示实时等待用时。"""
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_id = SQLiteRunRepository(persistence).create_run(
        conversation_id,
        kind="chat",
        target_node_id=node_id,
        summary="live duration",
    )
    with persistence.connect() as conn:
        conn.execute("UPDATE runs SET created_at = ? WHERE id = ?", (time.time() - 5, run_id))

    session = TranscriptAssembler(persistence).patch_session(run_id)
    patch = session.feed({
        "status": "content",
        "conversation_id": conversation_id,
        "node_id": node_id,
        "content": "live",
    })
    process = next(
        operation["item"]
        for operation in patch["operations"]
        if operation["op"] == "upsert" and operation["item"]["type"] == "assistant_process"
    )
    assert process["duration_ms"] is not None
    assert process["duration_ms"] >= 4000


def test_run_transcript_approval_keeps_provider_id_and_run_scoped_storage_id(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_repository = SQLiteRunRepository(persistence)
    run_id = run_repository.create_run(
        conversation_id,
        kind="subagent",
        anchor_node_id=node_id,
        summary="approval",
    )
    run = run_repository.get_run(run_id)
    session = TranscriptAssembler(persistence).run_patch_session(run)
    session.feed({
        "event_index": 0,
        "status": "content",
        "event_type": "tool_calls_committed",
        "tool_calls": [{
            "id": "provider-call",
            "function": {"name": "write", "arguments": '{"path":"out.txt"}'},
        }],
    })

    waiting_patch = session.feed({
        "event_index": 1,
        "status": "waiting_approval",
        "event_type": "tool_approval_request",
        "approval": {
            "tool_call_id": "provider-call",
            "tool_name": "write",
            "arguments_preview": '{"path":"out.txt"}',
        },
    })
    waiting = next(
        operation["item"]
        for operation in waiting_patch["operations"]
        if operation["op"] == "upsert" and operation["item"]["type"] == "tool_approval"
    )
    assert waiting["id"] == f"tool-approval:{run_id}:provider-call"
    assert waiting["tool_call_id"] == "provider-call"
    assert waiting["node_id"] == node_id
    assert waiting["run_id"] == run_id
    assert waiting["status"] == "awaiting_approval"

    approved_patch = session.feed({
        "event_index": 2,
        "status": "running",
        "event_type": "tool_approval_result",
        "approval": {
            "tool_call_id": "provider-call",
            "tool_name": "write",
            "status": "approved",
        },
    })
    approved = next(
        operation["item"]
        for operation in approved_patch["operations"]
        if operation["op"] == "upsert" and operation["item"]["type"] == "tool_approval"
    )
    assert approved["tool_call_id"] == "provider-call"
    assert approved["status"] == "approved"


def test_live_run_projection_omits_housekeeping_tool_entries(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_repository = SQLiteRunRepository(persistence)
    run_id = run_repository.create_run(
        conversation_id,
        kind="subagent",
        anchor_node_id=node_id,
    )
    run = run_repository.get_run(run_id)
    session = TranscriptAssembler(persistence).run_patch_session(run)

    patch = session.feed({
        "event_index": 0,
        "status": "content",
        "event_type": "tool_calls_committed",
        "tool_calls": [{
            "id": "provider-memory",
            "function": {"name": "memory", "arguments": "{}"},
        }],
    })

    process_items = [
        operation["item"]
        for operation in patch["operations"]
        if operation["op"] == "upsert"
        and operation["item"]["type"] == "assistant_process"
    ]
    assert all(
        block["type"] != "tool_call"
        for item in process_items
        for block in item["blocks"]
    )


def test_run_transcript_reducer_does_not_reload_storage_for_text_chunks(tmp_path, monkeypatch):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_repository = SQLiteRunRepository(persistence)
    run_id = run_repository.create_run(
        conversation_id,
        kind="subagent",
        anchor_node_id=node_id,
        summary="long stream",
    )
    assembler = TranscriptAssembler(persistence)
    session = assembler.run_patch_session(run_repository.get_run(run_id))
    storage_reads = 0
    original = assembler._load_run_tool_data

    def counted(run):
        nonlocal storage_reads
        storage_reads += 1
        return original(run)

    monkeypatch.setattr(assembler, "_load_run_tool_data", counted)
    for event_index in range(200):
        session.feed({
            "event_index": event_index,
            "status": "content",
            "content": "x",
        })

    state = session.reducer.snapshot()
    assert storage_reads == 0
    assert session.revision == 200
    assert len(state["entries"]) == 1
    assert state["entries"][0]["block"]["content"] == "x" * 200


def test_run_transcript_projects_failed_and_stopped_terminal_states(tmp_path):
    persistence, repository = _repo(tmp_path)
    conversation_id, node_id = _conversation(repository)
    run_repository = SQLiteRunRepository(persistence)
    assembler = TranscriptAssembler(persistence)

    for terminal_status, expected_status in (("failed", "error"), ("stopped", "stopped")):
        run_id = run_repository.create_run(
            conversation_id,
            kind="subagent",
            anchor_node_id=node_id,
            summary=terminal_status,
        )
        run = run_repository.get_run(run_id)
        session = assembler.run_patch_session(run)
        session.feed({
            "event_index": 0,
            "status": "content",
            "event_type": "reasoning",
            "content": "working",
        })
        terminal_run = {
            **run,
            "status": terminal_status,
            "event_count": 2,
            "metadata": {"error": "mock failure"} if terminal_status == "failed" else {},
        }
        patch = session.feed({
            "event_index": 1,
            "type": "run_finished",
            "status": terminal_status,
            "error": "mock failure" if terminal_status == "failed" else None,
        }, run=terminal_run)
        items = [
            operation["item"]
            for operation in patch["operations"]
            if operation["op"] == "upsert"
        ]
        process = next(item for item in items if item["type"] == "assistant_process")
        status = next(item for item in items if item["type"] == "run_status")
        assert process["status"] == expected_status
        assert status["status"] == expected_status
