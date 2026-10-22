import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.core.tools.code import CodeToolConfig, ListFilesTool, SearchFilesTool
from backend.core.tools.code import common, list_files, python_fallback, ripgrep, search_files


def execute(tool, **kwargs):
    return json.loads(asyncio.run(tool.execute(**kwargs)))


@pytest.fixture
def engine(request, monkeypatch):
    executable = shutil.which("rg")
    if executable is None:
        pytest.skip("ripgrep is not installed")
    monkeypatch.setattr(ripgrep, "_resolve_ripgrep_executable", lambda: Path(executable))
    return "rg"


def config(root):
    return CodeToolConfig.from_dict({"workspace_roots": [str(root)]})


def test_default_search_budget_is_five_minutes(tmp_path):
    assert config(tmp_path).command_timeout_seconds == 300
    assert CodeToolConfig(workspace_roots=[tmp_path], protected_paths=[]).command_timeout_seconds == 300


@pytest.mark.parametrize("output", ["files", "content", "count"])
def test_grep_native_page_does_not_preload_or_walk_unmatched_files(tmp_path, monkeypatch, engine, output):
    for index in range(5):
        (tmp_path / f"match-{index}.txt").write_text("needle\n" * 7, encoding="utf-8")
    (tmp_path / "noise").mkdir()
    for index in range(64):
        (tmp_path / "noise" / f"file-{index}.txt").write_text("irrelevant\n", encoding="utf-8")
    original_read, original_popen = Path.read_bytes, ripgrep.subprocess.Popen
    reads, processes = [], []

    def read(path):
        if path.is_relative_to(tmp_path):
            assert path.parent != tmp_path / "noise"
            reads.append(path)
        return original_read(path)

    def popen(argv, **kwargs):
        assert reads == []
        process = original_popen(argv, **kwargs)
        processes.append(process)
        return process

    def unexpected_walk(*args, **kwargs):
        pytest.fail("A full native result page must not start an encoding scan")

    monkeypatch.setattr(Path, "read_bytes", read)
    monkeypatch.setattr(ripgrep.subprocess, "Popen", popen)
    monkeypatch.setattr(python_fallback, "_iter_glob_candidates", unexpected_walk)
    result = execute(SearchFilesTool(config(tmp_path)), pattern="needle", output=output, limit=2, offset=1, respect_gitignore=False)
    assert result["engine"] == engine
    assert result["count"] == 2
    assert result["truncated"] is True
    assert result["next_offset"] == 3
    assert 1 <= len(reads) <= 4
    assert all(process.poll() is not None for process in processes)
    if output == "count":
        assert all(item["count"] == 7 for item in result["counts"])


