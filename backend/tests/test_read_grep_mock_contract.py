"""通过真实模拟供应商核对读取、内容搜索声明和执行结果。"""
import base64
import io
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from backend.core.config.config import cfg
from backend.core.tools.code import common, ripgrep, search_files
from backend.tests.test_mock_provider_http_v3 import (
    http_v3_runtime, _create_conversation, _start_run, _wait_finished, _records,
)
from mock_provider.scripts import Content, Finish, SCENARIOS, ToolCall


READ_CASES = [
    ("默认编号", {"path": "sample.txt"}, {"path": "sample.txt", "content": "1\talpha\n2\tbeta\n3\tgamma", "start_line": 1, "line_count": 3, "total_lines": 3, "truncated": False}),
    ("原始文本", {"path": "sample.txt", "format": "raw"}, {"content": "alpha\nbeta\ngamma\n", "truncated": False}),
    ("结构化行", {"path": "sample.txt", "format": "json"}, {"lines": [{"line": 1, "text": "alpha"}, {"line": 2, "text": "beta"}, {"line": 3, "text": "gamma"}]}),
    ("起始行和行数", {"path": "sample.txt", "start_line": 2, "line_count": 1}, {"content": "2\tbeta", "start_line": 2, "line_count": 1, "total_lines": 3, "truncated": True}),
    ("末行恰好读完", {"path": "sample.txt", "start_line": 3, "line_count": 1}, {"content": "3\tgamma", "truncated": False}),
    ("起始行超过结尾", {"path": "sample.txt", "start_line": 4, "format": "raw"}, {"content": "", "line_count": 0, "total_lines": 3, "truncated": False}),
    ("字符下限", {"path": "sample.txt", "max_chars_per_file": 1}, {"content": "1\ta", "line_count": 1, "truncated": True}),
    ("字符跨行边界", {"path": "sample.txt", "max_chars_per_file": 7, "format": "raw"}, {"content": "alpha\nb", "line_count": 2, "truncated": True}),
    ("行数和字符共同限制", {"path": "sample.txt", "line_count": 2, "max_chars_per_file": 7}, {"content": "1\talpha\n2\tb", "truncated": True}),
    ("空文件", {"path": "empty.txt"}, {"content": "", "line_count": 0, "total_lines": 0, "truncated": False}),
    ("无末尾换行", {"path": "no-newline.txt", "format": "raw"}, {"content": "alpha\nbeta", "line_count": 2, "truncated": False}),
    ("回车换行", {"path": "crlf.txt", "format": "raw"}, {"content": "alpha\nbeta\n", "total_lines": 2, "truncated": False}),
    ("中文和表情字符计数", {"path": "中文 空格.txt", "max_chars_per_file": 3, "format": "raw"}, {"content": "甲😀乙", "line_count": 1, "truncated": True}),
    ("字节顺序标记", {"path": "bom.txt", "format": "raw"}, {"content": "\ufeffalpha\n"}),
    ("显式读取隐藏文件", {"path": ".hidden.txt", "format": "raw"}, {"content": "hidden\n"}),
    ("默认字符上限", {"path": "long.txt", "format": "raw"}, {"content": "L" * 20, "truncated": True}),
    ("显式行数突破默认上限", {"path": "long.txt", "line_count": 1, "format": "raw"}, {"content": "L" * 3000 + "\n", "truncated": False}),
    ("显式字符突破默认上限", {"path": "long.txt", "max_chars_per_file": 4000, "format": "raw"}, {"content": "L" * 3000 + "\n", "truncated": False}),
    ("单个批量目标", {"targets": [{"path": "sample.txt", "start_line": 2, "line_count": 1}], "format": "raw"}, {"path": "sample.txt", "content": "beta\n", "truncated": True}),
    ("多个目标分别限制", {"targets": [{"path": "sample.txt", "start_line": 2, "line_count": 1}, {"path": "no-newline.txt", "max_chars": 3}], "format": "raw"}, {"files": [{"path": "sample.txt", "start_line": 2, "line_count": 1, "total_lines": 3, "truncated": True, "content": "beta\n"}, {"path": "no-newline.txt", "start_line": 1, "line_count": 1, "total_lines": 2, "truncated": True, "content": "alp"}]}),
    ("批量继承顶层限制", {"targets": [{"path": "sample.txt"}, {"path": "no-newline.txt"}], "start_line": 2, "line_count": 1, "format": "raw"}, {"files": [{"path": "sample.txt", "start_line": 2, "line_count": 1, "total_lines": 3, "truncated": True, "content": "beta\n"}, {"path": "no-newline.txt", "start_line": 2, "line_count": 1, "total_lines": 2, "truncated": False, "content": "beta"}]}),
    ("批量目标覆盖顶层起始行", {"targets": [{"path": "sample.txt", "start_line": 3}, {"path": "no-newline.txt"}], "start_line": 1, "line_count": 1, "format": "raw"}, {"files": [{"path": "sample.txt", "start_line": 3, "line_count": 1, "total_lines": 3, "truncated": False, "content": "gamma\n"}, {"path": "no-newline.txt", "start_line": 1, "line_count": 1, "total_lines": 2, "truncated": True, "content": "alpha\n"}]}),
    ("批量保留成功和错误结果", {"targets": [{"path": "empty.txt"}, {"path": "missing.txt"}], "format": "raw"}, {"files": [{"path": "empty.txt", "start_line": 1, "line_count": 0, "total_lines": 0, "truncated": False, "content": ""}, {"path": "missing.txt", "error": {"type": "not_found", "message": "file not found"}}]}),
    ("缺少来源", {}, {"error": "invalid_path"}),
    ("空批量来源", {"targets": []}, {"error": "invalid_path"}),
    ("文件不存在", {"path": "missing.txt"}, {"error": "not_found"}),
    ("目录不是文本文件", {"path": "directory"}, {"error": "not_found"}),
    ("不符合 UTF-8 的文本", {"path": "bad.txt"}, {"error": "not_utf8"}),
    ("保护路径", {"path": ".git/config"}, {"error": "protected_path"}),
    ("越出工作区", {"path": "../outside.txt"}, {"error": "invalid_path"}),
    ("未知附件", {"attachment_id": "missing-attachment", "offset": 1, "limit": 1}, {"error": "not_found"}),
    ("未知持久化结果", {"tool_result_id": "missing-result", "offset": 1, "limit": 1}, {"error": "not_found"}),
    ("文件和批量来源互斥", {"path": "sample.txt", "targets": [{"path": "sample.txt"}]}, {"error": "invalid_path"}),
    ("文件和附件来源互斥", {"path": "sample.txt", "attachment_id": "missing"}, {"error": "invalid_path"}),
    ("文件和结果来源互斥", {"path": "sample.txt", "tool_result_id": "missing"}, {"error": "invalid_path"}),
    ("批量和附件来源互斥", {"targets": [{"path": "sample.txt"}], "attachment_id": "missing"}, {"error": "invalid_path"}),
    ("批量和结果来源互斥", {"targets": [{"path": "sample.txt"}], "tool_result_id": "missing"}, {"error": "invalid_path"}),
    ("附件和结果来源互斥", {"attachment_id": "missing", "tool_result_id": "missing"}, {"error": "invalid_path"}),
]


