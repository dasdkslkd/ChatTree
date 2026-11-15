"""Mock 上游场景定义：用户消息关键字触发固定输出段序列（无状态、确定性）。

输出段类型与 OpenAI Chat Completions SSE 的 delta 字段一一对应：
- Reasoning   -> delta.reasoning_content
- Content     -> delta.content
- ToolCall    -> delta.tool_calls（参数可拆成多段增量）
- Finish      -> finish_reason
- Fail        -> HTTP 错误注入
- Delay       -> 段间延迟（测超时）
- Abort       -> 流中段（不发 [DONE]）
- Malformed   -> 注入畸形 SSE 行（测解析容错）
- VerifyToolResult -> 断言上一轮 tool 消息内容包含指定子串
- VerifyContext -> 校验实际上送的上下文或原生推理字段，缺失时返回 400
"""

from __future__ import annotations

import json
import sys
import base64
from io import BytesIO
from PIL import Image
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .workflows import MOCK_WORKFLOW_SCRIPTS

# ── 输出段类型 ──────────────────────────────────────────────────────────

@dataclass
class Reasoning:
    text: str


@dataclass
class Content:
    text: str


@dataclass
class ToolCall:
    name: str
    arguments: str = "{}"
    split_args: bool = True


@dataclass
class VerifyToolResult:
    contains: str


@dataclass
class VerifyContext:
    role: str
    contains: str
    field: str = "content"
    present: bool = True


@dataclass
class VerifyImages:
    count: int = 1
    from_tools: bool = False


@dataclass
class Finish:
    reason: str = "stop"
    prompt_tokens: int = 10
    completion_tokens: int = 5


@dataclass
class Fail:
    status: int = 500
    body: str = "{}"


@dataclass
class Delay:
    # seconds 可为占位符（如 "{sleep}"），materialize 时替换为参数值。
    seconds: Union[float, str] = 0.0


@dataclass
class Abort:
    pass


@dataclass
class Malformed:
    line: str = "data: {not-json"


def _powershell_shell_call(command: str) -> ToolCall:
    """Build a deterministic shell call for the development PowerShell profile."""
    return ToolCall("shell", json.dumps({"command": command}))


def _workflow_call(name: str) -> ToolCall:
    return ToolCall("agent", json.dumps({
        "action": "workflow",
        "script": MOCK_WORKFLOW_SCRIPTS[name],
    }))


# ── 内置场景 ────────────────────────────────────────────────────────────
# 每个场景是 {轮次: [输出段]}；轮次 = 当前用户消息后的 assistant 工具调用批次数（0 起始）。