@pytest.mark.parametrize("output", ["files", "content", "count"])
def test_grep_decoded_page_stops_reading_remaining_candidates(tmp_path, monkeypatch, engine, output):
    paths = [tmp_path / f"legacy-{index}.txt" for index in range(5)]
    for path in paths:
        path.write_bytes(("编码自适应搜索，包含中文内容与重复匹配。\n" * 7).encode("gbk"))
    tail = tmp_path / "irrelevant.txt"
    tail.write_text("irrelevant", encoding="utf-8")
    original_read = Path.read_bytes
    reads = []

    def read(path):
        if path.is_relative_to(tmp_path):
            assert path != tail
            reads.append(path)
        return original_read(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    monkeypatch.setattr(python_fallback, "_iter_glob_candidates", lambda *args, **kwargs: iter([*paths, tail]))
    result = execute(SearchFilesTool(config(tmp_path)), pattern="编码自适应搜索", output=output, limit=2, offset=1)
    assert result["engine"] == engine
    assert result["count"] == 2
    assert result["truncated"] is True
    assert result["next_offset"] == 3
    assert 1 <= len(reads) <= 4
    if output == "count":
        assert all(item["count"] == 7 for item in result["counts"])


def test_fixed_prefix_avoids_python_resolution_of_unrelated_subtrees(tmp_path, monkeypatch, engine):
    for directory in ["unrelated/deep", "tmp/target/nested"]:
        (tmp_path / directory).mkdir(parents=True)
    for name in ["tmp/target/a.txt", "tmp/target/nested/b.txt", "unrelated/deep/noise.txt"]:
        (tmp_path / name).write_text("needle", encoding="utf-8")
    original_resolve, original_walk, original_popen = Path.resolve, os.walk, ripgrep.subprocess.Popen
    visited = []

    def resolve(path, *args, **kwargs):
        assert "unrelated" not in path.parts
        return original_resolve(path, *args, **kwargs)

    def walk(root, *args, **kwargs):
        visited.append(Path(root))
        assert Path(root) == tmp_path / "tmp/target"
        yield from original_walk(root, *args, **kwargs)

    def popen(argv, **kwargs):
        assert kwargs["cwd"] == str(tmp_path)
        assert argv[-1] == "tmp/target"
        return original_popen(argv, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    monkeypatch.setattr(python_fallback.os, "walk", walk)
    monkeypatch.setattr(ripgrep.subprocess, "Popen", popen)
    result = execute(ListFilesTool(config(tmp_path)), pattern="tmp/target/**/*", sort="path")
    assert result["files"] == ["tmp/target/a.txt", "tmp/target/nested/b.txt"]
    assert result["root"] == "."
    assert result["engine"] == engine
    assert result["scanned_entries"] == 2
    found = execute(SearchFilesTool(config(tmp_path)), pattern="needle", glob="tmp/target/**/*.txt", output="files")
    assert set(found["files"]) == set(result["files"])
    assert visited == [tmp_path / "tmp/target"]


def test_multiple_prefixes_keep_sort_pagination_and_directory_results(tmp_path, engine):
    for directory in ["a/deep", "b", "unrelated"]:
        (tmp_path / directory).mkdir(parents=True)
    for name in ["a/1.txt", "a/deep/2.txt", "b/3.txt", "unrelated/4.txt"]:
        (tmp_path / name).write_text("x", encoding="utf-8")
    tool = ListFilesTool(config(tmp_path))
    result = execute(tool, patterns=["b/*.txt", "a/**/*", "a/deep/*"], sort="path", limit=2, offset=1)
    assert result["files"] == ["a/deep/2.txt", "b/3.txt"]
    assert result["root"] == "."
    directories = execute(tool, patterns=["a/**", "b/*"], files_only=False, sort="path")
    assert directories["files"] == ["a", "a/1.txt", "a/deep", "a/deep/2.txt", "b/3.txt"]


@pytest.mark.parametrize("blocked", [".hidden", ".git", "ignored", "excluded"])
def test_narrowed_prefix_preserves_ancestor_filters(tmp_path, engine, blocked):
    (tmp_path / blocked / "nested").mkdir(parents=True)
    (tmp_path / blocked / "nested/secret.txt").write_text("needle", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    result = execute(ListFilesTool(config(tmp_path)), pattern=f"{blocked}/nested/**/*", exclude=["excluded"])
    assert result["files"] == []
    found = execute(SearchFilesTool(config(tmp_path)), pattern="needle", glob=f"{blocked}/nested/**/*.txt", exclude=["excluded"])
    assert found["files"] == []


def test_fixed_prefix_keeps_direct_pattern_depth(tmp_path, monkeypatch, engine):
    (tmp_path / "src/nested").mkdir(parents=True)
    (tmp_path / "src/top.py").write_text("x", encoding="utf-8")
    (tmp_path / "src/nested/deep.py").write_text("x", encoding="utf-8")
    original_popen = ripgrep.subprocess.Popen
    calls = []

    def popen(argv, **kwargs):
        calls.append(argv)
        return original_popen(argv, **kwargs)

    monkeypatch.setattr(ripgrep.subprocess, "Popen", popen)
    result = execute(ListFilesTool(config(tmp_path)), pattern="src/*.py")
    assert result["files"] == ["src/top.py"]
    assert result["scanned_entries"] == 1
    assert calls[0][-1] == "src"
    assert calls[0][calls[0].index("--max-depth") + 1] == "1"
    assert execute(ListFilesTool(config(tmp_path)), pattern="absent/nested/**/*")["files"] == []
    assert len(calls) == 1


@pytest.mark.parametrize("path,pattern", [(".", "src/branch/*.py"), ("src", "branch/*.py"), ("src/branch", "*.py")])
def test_narrowed_prefix_preserves_parent_file_ignore_rules(tmp_path, engine, path, pattern):
    branch = tmp_path / "src/branch"
    branch.mkdir(parents=True)
    (tmp_path / ".gitignore").write_text("src/branch/root-secret.py\n", encoding="utf-8")
    (tmp_path / "src/.gitignore").write_text("branch/parent-secret.py\n", encoding="utf-8")
    (branch / ".gitignore").write_text("inside-secret.py\n", encoding="utf-8")
    for name in ["keep.py", "root-secret.py", "parent-secret.py", "inside-secret.py"]:
        (branch / name).write_text("x", encoding="utf-8")
    result = execute(ListFilesTool(config(tmp_path)), path=path, pattern=pattern, sort="path")
    assert result["files"] == ["src/branch/keep.py"]
    found = execute(SearchFilesTool(config(tmp_path)), path=path, pattern="x", glob=pattern)
    assert found["files"] == result["files"]


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("filename", [".hidden.txt", "ignored.txt"])
def test_single_file_search_respects_visibility_flags(tmp_path, monkeypatch, native, filename):
    executable = shutil.which("rg") if native else None
    if native and executable is None:
        pytest.skip("ripgrep is not installed")
    monkeypatch.setattr(ripgrep, "_resolve_ripgrep_executable", lambda: Path(executable) if executable else None)
    (tmp_path / filename).write_text("needle", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    for include_hidden, respect_gitignore in [(False, True), (True, True), (False, False), (True, False)]:
        flags = {"include_hidden": include_hidden, "respect_gitignore": respect_gitignore}
        expected = [filename] if (include_hidden or not filename.startswith(".")) and (not respect_gitignore or filename != "ignored.txt") else []
        if native:
            listing = execute(ListFilesTool(config(tmp_path)), path=filename, pattern="*.txt", **flags)
            assert listing["files"] == expected
        found = execute(SearchFilesTool(config(tmp_path)), path=filename, pattern="needle", glob="*.txt", **flags)
        assert found["files"] == expected


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep is not installed")
def test_grep_prefix_does_not_treat_native_glob_alternatives_as_literal(tmp_path):
    for directory in ["src/a", "src/b"]:
        (tmp_path / directory).mkdir(parents=True)
        (tmp_path / directory / "file.txt").write_text("needle", encoding="utf-8")
    result = execute(SearchFilesTool(config(tmp_path)), pattern="needle", glob="src/{a,b}/*.txt")
    assert set(result["files"]) == {"src/a/file.txt", "src/b/file.txt"}


def test_python_grep_budget_expires_even_without_matches(tmp_path, monkeypatch):
    now = [1000.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    for module in [common, list_files, search_files]:
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(ripgrep, "_resolve_ripgrep_executable", lambda: None)

    def walk(*args, **kwargs):
        now[0] += 301
        yield str(tmp_path), [], ["irrelevant.txt"]

    monkeypatch.setattr(python_fallback.os, "walk", walk)
    result = execute(SearchFilesTool(config(tmp_path)), pattern="needle", glob="**/*.missing")
    assert result["error"]["type"] == "search_timeout"
    assert "files" not in result


@pytest.mark.parametrize("elapsed,success", [(150, True), (299, True), (301, False)])
def test_rg_keeps_full_five_minute_budget(tmp_path, monkeypatch, elapsed, success):
    from test_code_tools import FakePopen

    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    now = [1000.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    for module in [common, list_files, ripgrep]:
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(ripgrep, "_resolve_ripgrep_executable", lambda: tmp_path / "rg.exe")

    def popen(args, **kwargs):
        now[0] += elapsed
        return FakePopen(args, stdout_text="a.txt\n", **kwargs)

    monkeypatch.setattr(ripgrep.subprocess, "Popen", popen)
    result = execute(ListFilesTool(config(tmp_path)), pattern="*.txt")
    if success:
        assert result["files"] == ["a.txt"]
    else:
        assert result["error"]["type"] == "ripgrep_timeout"


def test_missing_executable_fails_without_python_scan(tmp_path, monkeypatch):
    now = [1000.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    for module in [common, list_files, ripgrep]:
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(ripgrep, "_resolve_ripgrep_executable", lambda: tmp_path / "rg.exe")

    def popen(*args, **kwargs):
        now[0] += 301
        raise FileNotFoundError

    monkeypatch.setattr(ripgrep.subprocess, "Popen", popen)
    result = execute(ListFilesTool(config(tmp_path)), pattern="**/*")
    assert result["error"]["type"] == "ripgrep_failed"


def test_prefix_cannot_follow_directory_symlink_outside_workspace(tmp_path, engine):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    try:
        (workspace / "linked").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Creating Windows symlinks requires permission")
        raise
    assert execute(ListFilesTool(config(workspace)), pattern="linked/**/*")["files"] == []


def test_rg_timeout_terminates_real_silent_child_without_pipe_deadlock(tmp_path, monkeypatch):
    original_popen = subprocess.Popen
    processes = []

    def popen(args, **kwargs):
        process = original_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(ripgrep, "_resolve_ripgrep_executable", lambda: tmp_path / "rg.exe")
    monkeypatch.setattr(ripgrep.subprocess, "Popen", popen)
    tool = ListFilesTool(CodeToolConfig.from_dict({"workspace_roots": [str(tmp_path)], "command_timeout_seconds": 1}))
    started = time.monotonic()
    try:
        result = execute(tool, pattern="**/*")
        assert result["error"]["type"] == "ripgrep_timeout"
        assert time.monotonic() - started < 5
        assert processes[0].poll() is not None
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()


@pytest.mark.parametrize("tool_class,params", [(ListFilesTool, {}), (SearchFilesTool, {"pattern": "needle"})])
def test_rg_execution_error_does_not_start_fallback(tmp_path, monkeypatch, tool_class, params):
    monkeypatch.setattr(ripgrep, "_resolve_ripgrep_executable", lambda: tmp_path / "rg.exe")

    def denied(*args, **kwargs):
        raise PermissionError("test launch failure")

    monkeypatch.setattr(ripgrep.subprocess, "Popen", denied)
    result = execute(tool_class(config(tmp_path)), **params)
    assert result["error"]["type"] == "ripgrep_failed"