def test_read_mock_declared_parameters(http_v3_runtime, monkeypatch, subtests):
    runtime = http_v3_runtime
    runtime.tool_manager._code_tools_config["max_read_chars"] = 20
    monkeypatch.setitem(cfg.data["tools"], "max_result_length", 100000)
    monkeypatch.setitem(cfg.data["tools"], "max_round_result_length", 1000000)
    for name, content in {
        "sample.txt": "alpha\nbeta\ngamma\n", "empty.txt": "", "no-newline.txt": "alpha\nbeta",
        "中文 空格.txt": "甲😀乙丙\n", "bom.txt": "\ufeffalpha\n", ".hidden.txt": "hidden\n", "long.txt": "L" * 3000 + "\n",
    }.items():
        (runtime.home / name).write_text(content, encoding="utf-8", newline="\n")
    (runtime.home / "crlf.txt").write_bytes(b"alpha\r\nbeta\r\n")
    (runtime.home / "bad.txt").write_bytes(b"\xff\xfe")
    (runtime.home / "directory").mkdir()
    (runtime.home / ".git").mkdir()
    (runtime.home / ".git/config").write_text("protected", encoding="utf-8")
    (runtime.home.parent / "outside.txt").write_text("outside", encoding="utf-8")
    cases = [*READ_CASES, ("工作区内绝对路径", {"path": str(runtime.home / "sample.txt")}, {"path": "sample.txt"})]
    scenario = "test_read_parameter_contract"
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [*[ToolCall("read", json.dumps(arguments, ensure_ascii=False)) for _, arguments, _ in cases], Finish("tool_calls")],
        1: [Content("读取声明验收完成。"), Finish("stop")],
    })
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, scenario, scenario)
    assert _wait_finished(runtime, run["run_id"], timeout=20)["status"] == "completed"
    results = sorted((item for item in _records(runtime, run["run_id"]) if item["record_type"] == "tool_result_committed"), key=lambda item: item["ref"])
    requests = runtime.mock_state.snapshot()["requests"]
    assert len(requests) == 2 and runtime.mock_state.errors == 0
    feedback = [item for item in requests[1]["messages"] if item["role"] == "tool"]
    assert len(results) == len(feedback) == len(cases)
    schema = next(item["function"]["parameters"] for item in requests[0]["tools"] if item["function"]["name"] == "read")
    assert {key for _, arguments, _ in cases for key in arguments} == set(schema["properties"])
    (runtime.home.parent / "read-grep-audit.json").write_text(json.dumps({"tool": "read", "group": "text", "cases": [{"case": case, "arguments": arguments, "expected": expected, "actual": json.loads(result["output"]), "feedback": message["content"]} for (case, arguments, expected), result, message in zip(cases, results, feedback)]}, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    for (case, _, expected), result, message in zip(cases, results, feedback):
        with subtests.test(case=case, tool="read"):
            assert message["content"] == result["output"]
            payload = json.loads(result["output"])
            for key, value in expected.items():
                assert (payload[key]["type"] if key == "error" else payload[key]) == value


ENCODED_TEXTS = {
    **{encoding: ("编码自适应搜索，包含中文内容与重复匹配。" * 8, "编码自适应搜索") for encoding in (
        "utf-8", "utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "gbk", "gb18030",
    )},
    "big5": ("中文測試內容，文字編碼識別與搜尋結果。" * 8, "中文測試內容"),
    "shift_jis": ("日本語検索テスト、文字エンコーディングの識別。" * 8, "日本語検索テスト"),
    "cp1252": ("café, déjà vu, français, où se trouve le résumé ? " * 8, "café"),
}


GREP_CASES = {
    "patterns": [
        ("默认正则", {"pattern": r"needle-\d+"}, {"files": ["src/app.py"]}),
        ("正则区分大小写", {"pattern": "NEEDLE"}, {"files": []}),
        ("正则忽略大小写", {"pattern": "NEEDLE", "ignore_case": True}, {"files": ["src/app.py"]}),
        ("字面量元字符", {"path": "src/literal.txt", "pattern": "[x]", "regex": False, "output": "content"}, {"matches": [{"path": "src/literal.txt", "line": 3, "text": "[x]", "type": "match"}]}),
        ("元字符正则", {"path": "src/literal.txt", "pattern": r"a.b", "output": "count"}, {"counts": [{"path": "src/literal.txt", "count": 2}]}),
        ("元字符字面量", {"path": "src/literal.txt", "pattern": "a.b", "regex": False, "output": "count"}, {"counts": [{"path": "src/literal.txt", "count": 1}]}),
        ("字面量忽略大小写", {"pattern": "NEEDLE-42", "regex": False, "ignore_case": True}, {"files": ["src/app.py"]}),
        ("中文文件内容", {"path": "src/中文 空格.txt", "pattern": "中文😀", "output": "content"}, {"matches": [{"path": "src/中文 空格.txt", "line": 1, "text": "中文😀needle", "type": "match"}]}),
        ("关闭跨行匹配", {"path": "src/multi.txt", "pattern": r"start\s+finish", "multiline": False}, {"files": []}),
        ("跨行文件结果", {"path": "src/multi.txt", "pattern": "start\nfinish", "multiline": True}, {"files": ["src/multi.txt"]}),
        ("跨行内容结果", {"path": "src/multi.txt", "pattern": "start\nfinish", "multiline": True, "output": "content"}, {"matches": [{"path": "src/multi.txt", "line": 2, "text": "start\nfinish", "type": "match"}]}),
        ("跨行计数", {"path": "src/multi.txt", "pattern": "start\nfinish", "multiline": True, "output": "count"}, {"counts": [{"path": "src/multi.txt", "count": 1}]}),
        ("跨行不开启点匹配换行", {"path": "src/multi.txt", "pattern": "start.*finish", "multiline": True}, {"files": []}),
        ("正则显式允许点匹配换行", {"path": "src/multi.txt", "pattern": "(?s)start.*finish", "multiline": True}, {"files": ["src/multi.txt"]}),
        ("一次匹配包含两次同一行", {"path": "src/repeat.txt", "pattern": "x", "multiline": True, "output": "count"}, {"counts": [{"path": "src/repeat.txt", "count": 1}]}),
    ],
    "scopes": [
        ("默认工作区", {"path": ".", "pattern": "scope-marker", "glob": "scope/**/*.py"}, {"files": ["scope/keep.py", "scope/nested/keep.py"]}),
        ("固定目录前缀", {"path": ".", "pattern": "scope-marker", "glob": "scope/*.py"}, {"files": ["scope/keep.py"]}),
        ("目录内递归文件名", {"path": "scope", "pattern": "scope-marker", "glob": "*.py"}, {"files": ["scope/keep.py", "scope/nested/keep.py"]}),
        ("目录内工作区相对通配", {"path": "scope", "pattern": "scope-marker", "glob": "scope/**/*.py"}, {"files": ["scope/keep.py", "scope/nested/keep.py"]}),
        ("语言快捷条件", {"path": "scope", "pattern": "scope-marker", "type": "py"}, {"files": ["scope/keep.py", "scope/nested/keep.py"]}),
        ("通配优先于语言条件", {"path": "scope", "pattern": "scope-marker", "type": "py", "glob": "*.txt"}, {"files": ["scope/keep.txt"]}),
        ("字符集合通配", {"path": "scope", "pattern": "scope-marker", "glob": "[kn]*.py"}, {"files": ["scope/keep.py", "scope/nested/keep.py"]}),
        ("原生通配分支", {"path": ".", "pattern": "scope-marker", "glob": "scope/{keep,nested/keep}.py"}, {"files": ["scope/keep.py", "scope/nested/keep.py"]}),
        ("显式文件优先于通配", {"glob": "*.txt"}, {"files": ["src/app.py"]}),
        ("单文件工作区相对通配", {"glob": "src/*.py"}, {"files": ["src/app.py"]}),
        ("排除目录", {"path": "scope", "pattern": "scope-marker", "glob": "*.py", "exclude": ["nested/**"]}, {"files": ["scope/keep.py"]}),
        ("显式文件优先于路径排除", {"exclude": ["src/app.py"]}, {"files": ["src/app.py"]}),
        ("显式文件优先于名称排除", {"exclude": ["app.py"]}, {"files": ["src/app.py"]}),
        ("排除工作区相对文件", {"path": "scope", "pattern": "scope-marker", "glob": "*.py", "exclude": ["scope/keep.py"]}, {"files": ["scope/nested/keep.py"]}),
    ],
    "outputs": [
        ("默认文件列表", {}, {"files": ["src/app.py"], "count": 1, "truncated": False, "next_offset": None}),
        ("匹配行预览", {"pattern": "Needle-42", "output": "content"}, {"matches": [{"path": "src/app.py", "line": 2, "text": "Needle-42", "type": "match"}]}),
        ("按匹配行计数", {"pattern": r"needle-\d+", "ignore_case": True, "output": "count"}, {"counts": [{"path": "src/app.py", "count": 2}], "count": 1}),
        ("前置上下文", {"path": "src/context.txt", "output": "content", "before_context": 1}, {"matches": [{"path": "src/context.txt", "line": 1, "text": "head", "type": "context"}, {"path": "src/context.txt", "line": 2, "text": "needle-a", "type": "match"}, {"path": "src/context.txt", "line": 3, "text": "needle-b", "type": "match"}]}),
        ("后置上下文", {"path": "src/context.txt", "output": "content", "after_context": 1}, {"matches": [{"path": "src/context.txt", "line": 2, "text": "needle-a", "type": "match"}, {"path": "src/context.txt", "line": 3, "text": "needle-b", "type": "match"}, {"path": "src/context.txt", "line": 4, "text": "tail", "type": "context"}]}),
        ("双向上下文去重", {"path": "src/context.txt", "output": "content", "context": 1}, {"matches": [{"path": "src/context.txt", "line": 1, "text": "head", "type": "context"}, {"path": "src/context.txt", "line": 2, "text": "needle-a", "type": "match"}, {"path": "src/context.txt", "line": 3, "text": "needle-b", "type": "match"}, {"path": "src/context.txt", "line": 4, "text": "tail", "type": "context"}]}),
        ("计数不计入上下文", {"path": "src/context.txt", "output": "count", "context": 1}, {"counts": [{"path": "src/context.txt", "count": 2}]}),
        ("内容首页", {"path": "src/context.txt", "output": "content", "limit": 1}, {"matches": [{"path": "src/context.txt", "line": 2, "text": "needle-a", "type": "match"}], "truncated": True, "next_offset": 1}),
        ("内容末页", {"path": "src/context.txt", "output": "content", "limit": 1, "offset": 1}, {"matches": [{"path": "src/context.txt", "line": 3, "text": "needle-b", "type": "match"}], "truncated": False, "next_offset": None}),
        ("内容恰好满页", {"path": "src/context.txt", "output": "content", "limit": 2, "offset": 0}, {"count": 2, "truncated": False, "next_offset": None}),
        ("文件恰好满页", {"limit": 1}, {"files": ["src/app.py"], "truncated": False, "next_offset": None}),
        ("计数恰好满页", {"output": "count", "limit": 1}, {"counts": [{"path": "src/app.py", "count": 1}], "truncated": False}),
        ("偏移超过结果末尾", {"offset": 20}, {"files": [], "count": 0, "truncated": False, "next_offset": None}),
        ("最大允许页长度", {"limit": 500}, {"files": ["src/app.py"], "truncated": False}),
    ],
    "errors": [
        ("空模式", {"pattern": ""}, {"error": "invalid_query"}),
        ("非法正则", {"pattern": "["}, {"error": "invalid_query"}),
        ("非法正则作为字面量", {"path": "src/literal.txt", "pattern": "[", "regex": False}, {"files": ["src/literal.txt"]}),
        ("不存在的文件", {"path": "missing.py"}, {"error": "not_found"}),
        ("不存在的目录前缀", {"path": ".", "glob": "missing/**/*.py"}, {"files": []}),
        ("保护文件", {"path": ".git/config"}, {"error": "protected_path"}),
        ("越出工作区", {"path": "../outside.txt"}, {"error": "invalid_path"}),
        ("无匹配", {"pattern": "never-present"}, {"files": [], "truncated": False}),
        ("空文件", {"path": "src/empty.txt"}, {"files": [], "truncated": False}),
        ("其他编码文件列表", {"path": "src/legacy.txt"}, {"files": ["src/legacy.txt"], "skipped_files": []}),
        ("其他编码内容", {"path": "src/legacy.txt", "output": "content"}, {"matches": [{"path": "src/legacy.txt", "line": 1, "text": "中文needle", "type": "match"}], "skipped_files": []}),
        ("其他编码计数", {"path": "src/legacy.txt", "output": "count"}, {"counts": [{"path": "src/legacy.txt", "count": 1}], "skipped_files": []}),
    ],
    "encodings": [
        *[(encoding + "-" + output, {"path": "encoded/" + encoding + ".txt", "pattern": pattern, "output": output, "encoding": {"utf-8-sig": "auto", "utf-16": "auto", "utf-16-le": "utf-16le", "utf-16-be": "utf-16be"}.get(encoding, encoding)}, {
            "files" if output == "files" else "counts" if output == "count" else "matches":
                ["encoded/" + encoding + ".txt"] if output == "files" else
                [{"path": "encoded/" + encoding + ".txt", "count": 2}] if output == "count" else
                [{"path": "encoded/" + encoding + ".txt", "line": line, "text": text + " marker", "type": "match"} for line in (2, 3)],
            "skipped_files": [], "truncated": False,
        }) for encoding, (text, pattern) in ENCODED_TEXTS.items() for output in ("files", "content", "count")],
        *[("字节标记自动编码-" + output, {"path": "encoded", "glob": "{utf-8,utf-8-sig,utf-16}.txt", "pattern": "marker", "output": output}, {
            "files" if output == "files" else "counts" if output == "count" else "matches":
                ["encoded/" + encoding + ".txt" for encoding in ("utf-8", "utf-8-sig", "utf-16")] if output == "files" else
                [{"path": "encoded/" + encoding + ".txt", "count": 2} for encoding in ("utf-8", "utf-8-sig", "utf-16")] if output == "count" else
                [{"path": "encoded/" + encoding + ".txt", "line": line, "text": ENCODED_TEXTS[encoding][0] + " marker", "type": "match"} for encoding in ("utf-8", "utf-8-sig", "utf-16") for line in (2, 3)],
            "skipped_files": [], "truncated": False,
        }) for output in ("files", "content", "count")],
        ("不猜测其他编码", {"path": "encoded/gbk.txt", "pattern": "编码自适应搜索"}, {"files": []}),
        ("非法编码", {"path": "encoded/gbk.txt", "encoding": "not-an-encoding", "pattern": "marker"}, {"error": "ripgrep_failed"}),
        ("其他编码忽略大小写", {"path": "encoded/cp1252.txt", "encoding": "windows-1252", "pattern": "CAFÉ", "ignore_case": True, "output": "count"}, {"counts": [{"path": "encoded/cp1252.txt", "count": 2}]}),
        ("其他编码跨行匹配", {"path": "encoded/gbk.txt", "encoding": "gbk", "pattern": "marker\n编码", "multiline": True, "output": "count"}, {"counts": [{"path": "encoded/gbk.txt", "count": 1}]}),
        ("其他编码上下文", {"path": "encoded/gbk.txt", "encoding": "gbk", "pattern": "编码自适应搜索", "output": "content", "context": 1}, {"matches": [
            {"path": "encoded/gbk.txt", "line": 1, "text": "head", "type": "context"},
            *[{"path": "encoded/gbk.txt", "line": line, "text": ENCODED_TEXTS["gbk"][0] + " marker", "type": "match"} for line in (2, 3)],
            {"path": "encoded/gbk.txt", "line": 4, "text": "tail", "type": "context"},
        ]}),
        ("二进制文件原生过滤", {"path": "encoded", "glob": "binary.txt", "pattern": "marker"}, {"files": [], "skipped_files": []}),
        *[("编码特征位于长文件末尾-" + output, {"path": "src/long-legacy.txt", "encoding": "gbk", "pattern": "编码自适应搜索", "output": output}, {
            "files" if output == "files" else "counts" if output == "count" else "matches":
                ["src/long-legacy.txt"] if output == "files" else
                [{"path": "src/long-legacy.txt", "count": 1}] if output == "count" else
                [{"path": "src/long-legacy.txt", "line": 2, "text": ENCODED_TEXTS["gbk"][0], "type": "match"}],
            "skipped_files": [], "truncated": False,
        }) for output in ("files", "content", "count")],
    ],
}


@pytest.mark.parametrize("group", [*GREP_CASES, "visibility"])
def test_grep_mock_declared_parameters(http_v3_runtime, monkeypatch, subtests, group):
    engine = "rg"
    runtime = http_v3_runtime
    executable = shutil.which("rg")
    if executable is None:
        pytest.skip("ripgrep is not installed")
    monkeypatch.setattr(ripgrep, "_resolve_ripgrep_executable", lambda: Path(executable))
    monkeypatch.setitem(cfg.data["tools"], "max_result_length", 100000)
    monkeypatch.setitem(cfg.data["tools"], "max_round_result_length", 1000000)
    files = {
        "src/app.py": "one\n  Needle-42  \nmiddle\nneedle-7 needle-8\ntail\n",
        "src/literal.txt": "a.b\naxb\n[x]\nx\n", "src/中文 空格.txt": "中文😀needle\n",
        "src/multi.txt": "pre\nstart\nfinish\npost\n", "src/repeat.txt": "xxxx\n",
        "src/context.txt": "head\nneedle-a\nneedle-b\ntail\n", "src/empty.txt": "",
        "scope/keep.py": "scope-marker\n", "scope/nested/keep.py": "scope-marker\n", "scope/keep.txt": "scope-marker\n",
        "scope/ignored.py": "scope-marker\n", "scope/drop/secret.py": "scope-marker\n", "scope/.hidden.py": "scope-marker\n",
        "scope/.hidden-dir/keep.py": "scope-marker\n", "scope/.hidden-dir/ignored.py": "scope-marker\n",
        "scope/nested/ignored.py": "scope-marker\n", "scope/local.py": "scope-marker\n",
        ".git/config": "needle\n",
    }
    if group != "visibility":
        files = {name: text for name, text in files.items() if not name.startswith("scope/") or name in {"scope/keep.py", "scope/nested/keep.py", "scope/keep.txt"}}
    for name, content in files.items():
        path = runtime.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
    (runtime.home / "src/legacy.txt").write_bytes("中文needle\n".encode("utf-16"))
    (runtime.home / "scope/nested/keep.py").write_bytes("scope-marker\n".encode("utf-16"))
    if group == "encodings":
        (runtime.home / "encoded").mkdir()
        for encoding, (text, _) in ENCODED_TEXTS.items():
            (runtime.home / "encoded" / (encoding + ".txt")).write_bytes(("head\n" + text + " marker\n" + text + " marker\ntail\n").encode(encoding))
        (runtime.home / "encoded/binary.txt").write_bytes(b"\x00marker\n")
        (runtime.home / "src/long-legacy.txt").write_bytes(("A" * 220000 + "\n" + ENCODED_TEXTS["gbk"][0] + "\n").encode("gbk"))
    (runtime.home / ".git/info").mkdir()
    (runtime.home / ".git/info/exclude").write_text("scope/local.py\n", encoding="utf-8")
    (runtime.home / ".gitignore").write_text("scope/ignored.py\nscope/drop/\nscope/.hidden-dir/ignored.py\n", encoding="utf-8")
    (runtime.home / "scope/nested/.gitignore").write_text("ignored.py\n", encoding="utf-8")
    (runtime.home.parent / "outside.txt").write_text("needle", encoding="utf-8")
    if group == "visibility":
        cases = []
        for hidden, respect in [(False, True), (True, True), (False, False), (True, False)]:
            native = subprocess.run([executable, "--no-config", "--no-require-git", "--files-with-matches", "--glob", "scope/**/*.py",
                                     *(["--hidden"] if hidden else []), *([] if respect else ["--no-ignore"]), "--", "scope-marker", "."],
                                    cwd=runtime.home, capture_output=True, text=True, encoding="utf-8", check=False)
            assert native.returncode == 0, native.stderr
            expected = sorted(line.replace("\\", "/").removeprefix("./") for line in native.stdout.splitlines())
            for output in ("files", "content", "count"):
                arguments = {"path": ".", "pattern": "scope-marker", "glob": "scope/**/*.py", "include_hidden": hidden, "respect_gitignore": respect, "output": output}
                rows = expected if output == "files" else [{"path": name, **({"count": 1} if output == "count" else {"line": 1, "text": "scope-marker", "type": "match"})} for name in expected]
                cases.append((f"隐藏{hidden}-忽略{respect}-{output}", arguments, {"files" if output == "files" else "counts" if output == "count" else "matches": rows}))
    else:
        cases = list(GREP_CASES[group])
        if group == "scopes":
            cases.extend([
                ("工作区内绝对路径", {"path": str(runtime.home / "src/app.py")}, {"files": ["src/app.py"]}),
                ("反斜线通配", {"path": ".", "glob": r"src\*.py"}, {"files": ["src/app.py"]}),
            ])
    scenario = "test_grep_parameter_contract"
    arguments_list = [{"pattern": "needle", "path": "src/app.py", **arguments} for _, arguments, _ in cases]
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [*[ToolCall("grep", json.dumps(arguments, ensure_ascii=False)) for arguments in arguments_list], Finish("tool_calls")],
        1: [Content("内容搜索声明验收完成。"), Finish("stop")],
    })
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, scenario, scenario)
    assert _wait_finished(runtime, run["run_id"], timeout=45)["status"] == "completed"
    results = sorted((item for item in _records(runtime, run["run_id"]) if item["record_type"] == "tool_result_committed"), key=lambda item: item["ref"])
    requests = runtime.mock_state.snapshot()["requests"]
    assert len(requests) == 2 and runtime.mock_state.errors == 0
    feedback = [item for item in requests[1]["messages"] if item["role"] == "tool"]
    assert len(results) == len(feedback) == len(cases)
    schema = next(item["function"]["parameters"] for item in requests[0]["tools"] if item["function"]["name"] == "grep")
    declared = {key for group_cases in GREP_CASES.values() for _, arguments, _ in group_cases for key in arguments}
    assert declared | {"include_hidden", "respect_gitignore"} == set(schema["properties"])
    (runtime.home.parent / "read-grep-audit.json").write_text(json.dumps({"tool": "grep", "group": group, "engine": engine, "cases": [{"case": case, "arguments": arguments, "expected": expected, "actual": json.loads(result["output"]), "feedback": message["content"]} for (case, _, expected), arguments, result, message in zip(cases, arguments_list, results, feedback)]}, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    for (case, arguments, expected), result, message in zip(cases, results, feedback):
        with subtests.test(case=case, engine=engine, tool="grep"):
            assert message["content"] == result["output"]
            payload = json.loads(result["output"])
            if group == "visibility":
                assert payload.get("notice") == {
                    (False, True): "遵循原生忽略规则，显式路径或包含规则可覆盖\n遵循原生隐藏规则，显式路径或包含规则可覆盖",
                    (True, True): "遵循原生忽略规则，显式路径或包含规则可覆盖",
                    (False, False): "遵循原生隐藏规则，显式路径或包含规则可覆盖",
                    (True, False): None,
                }[(arguments["include_hidden"], arguments["respect_gitignore"])]
            if "error" not in expected:
                assert payload["engine"] == engine
            for key, value in expected.items():
                actual = payload[key]["type"] if key == "error" else payload[key]
                if key in {"files", "skipped_files"}:
                    actual = sorted(actual)
                    value = sorted(value)
                elif key in {"counts", "matches"}:
                    if key == "matches":
                        actual = [{**item, "text": item["text"].strip()} for item in actual]
                        value = [{**item, "text": item["text"].strip()} for item in value]
                    actual = sorted(actual, key=lambda item: (item["path"], item.get("line", 0)))
                    value = sorted(value, key=lambda item: (item["path"], item.get("line", 0)))
                assert actual == value


@pytest.mark.parametrize("source", ["attachment_id", "tool_result_id"])
def test_read_mock_source_slices_and_explicit_budgets(http_v3_runtime, monkeypatch, subtests, source):
    runtime = http_v3_runtime
    runtime.tool_manager._code_tools_config["max_read_chars"] = 20
    conversation = _create_conversation(runtime)
    content = "SOURCE_甲😀_" + "X" * 3000 + "_END"
    if source == "attachment_id":
        response = runtime.client.post(f"/api/v1/conversations/{conversation['id']}/imports", files={"file": ("source.txt", content.encode("utf-8"), "text/plain")})
        assert response.status_code == 200
        source_id = response.json()["blob"]["blob_id"]
    else:
        (runtime.home / "source.txt").write_text(content, encoding="utf-8")
        monkeypatch.setitem(SCENARIOS, "test_read_source_seed", {
            0: [ToolCall("read", '{"path":"source.txt","line_count":1,"format":"raw"}'), Finish("tool_calls")],
            1: [Content("结果已持久化。"), Finish("stop")],
        })
        seed = _start_run(runtime, conversation, "test_read_source_seed", "source-seed")
        assert _wait_finished(runtime, seed["run_id"])["status"] == "completed"
        record = next(item for item in _records(runtime, seed["run_id"]) if item["record_type"] == "tool_result_committed")
        source_id, content = record["result_id"], record["output"]
        (runtime.home / "source.txt").unlink()
    cases = [
        ("默认字符限制", {}, 0, 20), ("首字符", {"offset": 0, "limit": 1}, 0, 1),
        ("中间分片", {"offset": 7, "limit": 5}, 7, 5),
        ("末尾分片", {"offset": len(content) - 2, "limit": 10}, len(content) - 2, 10),
        ("超过末尾", {"offset": len(content) + 1, "limit": 1}, len(content) + 1, 1),
        ("显式完整读取", {"limit": len(content) + 1}, 0, len(content) + 1),
    ]
    scenario = "test_read_source_contract"
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [*[ToolCall("read", json.dumps({source: source_id, **arguments})) for _, arguments, _, _ in cases], Finish("tool_calls")],
        1: [Content("来源分片验收完成。"), Finish("stop")],
    })
    request_start = len(runtime.mock_state.snapshot()["requests"])
    run = _start_run(runtime, conversation, scenario, scenario)
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    results = sorted((item for item in _records(runtime, run["run_id"]) if item["record_type"] == "tool_result_committed"), key=lambda item: item["ref"])
    requests = runtime.mock_state.snapshot()["requests"][request_start:]
    feedback = [item for item in requests[1]["messages"] if item["role"] == "tool"]
    assert len(requests) == 2 and len(results) == len(feedback) == len(cases)
    assert runtime.mock_state.errors == 0
    (runtime.home.parent / "read-grep-audit.json").write_text(json.dumps({"tool": "read", "group": source, "cases": [{"case": case, "arguments": {source: source_id, **arguments}, "expected": {"content": content[offset:offset + limit], "offset": offset, "next_offset": offset + limit if offset + limit < len(content) else None}, "actual": json.loads(result["output"]), "feedback": message["content"]} for (case, arguments, offset, limit), result, message in zip(cases, results, feedback)]}, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    for (case, arguments, offset, limit), result, message in zip(cases, results, feedback):
        with subtests.test(case=case, source=source):
            if arguments:
                assert message["content"] == result["output"]
            else:
                assert result["result_id"] in message["content"] and "read_more:" in message["content"]
                restored = runtime.run_repository.get_tool_result_slice(conversation["id"], result["result_id"], offset=0, limit=10000)
                assert restored["content"] == result["output"]
            payload = json.loads(result["output"])
            assert payload["content"] == content[offset:offset + limit]
            assert payload["offset"] == offset
            assert payload.get("next_offset") == (offset + limit if offset + limit < len(content) else None)


@pytest.mark.parametrize("format", ["PNG", "JPEG", "WEBP", "GIF"])
def test_read_mock_image_formats_and_invalid_parameters(http_v3_runtime, monkeypatch, subtests, format):
    runtime = http_v3_runtime
    image = io.BytesIO()
    Image.new("RGB", (7, 5), (17, 34, 51)).save(image, format=format)
    original = image.getvalue()
    extension = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp", "GIF": "gif"}[format]
    path = f"image.{extension}"
    (runtime.home / path).write_bytes(original)
    conversation = _create_conversation(runtime)
    uploaded = runtime.client.post(f"/api/v1/conversations/{conversation['id']}/imports", files={"file": (path, original, "image/" + extension)})
    assert uploaded.status_code == 200
    attachment_id = uploaded.json()["blob"]["blob_id"]
    cases = [("原始图片", {"path": path}, None)]
    cases.extend((key, {"path": path, key: 1}, "invalid_image_parameters") for key in ("start_line", "line_count", "max_chars_per_file"))
    cases.extend(("文件路径忽略不适用的" + key, {"path": path, key: 1}, None) for key in ("offset", "limit"))
    cases.append(("图片附件", {"attachment_id": attachment_id}, None))
    cases.extend(("附件-" + key, {"attachment_id": attachment_id, key: 1}, "invalid_image_parameters") for key in ("start_line", "line_count", "max_chars_per_file", "offset", "limit"))
    scenario = "test_read_image_contract"
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [*[ToolCall("read", json.dumps(arguments)) for _, arguments, _ in cases], Finish("tool_calls")],
        1: [Content("图片读取验收完成。"), Finish("stop")],
    })
    run = _start_run(runtime, conversation, scenario, scenario, model_id="kimi-k2.6")
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    results = sorted((item for item in _records(runtime, run["run_id"]) if item["record_type"] == "tool_result_committed"), key=lambda item: item["ref"])
    requests = runtime.mock_state.snapshot()["requests"]
    assert len(requests) == 2 and len(results) == len(cases) and runtime.mock_state.errors == 0
    (runtime.home.parent / "read-grep-audit.json").write_text(json.dumps({"tool": "read", "group": "image-" + format, "cases": [{"case": case, "arguments": arguments, "expected": {"error": error} if error else {"kind": "image"}, "actual": json.loads(result["output"])} for (case, arguments, error), result in zip(cases, results)]}, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    for (case, _, error), result in zip(cases, results):
        with subtests.test(case=case, format=format):
            payload = json.loads(result["output"])
            if error:
                assert payload["error"]["type"] == error
                assert not result.get("image_refs")
            else:
                assert payload["kind"] == "image"
                if "path" in payload:
                    assert (payload["width"], payload["height"]) == (7, 5)
                images = [base64.b64decode(block["image_url"]["url"].split(";base64,", 1)[1]) for message in requests[1]["messages"] if isinstance(message.get("content"), list) for block in message["content"] if block["type"] == "image_url"]
                assert images == [original] * sum(len(item.get("image_refs", [])) for item in results)


def test_read_mock_explicit_batch_round_budget(http_v3_runtime, monkeypatch, subtests):
    runtime = http_v3_runtime
    runtime.tool_manager._code_tools_config["max_read_chars"] = 20
    content = "A" * 3000 + "\n"
    for name in ("a.txt", "b.txt"):
        (runtime.home / name).write_text(content, encoding="utf-8", newline="\n")
    cases = [
        ("各目标显式长度", {"targets": [{"path": "a.txt", "line_count": 1}, {"path": "b.txt", "max_chars": 4000}], "format": "raw"}, True),
        ("批量继承显式长度", {"targets": [{"path": "a.txt"}, {"path": "b.txt"}], "max_chars_per_file": 4000, "format": "raw"}, True),
        ("部分目标未指定长度", {"targets": [{"path": "a.txt", "line_count": 1}, {"path": "b.txt"}], "format": "raw"}, False),
    ]
    scenario = "test_read_batch_budget_contract"
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [*[ToolCall("read", json.dumps(arguments)) for _, arguments, _ in cases], Finish("tool_calls")],
        1: [Content("批量预算验收完成。"), Finish("stop")],
    })
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, scenario, scenario)
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    results = sorted((item for item in _records(runtime, run["run_id"]) if item["record_type"] == "tool_result_committed"), key=lambda item: item["ref"])
    requests = runtime.mock_state.snapshot()["requests"]
    feedback = [item for item in requests[1]["messages"] if item["role"] == "tool"]
    assert len(requests) == 2 and len(results) == len(feedback) == len(cases) and runtime.mock_state.errors == 0
    for (case, _, preserved), result, message in zip(cases, results, feedback):
        with subtests.test(case=case):
            if preserved:
                assert message["content"] == result["output"]
                assert [item["content"] for item in json.loads(message["content"])["files"]] == [content, content]
            else:
                assert result["result_id"] in message["content"] and "read_more" in message["content"]
                restored = runtime.run_repository.get_tool_result_slice(conversation["id"], result["result_id"], offset=0, limit=10000)
                assert [item["content"] for item in json.loads(restored["content"])["files"]] == [content, "A" * 20]


