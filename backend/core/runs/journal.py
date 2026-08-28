from __future__ import annotations

import contextlib
import json
from copy import deepcopy
from pathlib import Path
from typing import Any, Dict, List

from backend.core.home import resolve_chattree_home
from .events import (
    RUN_JOURNAL_SCHEMA_VERSION,
    RunEventSequence,
    decode_event_row,
    encode_event_row,
    validate_journal_header,
)


JOURNAL_VERSION = RUN_JOURNAL_SCHEMA_VERSION


class RunJournal:
    """Strict compact JSONL codec for one active run timeline."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = (
            Path(root)
            if root is not None
            else resolve_chattree_home() / "conversations"
        )
        self._state_by_path: dict[Path, dict[str, Any]] = {}

    def _path_for(self, conversation_id: str, run_id: str) -> Path:
        safe_conversation = conversation_id.replace("/", "_").replace("\\", "_")
        safe_run = run_id.replace("/", "_").replace("\\", "_")
        return self.root / safe_conversation / "runs" / f"{safe_run}.jsonl"

    def append_event(
        self,
        conversation_id: str,
        run_id: str,
        event: Dict[str, Any],
    ) -> None:
        path = self._path_for(conversation_id, run_id)
        payload = dict(event)
        state = self._state_by_path.get(path)
        if state is None and path.exists():
            self._read(path, conversation_id, run_id)
            state = self._state_by_path[path]
        if state is None:
            raise ValueError("run journal header must be created before events")
        row = encode_event_row(payload)
        sequence = deepcopy(state["sequence"])
        sequence.append(row)
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(self._json(row) + "\n")
        if row[1] == "run_target_bound":
            state["current_target"] = str(row[2].get("target_node_id") or "") or None
        state["sequence"] = sequence
        if row[1] == "run_finished":
            state["terminal_row"] = row
        self._state_by_path[path] = state

    def create_journal(
        self,
        conversation_id: str,
        run_id: str,
        header: Dict[str, Any],
    ) -> None:
        path = self._path_for(conversation_id, run_id)
        validate_journal_header(header)
        if path.exists() or path in self._state_by_path:
            raise ValueError(f"run journal already exists for {run_id}")
        stored_header = dict(header)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="\n") as fh:
            fh.write(self._json(stored_header) + "\n")
        self._state_by_path[path] = {
            "header": stored_header,
            "current_target": stored_header.get("target_node_id"),
            "sequence": RunEventSequence(kind=str(stored_header["kind"])),
            "terminal_row": None,
        }

    def append_terminal_event(
        self,
        conversation_id: str,
        run_id: str,
        event: Dict[str, Any],
    ) -> None:
        payload = dict(event)
        if payload.get("event_type") != "run_finished":
            raise ValueError("terminal journal event must be run_finished")
        path = self._path_for(conversation_id, run_id)
        if path.exists():
            state = self._state_by_path.get(path)
            if state is None:
                self._read(path, conversation_id, run_id)
                state = self._state_by_path[path]
            terminal_row = state["terminal_row"]
            if terminal_row is not None:
                if (
                    int(terminal_row[0]) == int(payload["event_index"])
                    and terminal_row
                    == encode_event_row(payload)
                ):
                    return
                raise ValueError("conflicting terminal journal event")
        self.append_event(conversation_id, run_id, event)

    def read_events(self, conversation_id: str, run_id: str) -> List[Dict[str, Any]]:
        path = self._path_for(conversation_id, run_id)
        if not path.exists():
            return []
        return self._read(path, conversation_id, run_id)[1]

    def read_timeline(
        self,
        conversation_id: str,
        run_id: str,
    ) -> tuple[dict[str, Any], List[Dict[str, Any]], str | None]:
        path = self._path_for(conversation_id, run_id)
        if not path.exists():
            raise FileNotFoundError(path)
        header, events = self._read(path, conversation_id, run_id)
        return header, events, self._state_by_path[path]["current_target"]

    def delete_journal(self, conversation_id: str, run_id: str) -> None:
        path = self._path_for(conversation_id, run_id)
        self._state_by_path.pop(path, None)
        with contextlib.suppress(FileNotFoundError):
            path.unlink()

    def list_run_files(self) -> List[Path]:
        files: List[Path] = []
        for runs_dir in self.root.glob("*/runs"):
            files.extend(runs_dir.glob("*.jsonl"))
        return sorted(files)

    def _read(
        self,
        path: Path,
        conversation_id: str,
        run_id: str,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        raw = path.read_bytes()
        parts = raw.split(b"\n")
        has_final_lf = bool(parts and parts[-1] == b"")
        lines = parts[:-1] if has_final_lf else parts
        decoded: list[Any] = []
        for position, line in enumerate(lines):
            if line.endswith(b"\r"):
                raise ValueError(f"run journal requires LF at line {position + 1}")
            complete = position < len(lines) - 1 or has_final_lf
            try:
                decoded.append(json.loads(line.decode("utf-8")))
            except (UnicodeDecodeError, json.JSONDecodeError):
                if position == len(lines) - 1 and not complete:
                    prefix = b"\n".join(lines[:position])
                    path.write_bytes(prefix + (b"\n" if prefix else b""))
                    break
                raise ValueError(f"invalid run journal JSON at line {position + 1}")
            if not complete:
                raise ValueError(f"unterminated run journal row at line {position + 1}")
        if not decoded:
            raise ValueError("run journal header is missing")
        header = decoded[0]
        if not isinstance(header, dict):
            raise ValueError("unsupported or invalid run journal header")
        validate_journal_header(header)
        target = str(header.get("target_node_id") or "") or None
        if "target_node_id" in header and (
            not isinstance(header["target_node_id"], str)
            or not header["target_node_id"]
        ):
            raise ValueError("run journal header target_node_id must be non-empty")
        events: list[dict[str, Any]] = []
        sequence = RunEventSequence(kind=str(header["kind"]))
        terminal_row: list[Any] | None = None
        for expected_index, row in enumerate(decoded[1:]):
            sequence.append(row)
            payload = decode_event_row(row)
            event_type = payload["event_type"]
            if event_type == "run_target_bound":
                target = str(payload.get("target_node_id") or "") or None
            if event_type == "run_finished":
                terminal_row = row
            events.append({
                "run_id": run_id,
                "event_index": expected_index,
                "payload": payload,
                "created_at": None,
            })
        self._state_by_path[path] = {
            "header": header,
            "current_target": target,
            "sequence": sequence,
            "terminal_row": terminal_row,
        }
        return header, events

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
