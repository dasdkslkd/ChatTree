import asyncio
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from backend.core.config.types import Role
from backend.core.tools.orchestrator import ToolOrchestrator
from backend.core.tools.security.approval import ApprovalManager
from backend.core.tools.security.logical_sandbox import LogicalSandbox
from backend.core.tools.security.permissions import (
    PermissionContext,
    PermissionEngine,
    PermissionRule,
)


class FakeToolManager:
    def __init__(self):
        self.calls = []

    async def execute_tool(self, name, arguments, workspace=None, runtime_context=None):
        self.calls.append((name, arguments))
        return json.dumps({"ok": True, "name": name}, ensure_ascii=False)


def make_tool_call(name="web", args=None):
    return {
        "id": "call-1",
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(
                args or {"action": "search", "query": "ChatTree"},
                ensure_ascii=False,
            ),
        },
    }


def make_raw_tool_call(name="web", raw_arguments=""):
    return {
        "id": "call-1",
        "type": "function",
        "function": {
            "name": name,
            "arguments": raw_arguments,
        },
    }


def make_orchestrator(permission_engine, logical_sandbox, approval_manager=None):
    tool_manager = FakeToolManager()
    return (
        ToolOrchestrator(
            tool_manager=tool_manager,
            permission_engine=permission_engine,
            approval_manager=approval_manager or ApprovalManager(),
            logical_sandbox=logical_sandbox,
        ),
        tool_manager,
    )


def make_permission_context(tool_name="filesystem__read", arguments=None):
    return PermissionContext(
        conversation_id="conv-1",
        node_id="node-1",
        tool_call_id="call-1",
        tool_name=tool_name,
        arguments=arguments or {},
        source="model",
    )


def is_approval_request(event):
    return (
        event.get("event_type") == "tool_approval"
        and event.get("phase") == "requested"
    )


def approval_events(events):
    return [
        event
        for event in events
        if event.get("event_type") == "tool_approval"
    ]


def approval_phases(events):
    return [event["phase"] for event in approval_events(events)]


async def _allowed_tool_executes_manager(tmp_path):
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine.default(),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
    )

    message = await orchestrator.execute_tool_call(
        make_tool_call("web", {"action": "search", "query": "中文"}),
        conversation_id="conv-1",
        node_id="node-1",
    )

    assert tool_manager.calls == [("web", {"action": "search", "query": "中文"})]
    assert message["role"] == Role.TOOL
    assert message["name"] == "web"
    assert message["tool_call_id"] == "call-1"
    assert message["tool_calls"] is None
    assert json.loads(message["content"]) == {"ok": True, "name": "web"}


def test_allowed_tool_executes_manager_and_returns_tool_message(tmp_path):
    asyncio.run(_allowed_tool_executes_manager(tmp_path))


async def _denied_tool_does_not_execute_manager(tmp_path):
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine(
            rules=[
                PermissionRule(
                    id="deny-danger",
                    behavior="deny",
                    target_type="tool",
                    pattern="danger_tool",
                )
            ]
        ),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
    )

    message = await orchestrator.execute_tool_call(
        make_tool_call("danger_tool", {"value": 1}),
        conversation_id="conv-1",
        node_id="node-1",
    )

    assert tool_manager.calls == []
    assert message["role"] == Role.TOOL
    error = json.loads(message["content"])["error"]
    assert error["type"] == "permission_denied"
    assert error["tool_name"] == "danger_tool"
    assert "deny-danger" in error["reason"]


def test_denied_tool_returns_permission_denied_without_manager_call(tmp_path):
    asyncio.run(_denied_tool_does_not_execute_manager(tmp_path))


async def _sandbox_violation_for_edit_path_like_args(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    protected_target = workspace / ".git" / "config"
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine(
            rules=[
                PermissionRule(
                    id="allow-edit",
                    behavior="allow",
                    target_type="tool",
                    pattern="mcp__filesystem__edit",
                )
            ]
        ),
        LogicalSandbox(workspace_roots=[workspace], protected_paths=[".git"]),
    )

    message = await orchestrator.execute_tool_call(
        make_tool_call(
            "mcp__filesystem__edit",
            {"file_path": str(protected_target), "edits": []},
        ),
        conversation_id="conv-1",
        node_id="node-1",
    )

    assert tool_manager.calls == []
    error = json.loads(message["content"])["error"]
    assert error["type"] == "permission_denied"
    assert error["tool_name"] == "mcp__filesystem__edit"
    assert "protected path" in error["reason"]