SCENARIOS: Dict[str, Dict[int, List[Any]]] = {
    "test_supervision": {
        0: [VerifyContext("system", "实验模式监督者"),
            ToolCall("create_task", json.dumps({"title": "监督执行验收", "steps": [
                {"stage": "实施", "title": "写入验收文件", "detail": "创建 supervision-result.txt 并写入约定内容"},
                {"stage": "验收", "title": "回读文件内容", "detail": "回读文件并核对内容，然后提交目标完成"},
            ]}, ensure_ascii=False)), Finish("tool_calls")],
        1: [VerifyContext("system", "Current task position: step 1"),
            ToolCall("supervise", '{"action":"set_goal","objective":"test_supervision_executor"}'), Finish("tool_calls")],
        2: [VerifyToolResult("goal_id"), Content("已将阶段计划和可验收目标交给主对话，执行完成后自动复核。"), Finish()],
    },
    "test_supervision_executor": {
        0: [VerifyContext("system", "Experimental executor role"), Delay(1),
            ToolCall("edit", '{"operation":"create","path":"supervision-result.txt","content":"监督执行验收产物\\n"}'), Finish("tool_calls")],
        1: [VerifyToolResult("supervision-result.txt"), ToolCall("read", '{"path":"supervision-result.txt"}'), Finish("tool_calls")],
        2: [VerifyToolResult("监督执行验收产物"), ToolCall("update_goal", '{"status":"complete"}'), Finish("tool_calls")],
        3: [Content("已写入并回读文件，步骤状态交由监督者核验更新。"), Finish()],
    },
    "test_supervision_review": {
        0: [ToolCall("supervise", '{"action":"status"}'), Finish("tool_calls")],
        1: [VerifyToolResult("complete"), ToolCall("read_main_conversation", '{"view":"detail"}'), Finish("tool_calls")],
        2: [ToolCall("read", '{"path":"supervision-result.txt"}'), Finish("tool_calls")],
        3: [VerifyToolResult("监督执行验收产物"), ToolCall("set_task_step", '{"step":1,"status":"completed","evidence":"已核验执行者的写入记录及真实文件"}'), Finish("tool_calls")],
        4: [VerifyContext("system", "Current task position: step 2"), ToolCall("set_task_step", '{"step":2,"status":"completed","evidence":"监督者已独立回读并核对文件内容"}'), Finish("tool_calls")],
        5: [ToolCall("supervise", '{"action":"accept","goal_id":"{goal_id}","revision":{goal_revision}}'), Finish("tool_calls")],
        6: [VerifyToolResult('"supervision_accepted": true'), Content("验收通过：监督者已核验证据并更新全部步骤状态。"), Finish()],
    },
    "test_supervision_background": {
        0: [ToolCall("supervise", '{"action":"set_goal","objective":"test_supervision_background_execute"}'), Finish("tool_calls")],
        1: [Content("主对话已启动后台命令；可以暂停目标或重启后继续。"), Finish()],
    },
    "test_supervision_background_execute": {
        0: [ToolCall("shell", json.dumps({"command": f'& "{sys.executable}" -u -c "import time; print(\'监督后台进度\', flush=True); time.sleep(30)"', "background": True})), Finish("tool_calls")],
        1: [ToolCall("wait_command", '{"command_run_id":"{command_run_id}","timeout_seconds":60}'), Finish("tool_calls")],
        2: [VerifyToolResult("监督后台进度"), ToolCall("update_goal", '{"status":"complete"}'), Finish("tool_calls")],
        3: [Content("后台命令完成，目标已核验。"), Finish()],
    },
    "test1": {0: [Content("这是 test1 的固定回答。"), Finish("stop")]},
    "test_long_transcript": {
        0: [
            Reasoning("长任务：继续核对文件。"),
            *[ToolCall("read", '{"path": "hello.txt"}') for _ in range(10)],
            Finish("tool_calls"),
        ],
        1: [
            VerifyToolResult("LONG_TRANSCRIPT_SENTINEL"),
            Reasoning("工具历史已经完整保留。" * 64),
            Content("长任务流式验收完成。" * 256),
            Finish("stop"),
        ],
    },
    "test2": {
        0: [
            Reasoning("test2 思考：先分析输入，再组织回答。"),
            Content("这是 test2 的回答。"),
            Finish("stop"),
        ],
    },
    "test3": {
        0: [
            Reasoning("test3 思考：需要调用工具。"),
            ToolCall("read", '{"path": "hello.txt"}'),
            Finish("tool_calls"),
        ],
        1: [
            Delay("{pause}"),
            Content("test3 read 工具执行完成。"),
            Finish("stop"),
        ],
    },
    "test4": {
        0: [ToolCall("read", '{"path": "hello.txt"}'), Finish("tool_calls")],
        1: [
            # 默认校验 read 结果结构（path 键无论文件是否存在都返回）；
            # 需要内容级强校验时用参数 `verify=<子串>` 覆盖。
            VerifyToolResult("path"),
            Content("test4 工具结果校验通过。"),
            Finish("stop"),
        ],
    },
    "test5": {
        0: [ToolCall("read", '{"path": "hello.txt"}'), Finish("tool_calls")],
        1: [ToolCall("read", '{"path": "world.txt"}'), Finish("tool_calls")],
        2: [Content("test5 两次文件读取完成。"), Finish("stop")],
    },
    # 前端输入 test_parallel_tool_calls：同一模型轮次发出两个只读工具调用。
    # 两个 read 都是 PARALLEL_SAFE。只验证稳定的 path 返回字段，场景不依赖
    # 前端当前工作区是否预置 hello.txt/world.txt。
    "test_parallel_tool_calls": {
        0: [
            Reasoning("test_parallel_tool_calls 思考：并行读取两个文件。"),
            ToolCall("read", '{"path": "hello.txt"}'),
            ToolCall("read", '{"path": "world.txt"}'),
            Finish("tool_calls"),
        ],
        1: [
            VerifyToolResult('"path"'),
            Delay("{pause}"),
            Content("test_parallel_tool_calls 两个并行读取请求均已返回。"),
            Finish("stop"),
        ],
    },
    "test6": {
        0: [
            Fail(429, '{"error": {"message": "mock 429", "type": "rate_limit_error"}}'),
            Content("test6 重试后成功。"),
            Finish("stop"),
        ],
    },
    "test_stream_items": {
        0: [
            Reasoning("第一轮思考：并行读取两个文件。"),
            Content("\n\n"),
            Delay("{pause}"),
            ToolCall("read", '{"path": "hello.txt"}'),
            ToolCall("read", '{"path": "world.txt"}'),
            Finish("tool_calls"),
        ],
        1: [
            VerifyToolResult('"path"'),
            Reasoning("第二轮思考：继续核对文件。"),
            Content("\n\n"),
            Delay("{pause}"),
            Content("第一段。"),
            Content("\n\n"),
            Content("第二段。"),
            ToolCall("read", '{"path": "hello.txt"}'),
            Finish("tool_calls"),
        ],
        2: [
            VerifyToolResult('"path"'),
            Reasoning("末轮思考：整理核对结果。"),
            Content("流式条目验收完成。"),
            Finish("stop"),
        ],
    },
    "test_stop_reasoning": {
        0: [
            Reasoning("停止前已经收到的完整思考。"),
            Delay("{stop_window}"),
            Content("停止后不应出现的正文。"),
            Finish("stop"),
        ],
    },
    "test_stop_reasoning_answer": {
        0: [
            Reasoning("停止前已经收到的完整思考。"),
            Content("停止前已经收到的部分正文。"),
            Delay("{stop_window}"),
            Content("停止后不应出现的正文。"),
            Finish("stop"),
        ],
    },
    "test7": {
        0: [
            Delay("{stop_window}"),
            Content("test7 迟到的内容。"),
            Finish("stop"),
        ],
    },
    "test8": {
        0: [
            Content("test8 前半段。"),
            Delay("{stop_window}"),
            Content("test8 后半段。"),
            Finish("stop"),
        ],
    },
    "test9": {0: [Content("test9 不完整输出。"), Finish("length")]},
    "test10": {0: [Content("test10 部分输出。"), Abort()]},
    "test11": {0: [Malformed(), Content("test11 正常内容。"), Finish("stop")]},
    "test12": {0: [Content("test12 无 usage 输出。"), Finish("stop")]},
    "test_shell": {
        0: [
            Reasoning("test_shell 思考：需要运行一个长时间命令。"),
            # timeout 是模型尝试传入的额外参数：shell 工具 schema 无此字段，
            # 应被忽略，命令仍按后端默认 shell_initial_wait_seconds 后台化。
            ToolCall("shell", '{"command": "Start-Sleep -Seconds 5", "timeout": 1}'),
            Finish("tool_calls"),
        ],
        1: [Content("test_shell 命令执行完成。"), Finish("stop")],
    },
    "test_command_success": {
        0: [
            _powershell_shell_call("Write-Output 'MOCK_COMMAND_OK'"),
            Finish("tool_calls"),
        ],
        1: [
            VerifyToolResult("MOCK_COMMAND_OK"),
            Content("test_command_success 命令执行完成。"),
            Finish("stop"),
        ],
    },
    "test_command_quoting": {
        0: [
            _powershell_shell_call(
                "$PSVersionTable.PSVersion.ToString()\n"
                "@'\n"
                "import json, sys\n"
                "assert sys.argv[1:] == ['a\"b', \"c'd\", '$literal', 'C:\\\\目录\\\\尾\\\\', '', '空 格', '{\"key\":\"中文\"}', '弯“引号”']\n"
                "print('MOCK_PWSH_QUOTES_OK')\n"
                "print(json.dumps(sys.argv[1:], ensure_ascii=False))\n"
                f"'@ | & '{sys.executable.replace(chr(39), chr(39) * 2)}' - "
                "'a\"b' 'c''d' '$literal' 'C:\\目录\\尾\\' '' '空 格' '{\"key\":\"中文\"}' '弯“引号”'"
            ),
            Finish("tool_calls"),
        ],
        1: [
            VerifyToolResult("MOCK_PWSH_QUOTES_OK"),
            Content("test_command_quoting 已验证引号、空参数、中文和标准输入。"),
            Finish("stop"),
        ],
    },
    "test_command_invalid_quote": {
        0: [
            _powershell_shell_call("Write-Output 'UNCLOSED"),
            Finish("tool_calls"),
        ],
        1: [
            VerifyToolResult("UNCLOSED"),
            VerifyToolResult("failed"),
            Content("test_command_invalid_quote 已收到语法错误。"),
            Finish("stop"),
        ],
    },
    "test_command_nonzero": {
        0: [
            _powershell_shell_call("Write-Error 'MOCK_COMMAND_NONZERO'; exit 7"),
            Finish("tool_calls"),
        ],
        1: [
            VerifyToolResult("MOCK_COMMAND_NONZERO"),
            Content("test_command_nonzero 已收到非零退出结果。"),
            Finish("stop"),
        ],
    },
    # 前端输入 test_command_wait_10：真实 command run 等待十秒后，模型通过
    # wait_command 读取终态输出，再结束主对话。
    "test_command_wait_10": {
        0: [
            _powershell_shell_call(
                "Start-Sleep -Seconds 10; Write-Output 'MOCK_COMMAND_WAIT_10'"
            ),
            Finish("tool_calls"),
        ],
        1: [
            ToolCall("wait_command", '{"command_run_id": "{command_run_id}"}'),
            Finish("tool_calls"),
        ],
        2: [
            VerifyToolResult("MOCK_COMMAND_WAIT_10"),
            Content("test_command_wait_10 命令已等待并完成。"),
            Finish("stop"),
        ],
    },
    # Workflow 与 subagent 一样由前端单行关键词触发。workflow 自身继续通过
    # 已有 agent 工具、WorkflowManager 与 runtime bridge 异步运行。
    "test_workflow_success": {
        0: [_workflow_call("success"), Finish("tool_calls")],
        1: [
            VerifyToolResult('"run_id"'),
            Content("test_workflow_success 已启动 workflow。"),
            Delay(5.0),
            Finish("stop"),
        ],
    },
    "test_workflow_provider_failure": {
        0: [_workflow_call("provider_failure"), Finish("tool_calls")],
        1: [
            VerifyToolResult('"run_id"'),
            Content("test_workflow_provider_failure 已启动 workflow。"),
            Finish("stop"),
        ],
    },
    "test_workflow_cancel": {
        0: [_workflow_call("cancel"), Finish("tool_calls")],
        1: [
            VerifyToolResult('"run_id"'),
            Content("test_workflow_cancel 已启动 workflow；可在运行栏停止。"),
            Finish("stop"),
        ],
    },
    # 测 command 推后台时间：sleep 秒数由参数 `sleep=<秒>` 控制（默认 30）。
    # round 0 发长命令触发自动后台化；round 1 用返回的 command_run_id 调 wait_command 收结果。
    "test_command_background": {
        0: [
            Reasoning("test_command_background 思考：运行长时间命令以触发自动后台化。"),
            ToolCall(
                "shell",
                '{"command": "Start-Sleep -Seconds {sleep}", "timeout": 1}',
            ),
            Finish("tool_calls"),
        ],
        1: [
            ToolCall("wait_command", '{"command_run_id": "{command_run_id}"}'),
            Finish("tool_calls"),
        ],
        2: [Content("test_command_background 命令已后台化并等待完成。"), Finish("stop")],
    },
    # 测 wait agent 等待时间：wait 秒数由参数 `wait=<秒>` 控制（默认 30）。
    # round 0 spawn 一个 subagent；round 1 用返回的 run_id 调 wait_agent 收结果。
    # subagent 的 prompt 是另一个 mock 可解析的关键字 `test_sleep sleep=<秒>`，
    # 使 subagent 通过 mock 运行指定时长，从而测量 wait_agent 的等待行为。
    "test_wait_agent": {
        0: [
            Reasoning("test_wait_agent 思考：spawn 一个 subagent 并等待其完成。"),
            ToolCall(
                "agent",
                '{"action": "spawn", "agent_name": "explorer", "task": "test_sleep sleep={sleep}"}',
            ),
            Finish("tool_calls"),
        ],
        1: [
            ToolCall("agent", '{"action": "wait", "run_ids": ["{run_id}"], "timeout_seconds": {wait}}'),
            Finish("tool_calls"),
        ],
        2: [Content("test_wait_agent 已完成等待。"), Finish("stop")],
    },
    # 供 subagent 使用的等待场景：收到 `test_sleep sleep=<秒>` 时先等待指定时长再回复，
    # 使 subagent 运行持续约 sleep 秒，用于测量 wait_agent 等待时间。
    "test_sleep": {
        0: [
            Reasoning("test_sleep 思考：等待指定时长后回复。"),
            Delay("{sleep}"),
            Content("test_sleep 等待完成。"),
            Finish("stop"),
        ],
    },
    # subagent timeline：占位延迟提供稳定的工具前/最终回答前暂停点。
    "test_child_timeline": {
        0: [
            Reasoning("test_child_timeline 思考：先读取 hello.txt。"),
            Delay("{pause_before_tool}"),
            ToolCall("read", '{"path": "hello.txt"}'),
            Finish("tool_calls"),
        ],
        1: [
            VerifyToolResult("MOCK_FILE_SENTINEL_HELLO"),
            Reasoning("test_child_timeline 思考：已验证工具结果。"),
            Delay("{pause_before_final}"),
            Content("test_child_timeline 已验证工具结果并完成。"),
            Finish("stop"),
        ],
    },
    "test_long_reasoning": {
        0: [
            Reasoning("R" * 65536),
            Delay("{pause}"),
            Content("test_long_reasoning complete."),
            Finish("stop"),
        ],
    },
    "test_long_content": {
        0: [
            Content("长" * 32768),
            Delay("{pause}"),
            Finish("stop"),
        ],
    },
    "test_approval_side_effect": {
        0: [
            _powershell_shell_call(
                "Add-Content -LiteralPath 'approval-marker.txt' -Value 'MOCK_APPROVAL_EFFECT'"
            ),
            Finish("tool_calls"),
        ],
        1: [Content("test_approval_side_effect 已处理工具结果。"), Finish("stop")],
    },
    "test_command_stream": {
        0: [
            _powershell_shell_call(
                "1..3 | ForEach-Object { Write-Output \"MOCK_STREAM_$_\"; Start-Sleep -Milliseconds 100 }"
            ),
            Finish("tool_calls"),
        ],
        1: [
            VerifyToolResult("MOCK_STREAM_3"),
            Content("test_command_stream 持续输出完成。"),
            Finish("stop"),
        ],
    },
    # 回显收到的系统提示词与全部上下文：内容由 server 端用实际请求 messages 填充。
    "test_echo_context": {
        0: [Content(""), Finish("stop")],
    },
    # 用供应商的 usage 触发真实自动压缩，不直接操作 ChatTree 节点或用量。
    "test_auto_compact": {
        0: [Content("MOCK_COMPACT_ORIGINAL：需要在压缩后保留的任务结论。"),
            Finish(prompt_tokens=179_999, completion_tokens=1)],
    },
    # 压缩和斜杠命令的提示词不是关键词；用现有 config.script 选择校验场景。
    "test_compact_summary": {
        0: [
            VerifyContext("assistant", "MOCK_COMPACT_ORIGINAL"),
            Content("<analysis>仅用于生成摘要的草稿。</analysis>\n"
                    "<summary>MOCK_COMPACT_MEMORY：压缩后仍须保留的任务结论。</summary>"),
            Finish(prompt_tokens=32, completion_tokens=10),
        ],
    },
    "test_after_compact": {
        0: [VerifyContext("user", "MOCK_COMPACT_MEMORY"),
            Content("已从实际请求中读取压缩摘要。"), Finish()],
    },
    # 阶段由实际请求中的摘要决定；压缩不执行、漏工具结果或旧上下文残留均拒绝。
    "test_compact_loop": {
        0: [
            VerifyContext("assistant", "MOCK_LOOP_ORIGINAL_1", present=False),
            Content("MOCK_LOOP_ORIGINAL_1：先并行读取两份测试文件。"),
            ToolCall("read", '{"path": "compact-loop-first.txt"}'),
            ToolCall("read", '{"path": "compact-loop-second.txt"}'),
            Finish("tool_calls", prompt_tokens=179_999, completion_tokens=1),
        ],
        1: [
            VerifyContext("assistant", "MOCK_LOOP_ORIGINAL_1"),
            VerifyToolResult("MOCK_LOOP_FILE_FIRST"),
            VerifyToolResult("MOCK_LOOP_FILE_SECOND"),
            Content("<summary>MOCK_COMPACT_LOOP_MEMORY_1：两份文件已读完，继续第二轮。</summary>"),
            Finish(prompt_tokens=32, completion_tokens=10),
        ],
        2: [
            VerifyContext("user", "MOCK_COMPACT_LOOP_MEMORY_1"),
            VerifyContext("assistant", "MOCK_LOOP_ORIGINAL_1", present=False),
            VerifyContext("tool", "", present=False),
            Content("MOCK_LOOP_ORIGINAL_2：第一次压缩已生效，再次读取第二份文件。"),
            ToolCall("read", '{"path": "compact-loop-second.txt"}'),
            Finish("tool_calls", prompt_tokens=179_999, completion_tokens=1),
        ],
        3: [
            VerifyContext("user", "MOCK_COMPACT_LOOP_MEMORY_1"),
            VerifyContext("assistant", "MOCK_LOOP_ORIGINAL_2"),
            VerifyContext("assistant", "MOCK_LOOP_ORIGINAL_1", present=False),
            VerifyToolResult("MOCK_LOOP_FILE_SECOND"),
            Content("<summary>MOCK_COMPACT_LOOP_MEMORY_2：第二轮文件已读完，直接给出最终结果。</summary>"),
            Finish(prompt_tokens=32, completion_tokens=10),
        ],
        4: [
            VerifyContext("user", "MOCK_COMPACT_LOOP_MEMORY_2"),
            VerifyContext("user", "MOCK_COMPACT_LOOP_MEMORY_1", present=False),
            VerifyContext("assistant", "MOCK_LOOP_ORIGINAL_2", present=False),
            VerifyContext("tool", "", present=False),
            Content("同一运行内两次压缩完成，已读取最新摘要。"),
            Finish(),
        ],
    },
    "test_retry_same_run": {
        0: [Reasoning("已完成第一轮思考。"),
            ToolCall("read", '{"path": "hello.txt"}'), Finish("tool_calls")],
        1: [VerifyToolResult("MOCK_RETRY_FIRST_FILE"),
            Reasoning("中断的思考不应保留。"), Delay("{stop_window}"), Finish()],
        2: [VerifyToolResult("MOCK_RETRY_FIRST_FILE"),
            VerifyContext("assistant", "中断的思考不应保留。", present=False),
            VerifyContext("user", "Continue from where you left off.", present=False),
            Reasoning("重试后完整的第二轮思考。"),
            ToolCall("read", '{"path": "retry.txt"}'), Finish("tool_calls")],
        3: [VerifyToolResult("MOCK_RETRY_SECOND_FILE"),
            Content("同一运行重试完成。"), Finish()],
    },
    # 使用内置的 Kimi 推理历史协议；工具续接与重启后的新一轮均检查原生字段。
    "test_reasoning_history": {
        0: [Reasoning("MOCK_REASONING_STEP_1"),
            ToolCall("read", '{"path": "hello.txt"}'), Finish("tool_calls")],
        1: [VerifyContext("assistant", "MOCK_REASONING_STEP_1", "reasoning_content"),
            VerifyToolResult("MOCK_FILE_SENTINEL_HELLO"),
            Reasoning("MOCK_REASONING_STEP_2"),
            Content("推理与工具结果已成功续接。"), Finish()],
    },
    "test_reasoning_replay": {
        0: [VerifyContext("assistant", "MOCK_REASONING_STEP_1", "reasoning_content"),
            VerifyContext("assistant", "MOCK_REASONING_STEP_2", "reasoning_content"),
            Content("已从实际请求中读取两轮持久化推理。"), Finish()],
    },
    "test_skill_context": {
        0: [VerifyContext("system", "MOCK_SKILL_BODY"),
            Content("已从系统上下文中读取技能正文。"), Finish()],
    },
    "test_skill_isolation": {
        0: [VerifyContext("system", "MOCK_SKILL_BODY", present=False),
            Content("当前分支未携带其他分支的技能正文。"), Finish()],
    },
    "test_review_context": {
        0: [VerifyContext("user", "Review target: MOCK_REVIEW_TARGET"),
            VerifyContext("user", "/review ", present=False),
            Content("已读取展开后的审查指令。"), Finish()],
    },
    "test_refer_context": {
        0: [VerifyContext("system", "Explicit /refer context requested by the user."),
            VerifyContext("system", "MOCK_REFER_SOURCE"),
            VerifyContext("user", "MOCK_REFER_QUESTION"),
            VerifyContext("user", "/refer node:", present=False),
            Content("已读取引用上下文和本轮问题。"), Finish()],
    },
    "test_prune_summary": {
        0: [VerifyContext("system", "structured ChatTree branch packets"),
            VerifyContext("user", "Packet bundle:"),
            Content("<summary>MOCK_PRUNE_SUMMARY：已根据各分支摘要合成结论。</summary>"),
            Finish(prompt_tokens=32, completion_tokens=10)],
    },
    "test_after_prune_summary": {
        0: [VerifyContext("user", "MOCK_PRUNE_SUMMARY"),
            VerifyContext("user", "/prune-summary", present=False),
            VerifyContext("assistant", "剪枝摘要已生成", present=False),
            Content("已使用剪枝摘要和原始分支上下文。"), Finish()],
    },
    "test_without_prune_summary": {
        0: [VerifyContext("user", "MOCK_PRUNE_SUMMARY", present=False),
            Content("当前分支未引入该摘要。"), Finish()],
    },
}

