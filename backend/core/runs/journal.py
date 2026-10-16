from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any, Iterable

from backend.core.home import resolve_chattree_home
from .events import (
    RUN_JOURNAL_SCHEMA_VERSION,
    RunEventSequence,
    decode_record_row,
    encode_record_row,
)


JOURNAL_VERSION = RUN_JOURNAL_SCHEMA_VERSION


class RunJournal:
    """活动运行的 V3 权威 JSONL；完成提交后由协调者删除。"""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = (
            Path(root)
            if root is not None
            else resolve_chattree_home() / "conversations"
        )
        self._state_by_path: dict[Path, RunEventSequence] = {}
        self._lock = threading.RLock()

    def path_for(self, conversation_id: str, run_id: str) -> Path:
        safe_conversation = self._safe_id(conversation_id, "conversation_id")
        safe_run = self._safe_id(run_id, "run_id")
        return self.root / safe_conversation / "runs" / f"{safe_run}.jsonl"

    @staticmethod
    def open_stream() -> sqlite3.Connection:
        """实时回放的临时磁盘存储；规范日志仍是唯一恢复事实。"""
        stream = sqlite3.connect("", isolation_level=None, check_same_thread=False)
        stream.executescript(
            "PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;"
            "PRAGMA cache_size=-1024; PRAGMA temp_store=FILE;"
            "CREATE TABLE events (revision INTEGER PRIMARY KEY, payload TEXT NOT NULL);"
        )
        return stream

    @staticmethod
    def append_stream(stream: sqlite3.Connection, events: Iterable[dict[str, Any]]) -> None:
        stream.executemany(
            "INSERT INTO events (revision, payload) VALUES (?, ?)",
            ((event["stream_revision"], json.dumps(event, ensure_ascii=False)) for event in events),
        )

    @staticmethod
    def read_stream(
        stream: sqlite3.Connection, from_revision: int = 0, limit: int = -1,
    ) -> Iterable[dict[str, Any]]:
        for row in stream.execute(
            "SELECT payload FROM events WHERE revision >= ? ORDER BY revision LIMIT ?",
            (from_revision, limit),
        ):
            yield json.loads(row[0])

    def journal_key(self, conversation_id: str, run_id: str) -> str:
        path = self.path_for(conversation_id, run_id)
        return path.relative_to(self.root).as_posix()

    def create_journal(
        self,
        conversation_id: str,
        run_id: str,
        records: Iterable[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        path = self.path_for(conversation_id, run_id)
        with self._lock:
            if path.exists() or path in self._state_by_path:
                raise ValueError(f"run journal already exists for {run_id}")
            rows: list[list[Any]] = []
            sequence = RunEventSequence()
            with sequence.batch():
                for index, record in enumerate(records):
                    row = encode_record_row(index, record)
                    sequence.append(row)
                    rows.append(row)
            if not rows or rows[0][1] != "run_opened":
                raise ValueError("run journal must be created with run_opened")

            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = path.parent / f".{run_id}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
            try:
                with tmp_path.open("x", encoding="utf-8", newline="\n") as handle:
                    for row in rows:
                        handle.write(self._json(row) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, path)
                self._sync_directory(path.parent)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    tmp_path.unlink()
            self._state_by_path[path] = sequence
            return [decode_record_row(row) for row in rows]

    def append_record(
        self,
        conversation_id: str,
        run_id: str,
        record: dict[str, Any],
        *,
        durable: bool = False,
    ) -> dict[str, Any]:
        return self.append_records(
            conversation_id,
            run_id,
            [record],
            durable=durable,
        )[0]

    def append_records(
        self,
        conversation_id: str,
        run_id: str,
        records: Iterable[dict[str, Any]],
        *,
        durable: bool = False,
    ) -> list[dict[str, Any]]:
        path = self.path_for(conversation_id, run_id)
        with self._lock:
            sequence = self._state_by_path.get(path)
            if sequence is None:
                if not path.exists():
                    raise FileNotFoundError(path)
                self._read_rows(path)
                sequence = self._state_by_path[path]

            rows: list[list[Any]] = []
            with sequence.batch():
                for record in records:
                    row = encode_record_row(sequence.next_index, record)
                    sequence.append(row)
                    rows.append(row)
                if not rows:
                    return []
                with path.open("a", encoding="utf-8", newline="\n") as handle:
                    for row in rows:
                        handle.write(self._json(row) + "\n")
                    if durable:
                        handle.flush()
                        os.fsync(handle.fileno())
            return [decode_record_row(row) for row in rows]

    def flush(self, conversation_id: str, run_id: str) -> None:
        path = self.path_for(conversation_id, run_id)
        with self._lock, path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.flush()
            os.fsync(handle.fileno())

    def append_terminal_record(
        self,
        conversation_id: str,
        run_id: str,
        record: dict[str, Any],
    ) -> dict[str, Any]:
        if record.get("record_type", record.get("event_type")) != "run_finished":
            raise ValueError("terminal journal record must be run_finished")
        path = self.path_for(conversation_id, run_id)
        with self._lock:
            if path.exists():
                rows = self._read_rows(path)
                if rows and rows[-1][1] == "run_finished":
                    candidate = encode_record_row(int(rows[-1][0]), record)
                    if candidate == rows[-1]:
                        return decode_record_row(rows[-1])
                    raise ValueError("conflicting terminal journal record")
            return self.append_record(
                conversation_id,
                run_id,
                record,
                durable=True,
            )

    def read_rows(self, conversation_id: str, run_id: str) -> list[list[Any]]:
        path = self.path_for(conversation_id, run_id)
        with self._lock:
            if not path.exists():
                return []
            return self._read_rows(path)

    def read_records(
        self,
        conversation_id: str,
        run_id: str,
    ) -> list[dict[str, Any]]:
        return [decode_record_row(row) for row in self.read_rows(conversation_id, run_id)]

    def read_opened(self, conversation_id: str, run_id: str) -> dict[str, Any]:
        path = self.path_for(conversation_id, run_id)
        with self._lock, path.open("rb") as handle:
            line = handle.readline()
        if not line:
            raise ValueError("run journal is empty")
        if not line.endswith(b"\n") or line.endswith(b"\r\n"):
            raise ValueError("run journal requires a complete LF-terminated first row")
        try:
            row = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid run journal JSON at line 1") from exc
        opened = decode_record_row(row)
        if opened["record_index"] != 0 or opened["record_type"] != "run_opened":
            raise ValueError("run journal must start with run_opened")
        return opened

    def is_sealed(self, conversation_id: str, run_id: str) -> bool:
        rows = self.read_rows(conversation_id, run_id)
        return bool(rows and rows[-1][1] == "run_finished")

    def delete_journal(self, conversation_id: str, run_id: str) -> None:
        path = self.path_for(conversation_id, run_id)
        with self._lock:
            self._state_by_path.pop(path, None)
            with contextlib.suppress(FileNotFoundError):
                path.unlink()

    def list_run_files(self) -> list[Path]:
        files: list[Path] = []
        for runs_dir in self.root.glob("*/runs"):
            files.extend(runs_dir.glob("*.jsonl"))
        return sorted(files)

    def ids_from_path(self, path: Path) -> tuple[str, str]:
        relative = path.relative_to(self.root)
        if len(relative.parts) != 3 or relative.parts[1] != "runs":
            raise ValueError(f"invalid run journal path: {path}")
        filename = relative.parts[2]
        if not filename.endswith(".jsonl"):
            raise ValueError(f"invalid run journal filename: {path}")
        return relative.parts[0], filename[:-6]

    def _read_rows(self, path: Path) -> list[list[Any]]:
        """调用方持有线程锁，读取、残行修复和缓存更新不能与追加交错。"""
        raw = path.read_bytes()
        parts = raw.split(b"\n")
        has_final_lf = bool(parts and parts[-1] == b"")
        lines = parts[:-1] if has_final_lf else parts
        rows: list[list[Any]] = []
        for position, line in enumerate(lines):
            if line.endswith(b"\r"):
                raise ValueError(f"run journal requires LF at line {position + 1}")
            complete = position < len(lines) - 1 or has_final_lf
            if not complete:
                prefix = b"\n".join(lines[:position])
                with path.open("r+b") as handle:
                    handle.truncate(0)
                    handle.write(prefix + (b"\n" if prefix else b""))
                    handle.flush()
                    os.fsync(handle.fileno())
                break
            try:
                value = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise ValueError(f"invalid run journal JSON at line {position + 1}")
            if not isinstance(value, list):
                raise ValueError("V2 run journal is not supported")
            rows.append(value)
        if not rows:
            raise ValueError("run journal is empty")
        sequence = RunEventSequence()
        with sequence.batch():
            for row in rows:
                sequence.append(row)
        self._state_by_path[path] = sequence
        return rows

    @staticmethod
    def _safe_id(value: str, label: str) -> str:
        if not isinstance(value, str) or not value or value in {".", ".."}:
            raise ValueError(f"{label} must be a non-empty path-safe identifier")
        if "/" in value or "\\" in value:
            raise ValueError(f"{label} must not contain path separators")
        return value

    @staticmethod
    def _sync_directory(path: Path) -> None:
        if os.name == "nt":
            return
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )


__all__ = ["JOURNAL_VERSION", "RunJournal"]
