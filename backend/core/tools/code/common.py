from __future__ import annotations

import json
import locale
import os
import re
import stat
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass, replace
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from pathspec import GitIgnoreSpec

from ..base import BaseTool
from ..security.logical_sandbox import DEFAULT_PROTECTED_PATHS
from ...home import resolve_chattree_home
from ...runs.types import FINISHED_RUN_STATUSES


DEFAULT_CODE_WORKSPACE = Path("workspaces") / "default"
FINISHED_STATUS_VALUES = {status.value for status in FINISHED_RUN_STATUSES}
_PATH_LOCKS = tuple(threading.RLock() for _ in range(64))


def _project_root() -> Path:
    return Path(__file__).resolve().parents[4]


def default_code_workspace() -> Path:
    return resolve_chattree_home() / DEFAULT_CODE_WORKSPACE


class CodeToolError(ValueError):
    def __init__(self, error_type: str, message: str):
        super().__init__(message)
        self.error_type = error_type


def _json(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _error(error_type: str, message: str, **extra: Any) -> str:
    return _json({"error": {"type": error_type, "message": message, **extra}})


def _ripgrep_error(reason: str) -> str:
    if reason == "ripgrep_timeout":
        return _error("ripgrep_timeout", "ripgrep timed out; narrow path/glob or raise the tool timeout")
    if reason.startswith("ripgrep_failed:"):
        return _error("ripgrep_failed", reason.split(":", 1)[1])
    return _error("ripgrep_failed", reason)


def _tool_event_sink(kwargs: Dict[str, Any]) -> Optional[Callable[[Dict[str, Any]], None]]:
    runtime_context = kwargs.get("_runtime_context")
    if not isinstance(runtime_context, dict):
        return None
    sink = runtime_context.get("tool_event_sink")
    return sink if callable(sink) else None


def _file_observations(kwargs: Dict[str, Any]) -> Dict[str, str]:
    return (kwargs.get("_runtime_context") or {}).get("file_observations", {})


def _path_locks(paths: List[Path]) -> ExitStack:
    stack = ExitStack()
    for index in sorted({hash(str(path)) % len(_PATH_LOCKS) for path in paths}):
        stack.enter_context(_PATH_LOCKS[index])
    return stack


def _file_newline(path: Path) -> str:
    """Detect an existing file's line ending ("\r\n" or "\n"); new files default to "\n"."""
    try:
        with path.open("rb") as handle:
            sample = handle.read(8192)
    except OSError:
        return "\n"
    return "\r\n" if b"\r\n" in sample else "\n"


def _emit_tool_observation(
    sink: Optional[Callable[[Dict[str, Any]], None]],
    event_type: str,
    **payload: Any,
) -> None:
    if sink is None:
        return
    try:
        sink({"event_type": event_type, **payload})
    except Exception:
        # Tool observation must never change tool semantics.
        pass


def _decode_output(value: bytes | str | None, max_chars: int) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return _decode_output_bytes(value)[:max_chars]
    return value[:max_chars]


def _decode_output_bytes(value: bytes) -> str:
    try:
        decoded = value.decode("utf-8")
        if "\ufffd" not in decoded:
            return decoded
    except UnicodeDecodeError:
        pass

    detected_encoding = _detect_output_encoding(value)
    if detected_encoding:
        try:
            return value.decode(detected_encoding)
        except (LookupError, UnicodeDecodeError):
            pass

    preferred_encoding = locale.getpreferredencoding(False)
    if preferred_encoding:
        try:
            return value.decode(preferred_encoding)
        except (LookupError, UnicodeDecodeError):
            pass

    return value.decode("utf-8", errors="replace")


def _detect_output_encoding(value: bytes) -> Optional[str]:
    import chardet
    result = chardet.detect(value) or {}
    encoding = result.get("encoding")
    return str(encoding) if encoding else None


def _decode_search_text(value: bytes) -> tuple[str, str]:
    try:
        text = value.decode("utf-8-sig")
        if "\x00" not in text:
            return "utf-8", text
    except UnicodeDecodeError:
        pass
    # 单字节兼容编码的 ASCII 前缀不提供编码依据；含零字节时保留原始字节对齐。
    sample = value if b"\x00" in value else value.lstrip(bytes(range(128)))
    encoding = _detect_output_encoding(sample)
    if encoding is None:
        raise UnicodeError("Text encoding could not be identified")
    text = value.decode(encoding)
    if "\x00" in text:
        raise UnicodeError("Binary content is not searchable text")
    return encoding, text


def _shell_env() -> Dict[str, str]:
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    return env


@dataclass(frozen=True)
class CodeToolConfig:
    workspace_roots: List[Path]
    protected_paths: List[Path]
    unrestricted: bool = False
    command_timeout_seconds: int = 300
    shell_initial_wait_seconds: float = 900.0  # 15 分钟：命令超过此阈值未完成则自动后台化
    max_read_chars: int = 20000
    max_output_chars: int = 60000

    @classmethod
    def from_dict(cls, raw: Optional[Dict[str, Any]] = None) -> "CodeToolConfig":
        cfg = raw or {}
        roots = cfg.get("workspace_roots") or [default_code_workspace()]
        protected = cfg.get("protected_paths") or DEFAULT_PROTECTED_PATHS
        return cls(
            workspace_roots=[Path(root).expanduser().resolve() for root in roots],
            protected_paths=[Path(path) for path in protected],
            command_timeout_seconds=int(cfg.get("command_timeout_seconds", 300)),
            shell_initial_wait_seconds=float(cfg.get("shell_initial_wait_seconds", 900.0)),
            max_read_chars=int(cfg.get("max_read_chars", 20000)),
            max_output_chars=int(cfg.get("max_output_chars", 60000)),
        )

    @classmethod
    def for_workspace(
        cls,
        raw: Optional[Dict[str, Any]],
        workspace: Dict[str, Any],
        *,
        unrestricted: bool = False,
    ) -> "CodeToolConfig":
        cfg = dict(raw or {})
        cfg["workspace_roots"] = workspace.get("workspace_roots") or [workspace.get("cwd")]
        cfg["protected_paths"] = workspace.get("protected_paths") or cfg.get("protected_paths") or DEFAULT_PROTECTED_PATHS
        return replace(cls.from_dict(cfg), unrestricted=unrestricted)


class CodeWorkspace:
    def __init__(self, config: CodeToolConfig):
        self.config = config
        for root in self.config.workspace_roots:
            root.mkdir(parents=True, exist_ok=True)

    @property
    def default_root(self) -> Path:
        return self.config.workspace_roots[0]

    def resolve(self, path: str | os.PathLike[str] | None = ".") -> Path:
        raw = Path(str(path or ".")).expanduser()
        target = raw if raw.is_absolute() else self.default_root / raw
        return target.resolve()

    def relative(self, path: Path) -> str:
        root = self._containing_root(path)
        if root is None:
            return str(path)
        relative = path.relative_to(root)
        return "." if str(relative) == "." else relative.as_posix()

    def check_read(self, path: str | os.PathLike[str] | None = ".") -> Path:
        target = self.resolve(path)
        if self.config.unrestricted:
            return target
        self._check_contained(target)
        self._check_unprotected(target)
        return target

    def check_write(self, path: str | os.PathLike[str]) -> Path:
        target = self.resolve(path)
        if self.config.unrestricted:
            return target
        self._check_contained(target)
        self._check_unprotected(target)
        return target

    def is_visible(self, path: Path) -> bool:
        if self.config.unrestricted:
            return True
        try:
            self._check_contained(path)
            self._check_unprotected(path)
            return True
        except (CodeToolError, OSError):
            return False

    def _containing_root(self, target: Path) -> Optional[Path]:
        for root in self.config.workspace_roots:
            try:
                target.relative_to(root)
                return root
            except ValueError:
                continue
        return None

    def _check_contained(self, target: Path) -> None:
        if self._containing_root(target) is None:
            raise CodeToolError("invalid_path", f"path is outside workspace roots: {target}")

    def _check_unprotected(self, target: Path) -> None:
        root = self._containing_root(target)
        if root is None:
            raise CodeToolError("invalid_path", f"path is outside workspace roots: {target}")
        for protected in self.config.protected_paths:
            protected_target = protected if protected.is_absolute() else root / protected
            protected_target = protected_target.resolve()
            try:
                target.relative_to(protected_target)
            except ValueError:
                continue
            raise CodeToolError("protected_path", f"path is within protected path: {protected}")


class _CodeTool(BaseTool):
    def __init__(self, config: CodeToolConfig):
        self.workspace = CodeWorkspace(config)
        self.config = config


def _normalize_glob_patterns(patterns: List[str]) -> List[str]:
    expanded: List[str] = []
    for pattern in patterns:
        if not str(pattern).strip():
            continue
        normalized = _normalize_glob_pattern(pattern)
        alternatives = re.search(r"\{([^{}]+)\}", normalized)
        if alternatives is not None and "," in alternatives[1]:
            expanded.extend(_normalize_glob_patterns([
                normalized[:alternatives.start()] + item + normalized[alternatives.end():]
                for item in alternatives[1].split(",")
            ]))
        else:
            expanded.append(normalized)
    return expanded


def _normalize_glob_pattern(pattern: str) -> str:
    normalized = str(pattern or "").strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized or "*"


def _is_match_all_glob(pattern: str) -> bool:
    return _normalize_glob_pattern(pattern) in {"*", "**/*"}


def _glob_has_path_separator(pattern: str) -> bool:
    return "/" in _normalize_glob_pattern(pattern)


def _glob_for_search_root(
    workspace: Optional[CodeWorkspace], root: Path, pattern: str, *, recursive_basename: bool = False,
) -> str:
    normalized = _normalize_glob_pattern(pattern)
    if workspace is not None and not root.is_file() and not _is_match_all_glob(normalized):
        root_relative = workspace.relative(root).replace("\\", "/")
        if root_relative and root_relative != ".":
            prefix = root_relative.rstrip("/") + "/"
            if normalized == root_relative:
                normalized = "*"
            elif normalized.startswith(prefix):
                normalized = normalized[len(prefix):] or "*"
                if recursive_basename and "/" not in normalized:
                    return "/" + normalized
    if recursive_basename and "/" not in normalized:
        normalized = "**/" + normalized
    return normalized


def _check_search_deadline(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise CodeToolError("search_timeout", "File search timed out; narrow path/glob or raise the tool timeout")


def _glob_scan_roots(
    root: Path,
    patterns: List[str],
    workspace: CodeWorkspace,
    *,
    exclude_globs: List[str],
    include_hidden: bool,
    respect_gitignore: bool,
    ignore_matcher: "_GitIgnoreMatcher",
    deadline: float,
) -> List[Path]:
    # 固定目录前缀只收缩遍历范围；匹配、忽略规则及结果仍以原 root 为基准。
    candidates: set[Path] = set()
    for pattern in patterns:
        _check_search_deadline(deadline)
        prefix: List[str] = []
        for part in pattern.split("/")[:-1]:
            if any(char in part for char in "*?[{"):
                break
            prefix.append(part)
        candidate = root.joinpath(*prefix)
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if not resolved.is_relative_to(root) or not workspace.is_visible(resolved):
            continue
        if not candidate.is_dir():
            continue
        ancestors = [candidate, *candidate.parents]
        if any(path.is_symlink() for path in ancestors[:ancestors.index(root)]):
            continue
        if _should_skip_python_path(
            candidate, root, hidden=include_hidden, no_ignore=not respect_gitignore,
            ignore_matcher=ignore_matcher,
        ):
            continue
        if any(
            _matches_glob(path, pattern, root=root)
            for path in ancestors[:ancestors.index(root)]
            for pattern in exclude_globs
        ):
            continue
        candidates.add(candidate)
    roots: List[Path] = []
    for candidate in sorted(candidates, key=lambda path: (len(path.parts), path.as_posix())):
        if not any(candidate.is_relative_to(parent) for parent in roots):
            roots.append(candidate)
    return sorted(roots)


def _matches_glob(
    path: Path,
    pattern: str,
    *,
    workspace: Optional[CodeWorkspace] = None,
    root: Optional[Path] = None,
    recursive_basename: bool = False,
) -> bool:
    expanded = _normalize_glob_patterns([pattern])
    if expanded != [_normalize_glob_pattern(pattern)]:
        return any(_matches_glob(
            path, item, workspace=workspace, root=root, recursive_basename=recursive_basename,
        ) for item in expanded)
    normalized = (
        _glob_for_search_root(workspace, root, pattern, recursive_basename=recursive_basename)
        if workspace is not None and root is not None
        else _normalize_glob_pattern(pattern)
    )
    if recursive_basename and "/" not in normalized:
        normalized = f"**/{normalized}"
    search_root = root.parent if root is not None and root.is_file() else root
    candidates: List[tuple[str, ...]] = []
    if search_root is not None:
        try:
            candidates.append(path.relative_to(search_root).parts)
        except ValueError:
            pass
    if root is not None and root.is_file() and workspace is not None:
        candidates.append(tuple(workspace.relative(path).replace("\\", "/").split("/")))
    if not candidates:
        candidates.append((path.name,))
    pattern_parts = tuple(part for part in normalized.split("/") if part)

    for path_parts in candidates:
        states = [True]
        for part in pattern_parts:
            states.append(states[-1] and part == "**")
        for path_part in path_parts:
            next_states = [False]
            for index, pattern_part in enumerate(pattern_parts, start=1):
                if pattern_part == "**":
                    next_states.append(next_states[index - 1] or states[index])
                else:
                    next_states.append(states[index - 1] and fnmatch(path_part, pattern_part))
            states = next_states
        if states[-1]:
            return True
    return False


def _string_list(value: Any) -> List[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item)]


def _glob_payload(
    *,
    workspace: CodeWorkspace,
    root: Path,
    page: List[str],
    engine: str,
    sort: str,
    scanned_entries: int,
    observed_count: int,
    total_known: bool,
    truncated: bool,
    offset: int,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "root": workspace.relative(root),
        "files": page,
        "count": len(page),
        "total": observed_count if total_known else None,
        "total_known": total_known,
        "observed_count": observed_count,
        "truncated": truncated,
        "next_offset": offset + len(page) if truncated else None,
        "engine": engine,
        "sort": sort,
        "scanned_entries": scanned_entries,
    }
    return payload


def _should_skip_python_path(
    path: Path,
    root: Path,
    *,
    hidden: bool,
    no_ignore: bool,
    ignore_matcher: Optional["_GitIgnoreMatcher"],
) -> bool:
    if not hidden and _is_hidden_under(path, root):
        return True
    if not no_ignore and ignore_matcher is not None and ignore_matcher.matches(path):
        return True
    return False


def _is_hidden_under(path: Path, root: Path) -> bool:
    if path == root and path.is_file():
        root = root.parent
    try:
        relative = path.relative_to(root)
    except ValueError:
        relative = Path(path.name)
    if any(part.startswith(".") for part in relative.parts if part not in {"", "."}):
        return True
    return os.name == "nt" and any(
        candidate.stat().st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN
        for candidate in (path, *path.parents)[:len(relative.parts)]
    )


class _GitIgnoreMatcher:
    def __init__(self, root: Path):
        self.root = root
        self.patterns: Dict[Path, GitIgnoreSpec] = {}

    @classmethod
    def for_root(cls, root: Path, workspace: CodeWorkspace) -> "_GitIgnoreMatcher":
        workspace_root = workspace._containing_root(root) or workspace.default_root
        matcher = cls(workspace_root)
        git_dir = workspace_root / ".git"
        if git_dir.is_file():
            try:
                marker = git_dir.read_text(encoding="utf-8").strip()
                if marker.startswith("gitdir:"):
                    git_dir = (workspace_root / marker.split(":", 1)[1].strip()).resolve()
                    commondir = git_dir / "commondir"
                    if commondir.is_file():
                        git_dir = (
                            git_dir / commondir.read_text(encoding="utf-8").strip()
                        ).resolve()
            except (OSError, UnicodeDecodeError):
                pass
        lines: List[str] = []
        for ignore_file in (git_dir / "info" / "exclude", workspace_root / ".gitignore"):
            try:
                lines.extend(ignore_file.read_text(encoding="utf-8").splitlines())
            except (OSError, UnicodeDecodeError):
                pass
        matcher.patterns[workspace_root] = GitIgnoreSpec.from_lines(lines)
        return matcher

    def matches(self, path: Path) -> bool:
        try:
            parts = path.relative_to(self.root).parts
        except ValueError:
            return False
        path_is_dir = path.is_dir()
        for target_depth in range(1, len(parts) + 1):
            ignored = False
            for rule_depth in range(target_depth):
                rule_root = self.root.joinpath(*parts[:rule_depth])
                if rule_root not in self.patterns:
                    try:
                        lines = (rule_root / ".gitignore").read_text(
                            encoding="utf-8"
                        ).splitlines()
                    except (OSError, UnicodeDecodeError):
                        lines = []
                    self.patterns[rule_root] = GitIgnoreSpec.from_lines(lines)
                relative = Path(*parts[rule_depth:target_depth]).as_posix()
                if target_depth < len(parts) or path_is_dir:
                    relative += "/"
                result = self.patterns[rule_root].check_file(relative)
                if result.include is not None:
                    ignored = result.include
            if ignored:
                return True
        return False