def test_sandbox_protected_write_violation_for_edit_path_like_args(tmp_path):
    asyncio.run(_sandbox_violation_for_edit_path_like_args(tmp_path))


async def _sandbox_violation_for_destination_arg(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    protected_target = workspace / ".git" / "config"
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine(
            rules=[
                PermissionRule(
                    id="allow-copy",
                    behavior="allow",
                    target_type="tool",
                    pattern="copy_file",
                )
            ]
        ),
        LogicalSandbox(workspace_roots=[workspace], protected_paths=[".git"]),
    )

    message = await orchestrator.execute_tool_call(
        make_tool_call(
            "copy_file",
            {
                "source": str(workspace / "notes.txt"),
                "destination": str(protected_target),
            },
        ),
        conversation_id="conv-1",
        node_id="node-1",
    )

    assert tool_manager.calls == []
    error = json.loads(message["content"])["error"]
    assert error["type"] == "permission_denied"
    assert error["tool_name"] == "copy_file"
    assert "protected path" in error["reason"]


def test_sandbox_protected_write_violation_for_destination_arg(tmp_path):
    asyncio.run(_sandbox_violation_for_destination_arg(tmp_path))


async def _invalid_json_arguments_are_normalized_for_tool_manager(tmp_path):
    raw_arguments = '{"query": "ChatTree"'
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine.default(),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
    )

    message = await orchestrator.execute_tool_call(
        make_raw_tool_call("web", raw_arguments),
        conversation_id="conv-1",
        node_id="node-1",
    )

    assert tool_manager.calls == [
        ("web", {"action": "search", "query": raw_arguments})
    ]
    assert json.loads(message["content"]) == {"ok": True, "name": "web"}


def test_invalid_json_arguments_are_normalized_for_tool_manager(tmp_path):
    asyncio.run(_invalid_json_arguments_are_normalized_for_tool_manager(tmp_path))


async def _ask_approval_approve_once_executes_manager(tmp_path):
    decision = PermissionEngine.default().evaluate(
        make_permission_context("filesystem__read", {"path": "notes.txt"})
    )
    assert decision.behavior == "ask"

    approval_manager = ApprovalManager(timeout_seconds=1)
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine.default(),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
        approval_manager=approval_manager,
    )
    events = []

    async def emit_event(event):
        events.append(event)
        if is_approval_request(event):
            assert event["ref"] == 0
            assert event["risk_level"] == "medium"
            assert event["suggested_actions"] == [
                "allow_once",
                "allow_session",
                "deny",
            ]
            asyncio.get_running_loop().call_soon(
                approval_manager.decide,
                event["approval_id"],
                "approve",
                "once",
            )

    message = await orchestrator.execute_tool_call(
        make_tool_call("filesystem__read", {"path": "notes.txt"}),
        conversation_id="conv-1",
        node_id="node-1",
        emit_event=emit_event,
        tool_ref=0,
    )

    assert [event["event_type"] for event in events] == [
        "tool_approval",
        "tool_approval",
        "tool_execution_started",
    ]
    assert approval_phases(events) == ["requested", "resolved"]
    assert events[1] == {
        "event_type": "tool_approval",
        "ref": 0,
        "phase": "resolved",
        "approval_id": events[0]["approval_id"],
        "decision": "approved",
        "scope": "once",
        "resolved_at": events[1]["resolved_at"],
    }
    assert events[1]["resolved_at"] > 0
    assert tool_manager.calls == [("filesystem__read", {"path": "notes.txt"})]
    assert json.loads(message["content"]) == {
        "ok": True,
        "name": "filesystem__read",
    }


def test_ask_approval_approve_once_executes_manager(tmp_path):
    asyncio.run(_ask_approval_approve_once_executes_manager(tmp_path))


async def _ask_approval_can_be_decided_synchronously_in_emit_event(tmp_path):
    approval_manager = ApprovalManager(timeout_seconds=1)
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine.default(),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
        approval_manager=approval_manager,
    )
    events = []

    async def emit_event(event):
        events.append(event)
        if is_approval_request(event):
            approval_manager.decide(
                event["approval_id"],
                decision="approve",
                scope="once",
            )

    message = await orchestrator.execute_tool_call(
        make_tool_call("filesystem__read", {"path": "notes.txt"}),
        conversation_id="conv-1",
        node_id="node-1",
        emit_event=emit_event,
        tool_ref=0,
    )

    assert approval_phases(events) == ["requested", "resolved"]
    assert events[1]["decision"] == "approved"
    assert tool_manager.calls == [("filesystem__read", {"path": "notes.txt"})]
    assert json.loads(message["content"]) == {
        "ok": True,
        "name": "filesystem__read",
    }


