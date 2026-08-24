from __future__ import annotations


HOUSEKEEPING_TOOL_NAMES = frozenset({"memory"})


def is_housekeeping_tool(name: str) -> bool:
    return str(name or "") in HOUSEKEEPING_TOOL_NAMES