@pytest.mark.skipif(os.name != "nt", reason="requires Windows hidden attributes")
def test_grep_mock_windows_attributes(http_v3_runtime, monkeypatch, subtests):
    engine = "rg"
    import ctypes

    runtime = http_v3_runtime
    executable = shutil.which("rg")
    if executable is None:
        pytest.skip("ripgrep is not installed")
    monkeypatch.setattr(ripgrep, "_resolve_ripgrep_executable", lambda: Path(executable))
    monkeypatch.setitem(cfg.data["tools"], "max_result_length", 100000)
    monkeypatch.setitem(cfg.data["tools"], "max_round_result_length", 100000)
    files = ["system/visible.txt", "system/secret.txt", "system/secret-dir/child.txt"]
    for name in files:
        path = runtime.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("needle\n", encoding="utf-8")
    for name in ("system/secret.txt", "system/secret-dir"):
        assert ctypes.windll.kernel32.SetFileAttributesW(str(runtime.home / name), 2)
        assert (runtime.home / name).stat().st_file_attributes & 2
    cases = [(hidden, output, {"pattern": "needle", "glob": "system/**/*.txt", "include_hidden": hidden, "output": output}) for hidden in (False, True) for output in ("files", "content", "count")]
    scenario = "test_grep_windows_contract"
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [*[ToolCall("grep", json.dumps(arguments)) for _, _, arguments in cases], Finish("tool_calls")],
        1: [Content("系统隐藏属性验收完成。"), Finish("stop")],
    })
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, scenario, scenario)
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    results = sorted((item for item in _records(runtime, run["run_id"]) if item["record_type"] == "tool_result_committed"), key=lambda item: item["ref"])
    requests = runtime.mock_state.snapshot()["requests"]
    feedback = [item for item in requests[1]["messages"] if item["role"] == "tool"]
    assert len(requests) == 2 and len(results) == len(feedback) == len(cases) and runtime.mock_state.errors == 0
    for (hidden, output, _), result, message in zip(cases, results, feedback):
        with subtests.test(hidden=hidden, output=output, engine=engine):
            assert message["content"] == result["output"]
            payload = json.loads(result["output"])
            paths = payload["files"] if output == "files" else [item["path"] for item in payload["matches" if output == "content" else "counts"]]
            native = subprocess.run([executable, "--no-config", "--no-require-git", "--files-with-matches", "--glob", "system/**/*.txt", *(["--hidden"] if hidden else []), "--", "needle", "."], cwd=runtime.home, capture_output=True, text=True, encoding="utf-8", check=True)
            assert sorted(paths) == sorted(line.replace("\\", "/").removeprefix("./") for line in native.stdout.splitlines())