SCENARIOS.update({
    "test_read_image": {
        0: [ToolCall("read", '{"path":"vision.png"}'),
            ToolCall("read", '{"path":"hello.txt"}'), Finish("tool_calls")],
        1: [VerifyToolResult('"kind":"image"'), VerifyToolResult("MOCK_IMAGE_TEXT"),
            VerifyImages(from_tools=True), Content("图片与文字工具结果验收通过。"), Finish()],
    },
    "test_live_image": {
        0: [ToolCall("read", '{"path":"vision.png"}'), Finish("tool_calls")],
        1: [VerifyImages(from_tools=True), Delay(1), Content("活动图片验收通过。"), Finish()],
    },
    "test_image_attachment": {
        0: [VerifyImages(), Content("附件图片验收通过。"), Finish()],
    },
    "test_image_replay": {
        0: [VerifyImages(from_tools=True), Content("历史图片验收通过。"), Finish()],
    },
    "test_read_image_result": {
        0: [ToolCall("read", '{"tool_result_id":"{tool_result_id}"}'), Finish("tool_calls")],
        1: [VerifyImages(count=2, from_tools=True), Content("结果引用读图验收通过。"), Finish()],
    },
    "test_mcp_image": {
        0: [ToolCall("web_search", '{"query":"图片"}'), Finish("tool_calls")],
        1: [VerifyToolResult("MCP_IMAGE_RESULT"), VerifyImages(from_tools=True),
            Content("MCP 图片验收通过。"), Finish()],
    },
    "test_mcp_image_unsupported": {
        0: [ToolCall("web_search", '{"query":"图片"}'), Finish("tool_calls")],
        1: [VerifyToolResult("vision_unsupported"), Content("MCP 图片能力判断验收通过。"), Finish()],
    },
    "test_read_attachment_image": {
        0: [ToolCall("read", '{"attachment_id":"{attachment_id}"}'), Finish("tool_calls")],
        1: [VerifyImages(from_tools=True), Content("附件对象读取验收通过。"), Finish()],
    },
    "test_image_unsupported": {
        0: [ToolCall("read", '{"path":"vision.png"}'), Finish("tool_calls")],
        1: [VerifyToolResult("vision_unsupported"), Content("非视觉模型已明确拒绝读图。"), Finish()],
    },
})

