from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any, Dict, List

from backend.core.home import resolve_chattree_home


JOURNAL_VERSION = 1
_CONTEXT_KEYS = {
    "run_id",
    "conversation_id",
    "kind",
    "event_index",
    "type",
    "event_type",
}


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
        payload = self._payload(event)
        event_index = int(event["event_index"])
        state = self._state_by_path.get(path)
        if state is None and path.exists():
            self._read(path, conversation_id, run_id)
            state = self._state_by_path[path]
        is_new = state is None
        if state is None:
            if event_index != 0:
                raise ValueError("run journal must start at event_index 0")
            kind = str(payload.get("kind") or "")
            if not kind:
                raise ValueError("run journal header requires kind")
            raw_target_node_id = payload.get("target_node_id")
            if raw_target_node_id in (None, ""):
                target_node_id = None
            elif isinstance(raw_target_node_id, str):
                target_node_id = raw_target_node_id
            else:
                raise ValueError("run journal header target_node_id must be non-empty")
            header: dict[str, Any] = {"v": JOURNAL_VERSION, "kind": kind}
            if target_node_id is not None:
                header["target_node_id"] = target_node_id
            current_target = target_node_id
            terminal = False
            expected_index = 0
            state = {
                "header": header,
                "current_target": current_target,
                "next_index": 0,
                "terminal_row": None,
            }
        else:
            current_target = state["current_target"]
            terminal = state["terminal_row"] is not None
            expected_index = int(state["next_index"])
        if terminal:
            raise ValueError("run journal already has a terminal event")
        if event_index != expected_index:
            raise ValueError(
                f"run journal expected event_index {expected_index}, got {event_index}"
            )
        row = self._encode_row(event_index, payload, current_target)
        if is_new:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(self._json(header) + "\n" + self._json(row) + "\n")
        else:
            with path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(self._json(row) + "\n")
        if row[1] == "run_target_bound":
            state["current_target"] = str(row[2].get("target_node_id") or "") or None
        state["next_index"] = event_index + 1
        if row[1] == "run_finished":
            state["terminal_row"] = row
        self._state_by_path[path] = state

    def append_terminal_event(
        self,
        conversation_id: str,
        run_id: str,
        event: Dict[str, Any],
    ) -> None:
        payload = self._payload(event)
        if str(payload.get("type") or payload.get("event_type") or "") != "run_finished":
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
                    int(terminal_row[0]) == int(event["event_index"])
                    and terminal_row
                    == self._encode_row(
                        int(event["event_index"]),
                        payload,
                        state["current_target"],
                    )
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

    def canonical_event(
        self,
        event_index: int,
        payload: dict[str, Any],
        target_node_id: str | None,
    ) -> list[Any]:
        return self._encode_row(event_index, payload, target_node_id)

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
        if (
            not isinstance(header, dict)
            or header.get("v") != JOURNAL_VERSION
            or not isinstance(header.get("kind"), str)
            or not header["kind"]
            or set(header) - {"v", "kind", "target_node_id"}
        ):
            raise ValueError("unsupported or invalid run journal header")
        target = str(header.get("target_node_id") or "") or None
        if "target_node_id" in header and (
            not isinstance(header["target_node_id"], str)
            or not header["target_node_id"]
        ):
            raise ValueError("run journal header target_node_id must be non-empty")
        events: list[dict[str, Any]] = []
        terminal_seen = False
        terminal_row: list[Any] | None = None
        for expected_index, row in enumerate(decoded[1:]):
            if (
                not isinstance(row, list)
                or len(row) != 3
                or not isinstance(row[0], int)
                or not isinstance(row[1], str)
                or not row[1]
                or not isinstance(row[2], dict)
            ):
                raise ValueError(f"invalid run journal row at event {expected_index}")
            if row[0] != expected_index:
                raise ValueError(
                    f"run journal expected event_index {expected_index}, got {row[0]}"
                )
            if terminal_seen:
                raise ValueError("run journal terminal event is not last")
            event_type = row[1]
            data = dict(row[2])
            if event_type == "run_target_bound":
                target = str(data.get("target_node_id") or "") or None
            payload = self._decode_payload(
                event_type,
                data,
                event_index=expected_index,
                run_id=run_id,
                conversation_id=conversation_id,
                kind=header["kind"],
                target_node_id=target,
            )
            terminal_seen = event_type == "run_finished"
            if terminal_seen:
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
            "next_index": len(events),
            "terminal_row": terminal_row,
        }
        return header, events

    def _encode_row(
        self,
        event_index: int,
        payload: dict[str, Any],
        current_target: str | None,
    ) -> list[Any]:
        event_type = str(payload.get("event_type") or payload.get("type") or "")
        status = str(payload.get("status") or "")
        current_run_id = str(payload.get("run_id") or "")
        current_conversation_id = str(payload.get("conversation_id") or "")
        data = dict(payload)
        if event_type in {"reasoning", "reasoning_delta"} or (
            not event_type and status == "reasoning"
        ):
            event_type = "reasoning_delta"
            data["text"] = str(
                payload.get("reasoning")
                or payload.get("content")
                or payload.get("text")
                or ""
            )
            data.pop("reasoning", None)
            data.pop("content", None)
            data.pop("status", None)
        elif event_type in {"process_content", "content_delta", "text"} or (
            not event_type
            and status == "content"
            and payload.get("content") is not None
        ):
            event_type = "content_delta"
            data["text"] = str(payload.get("content") or payload.get("text") or "")
            data.pop("content", None)
            data.pop("status", None)
        elif not event_type:
            event_type = status or "event"
        for key in _CONTEXT_KEYS:
            data.pop(key, None)
        if event_type != "run_anchor_bound":
            data.pop("anchor_node_id", None)
        if event_type != "run_target_bound" or data.get("target_node_id") == current_target:
            data.pop("target_node_id", None)
        data = self._strip_current_context(
            data,
            run_id=current_run_id,
            conversation_id=current_conversation_id,
            target_node_id=current_target,
        )
        data = self._compact(
            data,
            preserve_null=event_type
            in {"run_cancellation_parent_updated", "run_target_bound"},
        )
        if event_type in {"reasoning_delta", "content_delta"} and not data.get("text"):
            raise ValueError("empty text delta cannot be journaled")
        return [event_index, event_type, data]

    @classmethod
    def _strip_current_context(
        cls,
        value: Any,
        *,
        run_id: str,
        conversation_id: str,
        target_node_id: str | None,
    ) -> Any:
        if isinstance(value, dict):
            stripped: dict[str, Any] = {}
            for key, item in value.items():
                if key == "tokens_used" and item == 0:
                    continue
                if key == "status" and item == "content":
                    continue
                if key == "run_id" and str(item or "") == run_id:
                    continue
                if key == "conversation_id" and str(item or "") == conversation_id:
                    continue
                if key == "node_id" and str(item or "") in {
                    run_id,
                    str(target_node_id or ""),
                }:
                    continue
                stripped[key] = cls._strip_current_context(
                    item,
                    run_id=run_id,
                    conversation_id=conversation_id,
                    target_node_id=target_node_id,
                )
            return stripped
        if isinstance(value, list):
            return [
                cls._strip_current_context(
                    item,
                    run_id=run_id,
                    conversation_id=conversation_id,
                    target_node_id=target_node_id,
                )
                for item in value
            ]
        return value

    @classmethod
    def _compact(cls, value: Any, *, preserve_null: bool = False) -> Any:
        if isinstance(value, dict):
            compacted = {
                key: cls._compact(item, preserve_null=preserve_null)
                for key, item in value.items()
                if preserve_null or item is not None
            }
            return {
                key: item
                for key, item in compacted.items()
                if item not in ("", [], {}) and (preserve_null or item is not None)
            }
        if isinstance(value, list):
            items = [cls._compact(item, preserve_null=preserve_null) for item in value]
            return [
                item
                for item in items
                if item not in ("", [], {}) and (preserve_null or item is not None)
            ]
        return value

    @staticmethod
    def _decode_payload(
        event_type: str,
        data: dict[str, Any],
        *,
        event_index: int,
        run_id: str,
        conversation_id: str,
        kind: str,
        target_node_id: str | None,
    ) -> dict[str, Any]:
        if event_type == "reasoning_delta":
            payload: dict[str, Any] = {
                "event_type": "reasoning",
                "status": "reasoning",
                "content": str(data.pop("text")),
                **data,
            }
        elif event_type == "content_delta":
            payload = {
                "status": "content",
                "content": str(data.pop("text")),
                **data,
            }
        else:
            payload = {"type": event_type, "event_type": event_type, **data}
        payload.update({
            "run_id": run_id,
            "conversation_id": conversation_id,
            "kind": kind,
            "target_node_id": target_node_id,
            "event_index": event_index,
        })
        return payload

    @staticmethod
    def _payload(event: dict[str, Any]) -> dict[str, Any]:
        payload = event.get("payload")
        return dict(payload) if isinstance(payload, dict) else dict(event)

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