@pytest.mark.parametrize("vision", [False, True])
def test_read_mock_animated_images_and_errors(http_v3_runtime, monkeypatch, subtests, vision):
    runtime = http_v3_runtime
    for format, name in (("GIF", "animated.gif"), ("WEBP", "animated.webp")):
        output = io.BytesIO()
        Image.new("RGB", (7, 5), (17, 34, 51)).save(output, format=format, save_all=True,
            append_images=[Image.new("RGB", (7, 5), (255, 0, 0))], duration=100, loop=0, lossless=True)
        (runtime.home / name).write_bytes(output.getvalue())
    (runtime.home / "corrupt.png").write_bytes(b"not an image")
    cases = [
        ("动态图取首帧", {"path": "animated.gif"}, {"kind": "image", "mime_type": "image/png", "width": 7, "height": 5, "frame": 0}),
        ("另一格式动态图取首帧", {"path": "animated.webp"}, {"kind": "image", "mime_type": "image/png", "width": 7, "height": 5, "frame": 0}),
        ("损坏图片", {"path": "corrupt.png"}, {"error": "invalid_image"}),
        ("图片文件缺失", {"path": "missing.png"}, {"error": "invalid_image"}),
        ("图片批量目标字符限制", {"targets": [{"path": "animated.gif", "max_chars": 1}]}, {"error": "invalid_image_parameters"}),
    ]
    scenario = "test_read_animated_contract"
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [*[ToolCall("read", json.dumps(arguments)) for _, arguments, _ in cases], Finish("tool_calls")],
        1: [Content("动态图和错误返回验收完成。"), Finish("stop")],
    })
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, scenario, scenario, model_id="kimi-k2.6" if vision else "mock-model")
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    results = sorted((item for item in _records(runtime, run["run_id"]) if item["record_type"] == "tool_result_committed"), key=lambda item: item["ref"])
    requests = runtime.mock_state.snapshot()["requests"]
    assert len(requests) == 2 and len(results) == len(cases) and runtime.mock_state.errors == 0
    for (case, _, expected), result in zip(cases, results):
        with subtests.test(case=case, vision=vision):
            payload = json.loads(result["output"])
            for key, value in (expected if vision else {"error": "vision_unsupported"}).items():
                assert (payload[key]["type"] if key == "error" else payload[key]) == value
    images = [base64.b64decode(block["image_url"]["url"].split(";base64,", 1)[1]) for message in requests[1]["messages"] if isinstance(message.get("content"), list) for block in message["content"] if block["type"] == "image_url"]
    assert len(images) == (2 if vision else 0)
    for data in images:
        with Image.open(io.BytesIO(data)) as image:
            assert image.size == (7, 5) and image.convert("RGB").getpixel((0, 0)) == (17, 34, 51)