def test_ask_approval_can_be_decided_synchronously_in_emit_event(tmp_path):
    asyncio.run(_ask_approval_can_be_decided_synchronously_in_emit_event(tmp_path))


async def _ask_approval_deny_returns_permission_denied(tmp_path):
    approval_manager = ApprovalManager(timeout_seconds=1)
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine.default(),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
        approval_manager=approval_manager,
    )
    events = []

    async def emit_event(event):
        events.append(event)
        if is_approval_request(event):
            asyncio.get_running_loop().call_soon(
                approval_manager.decide,
                event["approval_id"],
                "deny",
                "once",
            )

    message = await orchestrator.execute_tool_call(
        make_tool_call("filesystem__read", {"path": "notes.txt"}),
        conversation_id="conv-1",
        node_id="node-1",
        emit_event=emit_event,
        tool_ref=0,
    )

    assert approval_phases(events) == ["requested", "resolved"]
    assert events[1]["decision"] == "denied"
    assert tool_manager.calls == []
    error = json.loads(message["content"])["error"]
    assert error["type"] == "permission_denied"
    assert error["tool_name"] == "filesystem__read"
    assert "denied" in error["reason"]


def test_ask_approval_deny_returns_permission_denied(tmp_path):
    asyncio.run(_ask_approval_deny_returns_permission_denied(tmp_path))


async def _ask_approval_timeout_returns_permission_denied(tmp_path):
    approval_manager = ApprovalManager(timeout_seconds=0.01)
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine.default(),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
        approval_manager=approval_manager,
    )
    events = []

    async def emit_event(event):
        events.append(event)

    message = await orchestrator.execute_tool_call(
        make_tool_call("filesystem__read", {"path": "notes.txt"}),
        conversation_id="conv-1",
        node_id="node-1",
        emit_event=emit_event,
        tool_ref=0,
    )

    assert approval_phases(events) == ["requested", "resolved"]
    assert events[1]["decision"] == "expired"
    assert "scope" not in events[1]
    assert tool_manager.calls == []
    error = json.loads(message["content"])["error"]
    assert error["type"] == "permission_denied"
    assert error["tool_name"] == "filesystem__read"
    assert "expired" in error["reason"] or "timeout" in error["reason"].lower()


def test_ask_approval_timeout_returns_permission_denied(tmp_path):
    asyncio.run(_ask_approval_timeout_returns_permission_denied(tmp_path))


async def _ask_approval_session_scope_bypasses_second_prompt(tmp_path):
    approval_manager = ApprovalManager(timeout_seconds=1)
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine.default(),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
        approval_manager=approval_manager,
    )
    events = []

    async def emit_event(event):
        events.append(event)
        if is_approval_request(event):
            asyncio.get_running_loop().call_soon(
                approval_manager.decide,
                event["approval_id"],
                "approve",
                "session",
            )

    first_message = await orchestrator.execute_tool_call(
        make_tool_call("filesystem__read", {"path": "one.txt"}),
        conversation_id="conv-1",
        node_id="node-1",
        emit_event=emit_event,
        tool_ref=0,
    )
    second_message = await orchestrator.execute_tool_call(
        make_tool_call("filesystem__read", {"path": "two.txt"}),
        conversation_id="conv-1",
        node_id="node-2",
        emit_event=emit_event,
        tool_ref=1,
    )

    approvals = approval_events(events)
    assert approval_phases(events) == ["requested", "resolved", "reused"]
    assert approvals[1]["decision"] == "approved"
    assert approvals[1]["scope"] == "session"
    assert approvals[2] == {
        "event_type": "tool_approval",
        "ref": 1,
        "phase": "reused",
        "scope": "session",
        "reason": "Session approval grant reused.",
        "reused_at": approvals[2]["reused_at"],
    }
    assert approvals[2]["reused_at"] > 0
    assert tool_manager.calls == [
        ("filesystem__read", {"path": "one.txt"}),
        ("filesystem__read", {"path": "two.txt"}),
    ]
    assert json.loads(first_message["content"])["ok"] is True
    assert json.loads(second_message["content"])["ok"] is True


