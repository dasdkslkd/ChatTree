from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from . import common
from .common import CodeWorkspace


def _matches_excluded_glob(
    path: Path,
    root: Path,
    exclude_globs: List[str],
    *,
    workspace: Optional[CodeWorkspace] = None,
) -> bool:
    if not exclude_globs:
        return False
    return any(
        common._matches_glob(
            path,
            pattern,
            workspace=workspace,
            root=root,
            recursive_basename=True,
        )
        for pattern in exclude_globs
    )


def _iter_glob_candidates(
    root: Path,
    patterns: List[str],
    workspace: CodeWorkspace,
    *,
    exclude_globs: List[str],
    include_hidden: bool,
    respect_gitignore: bool,
    ignore_matcher: "common._GitIgnoreMatcher",
    deadline: float,
) -> Iterable[Path]:
    patterns = common._normalize_glob_patterns([common._glob_for_search_root(workspace, root, pattern) for pattern in patterns])
    exclude_globs = common._normalize_glob_patterns([
        common._glob_for_search_root(workspace, root, pattern)
        for pattern in exclude_globs
    ])
    max_depth = (
        None
        if any("**" in pattern for pattern in patterns)
        else max(len(pattern.split("/")) for pattern in patterns)
    )
    scan_roots = common._glob_scan_roots(
        root, patterns, workspace, exclude_globs=exclude_globs,
        include_hidden=include_hidden, respect_gitignore=respect_gitignore,
        ignore_matcher=ignore_matcher, deadline=deadline,
    )
    for scan_root in scan_roots:
        if scan_root != root and any(common._matches_glob(scan_root, pattern, root=root) for pattern in patterns):
            yield scan_root
        for current, dirnames, filenames in os.walk(scan_root, topdown=True):
            common._check_search_deadline(deadline)
            current_path = Path(current)
            kept_dirs: List[str] = []
            for names, is_dir in ((dirnames, True), (filenames, False)):
                for name in names:
                    common._check_search_deadline(deadline)
                    candidate = current_path / name
                    try:
                        resolved = candidate.resolve()
                        depth = len(resolved.relative_to(root).parts)
                        if not workspace.is_visible(resolved):
                            continue
                        if common._should_skip_python_path(
                            resolved,
                            root,
                            hidden=include_hidden,
                            no_ignore=respect_gitignore is False,
                            ignore_matcher=ignore_matcher,
                        ):
                            continue
                        if any(
                            common._matches_glob(
                                resolved,
                                pattern,
                                root=root,
                            )
                            for pattern in exclude_globs
                        ):
                            continue
                    except (OSError, ValueError):
                        continue
                    if is_dir and (
                        max_depth is None
                        or depth < max_depth
                    ):
                        kept_dirs.append(name)
                    if any(
                        common._matches_glob(
                            resolved,
                            pattern,
                            root=root,
                        )
                        for pattern in patterns
                    ):
                        yield resolved
            dirnames[:] = kept_dirs


