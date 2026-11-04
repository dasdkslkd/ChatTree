from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, List

from . import common
from .common import CodeWorkspace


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