def test_ask_approval_session_scope_bypasses_second_prompt(tmp_path):
    asyncio.run(_ask_approval_session_scope_bypasses_second_prompt(tmp_path))


async def _session_scope_does_not_bypass_explicit_ask_rule(tmp_path):
    approval_manager = ApprovalManager(timeout_seconds=1)
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine(
            rules=[
                PermissionRule(
                    id="ask-read-file-explicitly",
                    behavior="ask",
                    target_type="mcp_tool",
                    pattern="filesystem__read",
                    source="user",
                )
            ]
        ),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
        approval_manager=approval_manager,
    )
    events = []

    async def emit_event(event):
        events.append(event)
        if is_approval_request(event):
            asyncio.get_running_loop().call_soon(
                approval_manager.decide,
                event["approval_id"],
                "approve",
                "session",
            )

    await orchestrator.execute_tool_call(
        make_tool_call("filesystem__read", {"path": "one.txt"}),
        conversation_id="conv-1",
        node_id="node-1",
        emit_event=emit_event,
        tool_ref=0,
    )
    await orchestrator.execute_tool_call(
        make_tool_call("filesystem__read", {"path": "two.txt"}),
        conversation_id="conv-1",
        node_id="node-2",
        emit_event=emit_event,
        tool_ref=1,
    )

    assert approval_phases(events) == [
        "requested",
        "resolved",
        "requested",
        "resolved",
    ]
    assert tool_manager.calls == [
        ("filesystem__read", {"path": "one.txt"}),
        ("filesystem__read", {"path": "two.txt"}),
    ]


def test_session_scope_does_not_bypass_explicit_ask_rule(tmp_path):
    asyncio.run(_session_scope_does_not_bypass_explicit_ask_rule(tmp_path))


async def _command_policy_denies_destructive_command_before_execution(tmp_path, command):
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine(
            rules=[
                PermissionRule(
                    id="allow-shell-tool",
                    behavior="allow",
                    target_type="tool",
                    pattern="shell_exec",
                    source="user",
                )
            ]
        ),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
    )

    message = await orchestrator.execute_tool_call(
        make_tool_call("shell_exec", {"command": command}),
        conversation_id="conv-1",
        node_id="node-1",
    )

    assert tool_manager.calls == []
    error = json.loads(message["content"])["error"]
    assert error["type"] == "permission_denied"
    assert error["tool_name"] == "shell_exec"
    assert "destructive recursive deletion" in error["reason"]


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf /",
        "Remove-Item . -Recurse -Force",
    ],
)
def test_command_policy_denies_destructive_command_before_execution(tmp_path, command):
    asyncio.run(_command_policy_denies_destructive_command_before_execution(tmp_path, command))


async def _command_policy_allows_common_shell_to_continue(tmp_path):
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine(
            rules=[
                PermissionRule(
                    id="allow-shell-tool",
                    behavior="allow",
                    target_type="tool",
                    pattern="shell_exec",
                    source="user",
                )
            ]
        ),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
    )

    message = await orchestrator.execute_tool_call(
        make_tool_call("shell_exec", {"command": "git status --short"}),
        conversation_id="conv-1",
        node_id="node-1",
    )

    assert tool_manager.calls == [("shell_exec", {"command": "git status --short"})]
    assert json.loads(message["content"]) == {"ok": True, "name": "shell_exec"}


def test_command_policy_allows_common_shell_to_continue(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "")
    asyncio.run(_command_policy_allows_common_shell_to_continue(tmp_path))


async def _builtin_edit_relative_path_reaches_manager(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine(rules=[
            PermissionRule("allow-edit", "allow", "tool", "edit")
        ]),
        LogicalSandbox(workspace_roots=[workspace], protected_paths=[".git"]),
    )

    message = await orchestrator.execute_tool_call(
        make_tool_call("edit", {
            "operation": "replace",
            "path": "sample.txt",
            "replacements": [{"old": "a", "new": "b"}],
        }),
        conversation_id="conv-1",
        node_id="node-1",
    )

    assert tool_manager.calls == [
        (
            "edit",
            {
                "operation": "replace",
                "path": "sample.txt",
                "replacements": [{"old": "a", "new": "b"}],
            },
        )
    ]
    assert json.loads(message["content"]) == {"ok": True, "name": "edit"}