def _grep_files_python(
    *,
    workspace: CodeWorkspace,
    root: Path,
    pattern: str,
    glob: str,
    limit: int,
    offset: int,
    fixed_strings: bool,
    ignore_case: bool,
    multiline: bool,
    no_ignore: bool,
    hidden: bool,
    before_context: int,
    after_context: int,
    output: str,
    exclude_globs: List[str],
    deadline: float,
    event_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    flags = re.IGNORECASE if ignore_case else 0
    try:
        compiled = re.compile(re.escape(pattern) if fixed_strings else pattern, flags)
    except re.error as exc:
        return {"error": {"type": "invalid_query", "message": f"invalid regex: {exc}"}}
    ignore_matcher = common._GitIgnoreMatcher.for_root(root, workspace)
    matches: List[Dict[str, Any]] = []
    match_index_by_line: dict[tuple[str, int], int] = {}
    files: List[str] = []
    counts: List[Dict[str, Any]] = []
    matched_files: set[str] = set()
    skipped_files: List[str] = []
    searched_files = 0
    page_end = offset + limit
    truncated = False
    stop_search = False
    last_progress_at = 0.0

    def emit_progress(*, force: bool = False) -> None:
        nonlocal last_progress_at
        now = time.monotonic()
        if not force and now - last_progress_at < 0.5:
            return
        last_progress_at = now
        common._emit_tool_observation(
            event_sink,
            "tool_progress",
            status="running",
            progress={
                "phase": "scan",
                "engine": "python",
                "root": workspace.relative(root),
                "searched_files": searched_files,
                "matched_files": len(matched_files),
                "matches": len(matches),
            },
        )

    emit_progress(force=True)
    search_glob = common._glob_for_search_root(workspace, root, glob, recursive_basename=True)
    search_excludes = [common._glob_for_search_root(workspace, root, item, recursive_basename=True) for item in exclude_globs]
    candidates = [root] if root.is_file() else _iter_glob_candidates(
        root, [search_glob], workspace, exclude_globs=search_excludes,
        include_hidden=hidden, respect_gitignore=not no_ignore,
        ignore_matcher=ignore_matcher, deadline=deadline,
    )
    for file_path in candidates:
        common._check_search_deadline(deadline)
        resolved = file_path.resolve()
        if (
            not resolved.is_file()
            or not workspace.is_visible(resolved)
            or not common._matches_glob(resolved, glob, workspace=workspace, root=root, recursive_basename=True)
            or common._should_skip_python_path(resolved, root, hidden=hidden, no_ignore=no_ignore, ignore_matcher=ignore_matcher)
            or _matches_excluded_glob(resolved, root, exclude_globs, workspace=workspace)
        ):
            continue
        relative = workspace.relative(resolved)
        searched_files += 1
        emit_progress()
        try:
            _, text = common._decode_search_text(resolved.read_bytes())
        except UnicodeError:
            skipped_files.append(relative)
            continue
        lines = text.splitlines()
        file_match_count = 0
        if multiline:
            matching_ranges = []
            for match in compiled.finditer(text):
                start = text.count("\n", 0, match.start())
                end = text.count("\n", 0, max(match.start(), match.end() - 1))
                if matching_ranges and start <= matching_ranges[-1][1]:
                    matching_ranges[-1] = (matching_ranges[-1][0], max(end, matching_ranges[-1][1]))
                else:
                    matching_ranges.append((start, end))
        else:
            matching_ranges = ((index, index) for index, line in enumerate(lines) if compiled.search(line) is not None)
        for index, end_index in matching_ranges:
            common._check_search_deadline(deadline)
            file_match_count += 1
            matched_files.add(relative)
            if output == "files":
                files.append(relative)
                if len(files) > page_end:
                    truncated = True
                    stop_search = True
                break
            if output != "content":
                continue
            start = max(0, index - before_context)
            stop = min(len(lines), end_index + after_context + 1)
            for context_index in range(start, stop):
                if index < context_index <= end_index:
                    continue
                key = (relative, context_index + 1)
                entry = {
                    "path": relative,
                    "line": context_index + 1,
                    "text": "\n".join(lines[index:end_index + 1]) if context_index == index else lines[context_index],
                    "type": "match" if context_index == index else "context",
                }
                existing_index = match_index_by_line.get(key)
                if existing_index is not None:
                    if entry["type"] == "match":
                        matches[existing_index] = entry
                    continue
                match_index_by_line[key] = len(matches)
                matches.append(entry)
                if len(matches) > page_end:
                    truncated = True
                    stop_search = True
                    break
            if stop_search:
                break
        if output == "count" and file_match_count:
            counts.append({"path": relative, "count": file_match_count})
            if len(counts) > page_end:
                truncated = True
                stop_search = True
        if stop_search:
            break

    common._check_search_deadline(deadline)
    emit_progress(force=True)
    if output == "files":
        result_key, results = "files", files
    elif output == "count":
        result_key, results = "counts", counts
    else:
        result_key, results = "matches", matches
    page = results[offset:offset + limit]
    truncated = truncated or offset + limit < len(results)
    return {
        "pattern": pattern,
        "output": output,
        result_key: page,
        "count": len(page),
        "searched_files": searched_files,
        "skipped_files": skipped_files,
        "truncated": truncated,
        "next_offset": offset + len(page) if truncated else None,
        "engine": "python",
    }