def test_grep_mock_timeout_stops_native_process(http_v3_runtime, monkeypatch):
    runtime = http_v3_runtime
    executable = shutil.which("rg")
    if executable is None:
        pytest.skip("ripgrep is not installed")
    (runtime.home / "file.txt").write_text("needle\n", encoding="utf-8")
    now = [1000.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    for module in (common, ripgrep, search_files):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(ripgrep, "_resolve_ripgrep_executable", lambda: Path(executable))
    original_popen = ripgrep.subprocess.Popen
    processes = []

    def popen(argv, **kwargs):
        process = original_popen(argv, **kwargs)
        processes.append(process)
        now[0] += 301
        return process

    monkeypatch.setattr(ripgrep.subprocess, "Popen", popen)
    scenario = "test_grep_timeout_contract"
    monkeypatch.setitem(SCENARIOS, scenario, {
        0: [ToolCall("grep", '{"pattern":"needle","path":"file.txt"}'), Finish("tool_calls")],
        1: [Content("超时清理验收完成。"), Finish("stop")],
    })
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, scenario, scenario)
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    result = next(item for item in _records(runtime, run["run_id"]) if item["record_type"] == "tool_result_committed")
    assert json.loads(result["output"])["error"]["type"] == "ripgrep_timeout"
    assert len(processes) == 1 and processes[0].poll() is not None
    requests = runtime.mock_state.snapshot()["requests"]
    assert len(requests) == 2 and runtime.mock_state.errors == 0
    assert next(item["content"] for item in requests[1]["messages"] if item["role"] == "tool") == result["output"]