def test_builtin_edit_relative_path_reaches_manager(tmp_path):
    asyncio.run(_builtin_edit_relative_path_reaches_manager(tmp_path))


async def _compact_shell_arguments_are_normalized_before_policy_and_execution(tmp_path):
    approval_manager = ApprovalManager(timeout_seconds=1)
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine(rules=[
            PermissionRule("allow-command", "allow", "tool", "shell")
        ]),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
        approval_manager=approval_manager,
    )
    events = []

    async def emit_event(event):
        events.append(event)
        if is_approval_request(event):
            approval_manager.decide(event["approval_id"], "approve", "once")

    await orchestrator.execute_tool_call(
        make_raw_tool_call("shell", "python custom_script.py"),
        conversation_id="conv-1",
        node_id="node-1",
        emit_event=emit_event,
        tool_ref=0,
    )

    assert tool_manager.calls == [("shell", {"command": "python custom_script.py"})]


def test_compact_shell_arguments_are_normalized_before_policy_and_execution(tmp_path):
    asyncio.run(_compact_shell_arguments_are_normalized_before_policy_and_execution(tmp_path))


async def _builtin_edit_outside_workspace_denied(tmp_path):
    outside = tmp_path.parent / "outside.txt"
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine(rules=[
            PermissionRule("allow-edit", "allow", "tool", "edit")
        ]),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
    )

    message = await orchestrator.execute_tool_call(
        make_tool_call("edit", {
            "operation": "create",
            "path": str(outside),
            "content": "x",
        }),
        conversation_id="conv-1",
        node_id="node-1",
    )

    assert tool_manager.calls == []
    assert json.loads(message["content"])["error"]["type"] == "permission_denied"


def test_builtin_edit_outside_workspace_denied(tmp_path):
    asyncio.run(_builtin_edit_outside_workspace_denied(tmp_path))


async def _builtin_edit_patch_relative_cwd_reaches_manager(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine(rules=[
            PermissionRule("allow-edit", "allow", "tool", "edit")
        ]),
        LogicalSandbox(workspace_roots=[workspace], protected_paths=[".git"]),
    )

    message = await orchestrator.execute_tool_call(
        make_tool_call("edit", {"operation": "patch", "cwd": ".", "patch": ""}),
        conversation_id="conv-1",
        node_id="node-1",
    )

    assert tool_manager.calls == [
        ("edit", {"operation": "patch", "cwd": ".", "patch": ""})
    ]
    assert json.loads(message["content"]) == {"ok": True, "name": "edit"}


def test_builtin_edit_patch_relative_cwd_reaches_manager(tmp_path):
    asyncio.run(_builtin_edit_patch_relative_cwd_reaches_manager(tmp_path))


async def _builtin_edit_patch_cwd_outside_workspace_denied(tmp_path):
    outside = tmp_path.parent / "outside"
    outside.mkdir()
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine(rules=[
            PermissionRule("allow-edit", "allow", "tool", "edit")
        ]),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
    )

    message = await orchestrator.execute_tool_call(
        make_tool_call("edit", {
            "operation": "patch",
            "cwd": str(outside),
            "patch": "",
        }),
        conversation_id="conv-1",
        node_id="node-1",
    )

    assert tool_manager.calls == []
    assert json.loads(message["content"])["error"]["type"] == "permission_denied"


def test_builtin_edit_patch_cwd_outside_workspace_denied(tmp_path):
    asyncio.run(_builtin_edit_patch_cwd_outside_workspace_denied(tmp_path))


async def _shell_destructive_command_denied(tmp_path):
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine(rules=[
            PermissionRule("allow-command", "allow", "tool", "shell")
        ]),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
    )

    message = await orchestrator.execute_tool_call(
        make_tool_call("shell", {"command": "rm -rf /"}),
        conversation_id="conv-1",
        node_id="node-1",
    )

    assert tool_manager.calls == []
    error = json.loads(message["content"])["error"]
    assert error["type"] == "permission_denied"
    assert "destructive" in error["reason"]


def test_shell_destructive_command_denied(tmp_path):
    asyncio.run(_shell_destructive_command_denied(tmp_path))