DEFAULT_SCENARIO = "test1"


# ── 解析与轮次判定 ──────────────────────────────────────────────────────

def parse_command(content: Any) -> Tuple[str, Dict[str, Any]]:
    """解析用户消息为 (关键字, 参数)。格式：`关键字 k=v k=v ...`。"""
    text = (
        "\n".join(block["text"] for block in content if block.get("type") == "text")
        if isinstance(content, list) else str(content or "")
    ).strip()
    if not text:
        return "", {}
    if text.startswith("echo:"):
        return "echo", {"text": text[len("echo:"):].strip()}
    parts = text.split()
    params: Dict[str, Any] = {}
    for part in parts[1:]:
        key, sep, value = part.partition("=")
        if sep and key:
            params[key] = value
    return parts[0], params


def _last_user_message(messages: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for message in reversed(messages or []):
        if isinstance(message, dict) and str(message.get("role") or "") == "user":
            if isinstance(message.get("content"), list) and any(
                block.get("type") == "text" and block.get("text", "").startswith("工具调用 ")
                for block in message["content"]
            ):
                continue
            return message
    return None


def tool_round_count(messages: List[Dict[str, Any]]) -> int:
    """当前工具轮次：统计最后一条 user 消息之后的 assistant 工具调用批次。

    一条 assistant 消息中的多个 tool_calls 属于同一模型轮次；按 tool 结果条数
    计数会把并行工具调用误判为多轮。多轮对话仍会发送完整历史，因此只查看
    最后一条 user 消息之后的 assistant 工具调用消息。
    """
    last_user_index = -1
    last_user = _last_user_message(messages)
    for index, message in enumerate(messages or []):
        if message is last_user:
            last_user_index = index
    return sum(
        1
        for message in (messages or [])[last_user_index + 1:]
        if (
            isinstance(message, dict)
            and str(message.get("role") or "") == "assistant"
            and bool(message.get("tool_calls"))
        )
    )


def _last_tool_result_field(messages: List[Dict[str, Any]], field: str) -> Optional[str]:
    """从最近一条 JSON tool 结果提取指定字段（用于跨轮次传递 run_id 等）。"""
    for message in reversed(messages or []):
        if not (isinstance(message, dict) and str(message.get("role") or "") == "tool"):
            continue
        content = str(message.get("content") or "")
        try:
            parsed = json.loads(content)
            value = parsed
            for key in field.split("."):
                value = value.get(key) if isinstance(value, dict) else value[int(key)] if isinstance(value, list) and key.isdigit() and int(key) < len(value) else None
            if value is not None:
                return str(value)
        except json.JSONDecodeError:
            continue
    return None


def _render_tool_call(tool_call: ToolCall, params: Dict[str, Any], messages: List[Dict[str, Any]]) -> ToolCall:
    """替换 ToolCall 参数中的占位符：{sleep}/{wait} 取参数，{run_id}/{command_run_id} 取上一轮工具结果。"""
    args = tool_call.arguments
    command_run_id = _last_tool_result_field(messages, "command_run_id") or ""
    replacements = {
        "{sleep}": str(params.get("sleep", "30")),
        "{wait}": str(params.get("wait", "30")),
        "{run_id}": _last_tool_result_field(messages, "run_id") or "",
        "{command_run_id}": command_run_id,
        "{tool_result_id}": str(params.get("tool_result_id", "")),
        "{attachment_id}": str(params.get("attachment_id", "")),
        "{goal_id}": _last_tool_result_field(messages, "goal.goal_id") or "",
        "{goal_revision}": _last_tool_result_field(messages, "goal.revision") or "0",
        "{executor_run_id}": _last_tool_result_field(messages, "active_runs.0.run_id") or "",
    }
    for placeholder, value in replacements.items():
        args = args.replace(placeholder, value)
    return ToolCall(tool_call.name, args, tool_call.split_args)


def _materialize_segments(
    segments: List[Any],
    params: Dict[str, Any],
    messages: List[Dict[str, Any]],
) -> List[Any]:
    """复制段序列并替换占位符（ToolCall 参数、Delay 秒数），避免污染共享的 SCENARIOS 定义。"""
    out: List[Any] = []
    for segment in segments:
        if isinstance(segment, ToolCall):
            out.append(_render_tool_call(segment, params, messages))
        elif isinstance(segment, Delay) and isinstance(segment.seconds, str):
            placeholder = segment.seconds.strip()
            key = (
                placeholder[1:-1]
                if placeholder.startswith("{") and placeholder.endswith("}")
                else placeholder
            )
            try:
                default = "30" if key == "stop_window" else "0"
                seconds = float(str(params.get(key, default)))
            except ValueError:
                seconds = 0.0
            out.append(Delay(seconds))
        else:
            out.append(segment)
    return out


def resolve_scenario(
    messages: List[Dict[str, Any]],
    defaults: Dict[str, Any],
) -> Tuple[str, Dict[str, Any], List[Any]]:
    """从消息列表解析 (关键字, 合并参数, 当前轮次输出段)。"""
    last_user = _last_user_message(messages)
    content = last_user.get("content") if last_user else None
    keyword, params = parse_command(content)
    params = {**defaults, **params}
    if keyword == "echo":
        return "echo", params, [Content(str(params.get("text") or "")), Finish("stop")]
    if keyword not in SCENARIOS:
        keyword = str(params.get("script") or DEFAULT_SCENARIO)
    round_index = tool_round_count(messages)
    if keyword == "test_retry_same_run":
        if round_index == 1 and int(params["request_index"]) > int(params.get("failures", 1)) + 1:
            round_index = 2
        elif round_index == 2:
            round_index = 3
    if keyword == "test_compact_loop":
        memory_stage = max((
            stage for stage in (1, 2)
            if any(f"MOCK_COMPACT_LOOP_MEMORY_{stage}" in str(message.get("content") or "")
                   for message in messages if message.get("role") == "user")
        ), default=0)
        round_index = memory_stage * 2 + int(
            messages[-1]["role"] == "user"
            and any(message.get("role") == "tool" for message in messages)
        )
    rounds = SCENARIOS.get(keyword, SCENARIOS[DEFAULT_SCENARIO])
    segments = rounds.get(round_index) or rounds.get(0) or []
    if keyword == "test_long_transcript":
        segments = rounds[int(round_index >= int(params.get("rounds", 30)))]
    if keyword == "test_prune_summary" and str(content).startswith(
        "Summarize this single ChatTree child branch packet"
    ):
        # 摘要绑定实际请求中的分支 ID；不同分支不能得到同一个固定摘要。
        packet_text = content.split("\nBranch packet:\n", 1)[1].split("\nReturn only", 1)[0]
        packet = json.loads(packet_text)
        segments = [
            VerifyContext("system", "structured ChatTree branch packets"),
            Content(f"MOCK_BRANCH_DIGEST {packet['direct_child_node_id']}"),
            Finish(prompt_tokens=24, completion_tokens=8),
        ]
    return keyword, params, _materialize_segments(segments, params, messages)


def verify_segments(
    segments: List[Any],
    messages: List[Dict[str, Any]],
    params: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """校验实际上送的工具结果、提示词和原生字段，失败返回错误信息。

    工具结果的目标子串可被参数 `verify=<子串>` 覆盖；上下文校验不可覆盖。
    """
    params = params or {}
    tool_contents = [
        str(message.get("content") or "")
        for message in (messages or [])
        if isinstance(message, dict) and str(message.get("role") or "") == "tool"
    ]
    for segment in segments:
        if isinstance(segment, VerifyImages):
            images = [
                block for message in messages if isinstance(message.get("content"), list)
                for block in message["content"] if block.get("type") == "image_url"
            ]
            if len(images) != segment.count:
                return f"图片数量错误：{len(images)}，预期 {segment.count}"
            try:
                for block in images:
                    header, data = block["image_url"]["url"].split(";base64,", 1)
                    if not header.startswith("data:image/"):
                        return "图片媒体类型错误"
                    with Image.open(BytesIO(base64.b64decode(data, validate=True))) as image:
                        image.load()
                        if image.size != (7, 5) or image.convert("RGB").getpixel((0, 0)) != (17, 34, 51):
                            return "图片尺寸或像素错误"
            except (ValueError, OSError) as exc:
                return f"无法解码模型请求中的图片：{exc}"
            if segment.from_tools:
                for index, message in enumerate(messages):
                    content = message.get("content")
                    if not isinstance(content, list) or not any(block.get("type") == "image_url" for block in content):
                        continue
                    tool_messages = []
                    cursor = index - 1
                    while cursor >= 0 and messages[cursor]["role"] == "tool":
                        tool_messages.append(messages[cursor])
                        cursor -= 1
                    if not tool_messages or cursor < 0:
                        return "图片未跟随完整的工具结果批次"
                    calls = messages[cursor].get("tool_calls") or []
                    if {call["id"] for call in calls} != {tool["tool_call_id"] for tool in tool_messages}:
                        return "图片消息打断了并行工具结果"
                    if any(not isinstance(tool["content"], str) for tool in tool_messages):
                        return "工具消息应保留文字结果"
        if isinstance(segment, VerifyContext):
            found = any(
                segment.contains in str(message.get(segment.field) or "")
                for message in messages
                if message.get("role") == segment.role
            )
            if found != segment.present:
                expectation = "missing" if segment.present else "unexpected"
                return f"mock verify failed: {segment.role}.{segment.field} {expectation} {segment.contains!r}"
        if isinstance(segment, VerifyToolResult):
            contains = str(params.get("verify") or segment.contains)
            if not tool_contents or not any(
                contains in content for content in tool_contents
            ):
                return (
                    f"mock verify failed: tool result missing {contains!r} "
                    f"(got {len(tool_contents)} tool messages)"
                )
    return None