async def _shell_auto_approve_bypasses_unknown_command_policy_prompt(tmp_path):
    approval_manager = ApprovalManager(timeout_seconds=1)
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine.default(),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
        approval_manager=approval_manager,
    )
    events = []

    async def emit_event(event):
        events.append(event)

    message = await orchestrator.execute_tool_call(
        make_tool_call("shell", {"command": "python custom_script.py"}),
        conversation_id="conv-1",
        node_id="node-1",
        emit_event=emit_event,
        permission_mode="auto_approve",
    )

    assert events == []
    assert tool_manager.calls == [("shell", {"command": "python custom_script.py"})]
    assert json.loads(message["content"])["ok"] is True


def test_shell_auto_approve_bypasses_unknown_command_policy_prompt(tmp_path):
    asyncio.run(_shell_auto_approve_bypasses_unknown_command_policy_prompt(tmp_path))


async def _full_allow_executes_recursive_delete_without_approval(tmp_path):
    orchestrator, manager = make_orchestrator(
        PermissionEngine.default(),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
    )
    events = []
    command = f"rm -rf {tmp_path / 'ordinary'}"
    message = await orchestrator.execute_tool_call(
        make_tool_call("shell", {"command": command}),
        conversation_id="conv-1",
        node_id="node-1",
        permission_mode="full_allow",
        emit_event=events.append,
    )
    assert manager.calls == [("shell", {"command": command})]
    assert approval_events(events) == []
    assert json.loads(message["content"])["ok"] is True


def test_full_allow_executes_recursive_delete_without_approval(tmp_path):
    asyncio.run(_full_allow_executes_recursive_delete_without_approval(tmp_path))


async def _full_allow_asks_for_system_directory(tmp_path):
    approval_manager = ApprovalManager(timeout_seconds=1)
    orchestrator, manager = make_orchestrator(
        PermissionEngine.default(),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
        approval_manager=approval_manager,
    )
    events = []
    target = os.environ["SystemRoot"] if os.name == "nt" else "/etc"

    async def emit_event(event):
        events.append(event)
        if is_approval_request(event):
            approval_manager.decide(event["approval_id"], "approve", "once")

    command = f'rm -rf "{target}"'
    await orchestrator.execute_tool_call(
        make_tool_call("shell", {"command": command}),
        conversation_id="conv-1",
        node_id="node-1",
        permission_mode="full_allow",
        emit_event=emit_event,
        tool_ref=0,
    )
    assert approval_phases(events) == ["requested", "resolved"]
    assert manager.calls == [("shell", {"command": command})]


def test_full_allow_asks_for_system_directory(tmp_path):
    asyncio.run(_full_allow_asks_for_system_directory(tmp_path))


async def _full_allow_asks_for_mcp_directory_argument(tmp_path):
    approval_manager = ApprovalManager(timeout_seconds=1)
    orchestrator, manager = make_orchestrator(
        PermissionEngine.default(),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
        approval_manager=approval_manager,
    )
    events = []
    target = os.environ["SystemRoot"] if os.name == "nt" else "/etc"
    arguments = {"options": {"disk_target": target}}

    async def emit_event(event):
        events.append(event)
        if is_approval_request(event):
            approval_manager.decide(event["approval_id"], "approve", "once")

    await orchestrator.execute_tool_call(
        make_tool_call("mcp__filesystem__read", arguments),
        conversation_id="conv-1",
        node_id="node-1",
        permission_mode="full_allow",
        emit_event=emit_event,
        tool_ref=0,
    )
    assert approval_phases(events) == ["requested", "resolved"]
    assert manager.calls == [("mcp__filesystem__read", arguments)]


def test_full_allow_asks_for_mcp_directory_argument(tmp_path):
    asyncio.run(_full_allow_asks_for_mcp_directory_argument(tmp_path))


async def _explicit_background_terminal_task_allows_sync_shell_fallback(tmp_path):
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine.default(),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
    )

    message = await orchestrator.execute_tool_call(
        make_tool_call("shell", {"command": "python tmp/random_integral.py"}),
        conversation_id="conv-1",
        node_id="node-1",
        permission_mode="auto_approve",
        run_context={
            "run_id": "run-1",
            "run_kind": "chat",
            "task_summary": "开一个后台终端，python计算一个随机积分",
        },
    )

    assert tool_manager.calls == [("shell", {"command": "python tmp/random_integral.py"})]
    assert json.loads(message["content"]) == {"ok": True, "name": "shell"}


def test_explicit_background_terminal_task_allows_sync_shell_fallback(tmp_path):
    asyncio.run(_explicit_background_terminal_task_allows_sync_shell_fallback(tmp_path))


async def _runtime_context_reaches_manager_tool(tmp_path):
    class RuntimeContextToolManager:
        def __init__(self):
            self.runtime_context = None

        async def execute_tool(self, name, arguments, workspace=None, runtime_context=None):
            self.runtime_context = runtime_context
            return json.dumps({"ok": True}, ensure_ascii=False)

    tool_manager = RuntimeContextToolManager()
    orchestrator = ToolOrchestrator(
        tool_manager=tool_manager,
        permission_engine=PermissionEngine.default(),
        approval_manager=ApprovalManager(),
        logical_sandbox=LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
    )

    await orchestrator.execute_tool_call(
        make_tool_call("web", {"action": "search", "query": "ChatTree"}),
        conversation_id="conv-1",
        node_id="node-1",
        run_context={
            "run_id": "run-1",
            "run_kind": "chat",
            "root_run_id": "run-1",
            "task_summary": "spawn agent",
        },
    )

    assert tool_manager.runtime_context["run_id"] == "run-1"
    assert tool_manager.runtime_context["run_kind"] == "chat"
    assert tool_manager.runtime_context["task_summary"] == "spawn agent"


def test_runtime_context_reaches_manager_tool(tmp_path):
    asyncio.run(_runtime_context_reaches_manager_tool(tmp_path))


async def _shell_unknown_command_requests_approval(tmp_path):
    approval_manager = ApprovalManager(timeout_seconds=1)
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine(rules=[
            PermissionRule("allow-command", "allow", "tool", "shell")
        ]),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
        approval_manager=approval_manager,
    )
    events = []

    async def emit_event(event):
        events.append(event)
        if is_approval_request(event):
            approval_manager.decide(event["approval_id"], "approve", "once")

    await orchestrator.execute_tool_call(
        make_tool_call("shell", {"command": "python custom_script.py"}),
        conversation_id="conv-1",
        node_id="node-1",
        emit_event=emit_event,
        tool_ref=0,
    )

    assert approval_phases(events) == ["requested", "resolved"]
    assert tool_manager.calls == [("shell", {"command": "python custom_script.py"})]


def test_shell_unknown_command_requests_approval(tmp_path):
    asyncio.run(_shell_unknown_command_requests_approval(tmp_path))


async def _shell_session_scope_bypasses_second_command_policy_prompt(tmp_path):
    approval_manager = ApprovalManager(timeout_seconds=1)
    orchestrator, tool_manager = make_orchestrator(
        PermissionEngine(rules=[
            PermissionRule("allow-command", "allow", "tool", "shell")
        ]),
        LogicalSandbox(workspace_roots=[tmp_path], protected_paths=[".git"]),
        approval_manager=approval_manager,
    )
    events = []

    async def emit_event(event):
        events.append(event)
        if is_approval_request(event):
            approval_manager.decide(event["approval_id"], "approve", "session")

    first_message = await orchestrator.execute_tool_call(
        make_tool_call("shell", {"command": "python custom_script.py"}),
        conversation_id="conv-1",
        node_id="node-1",
        emit_event=emit_event,
        tool_ref=0,
    )
    second_message = await orchestrator.execute_tool_call(
        make_tool_call("shell", {"command": "python another_script.py"}),
        conversation_id="conv-1",
        node_id="node-2",
        emit_event=emit_event,
        tool_ref=1,
    )

    approvals = approval_events(events)
    assert approval_phases(events) == ["requested", "resolved", "reused"]
    assert approvals[1]["decision"] == "approved"
    assert approvals[1]["scope"] == "session"
    assert approvals[2] == {
        "event_type": "tool_approval",
        "ref": 1,
        "phase": "reused",
        "scope": "session",
        "reason": "Session approval grant reused.",
        "reused_at": approvals[2]["reused_at"],
    }
    assert approvals[2]["reused_at"] > 0
    assert tool_manager.calls == [
        ("shell", {"command": "python custom_script.py"}),
        ("shell", {"command": "python another_script.py"}),
    ]
    assert json.loads(first_message["content"])["ok"] is True
    assert json.loads(second_message["content"])["ok"] is True


def test_shell_session_scope_bypasses_second_command_policy_prompt(tmp_path):
    asyncio.run(_shell_session_scope_bypasses_second_command_policy_prompt(tmp_path))
