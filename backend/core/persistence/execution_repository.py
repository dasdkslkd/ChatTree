from __future__ import annotations

import json
from time import time
from typing import Any

from .database import SQLitePersistence


class SQLiteExecutionRepository:
    """对话目标、待发消息和按规范记录去重的目标用量。"""

    def __init__(self, persistence: SQLitePersistence) -> None:
        self.persistence = persistence

    def goal(self, conversation_id: str) -> dict[str, Any] | None:
        with self.persistence.connect() as conn:
            row = conn.execute("SELECT * FROM conversation_goals WHERE conversation_id = ?", (conversation_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["settings"] = json.loads(result.pop("settings_json"))
        return result

    def save_goal(self, goal: dict[str, Any]) -> None:
        data = {key: value for key, value in goal.items() if key != "settings"}
        data["settings_json"] = json.dumps(goal["settings"], ensure_ascii=False)
        columns = list(data)
        with self.persistence.connect() as conn:
            conn.execute(
                f"INSERT INTO conversation_goals ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)}) "
                "ON CONFLICT(conversation_id) DO UPDATE SET "
                + ", ".join(f"{column}=excluded.{column}" for column in columns if column != "conversation_id"),
                tuple(data.values()),
            )

    def clear_goal(self, conversation_id: str) -> None:
        with self.persistence.connect() as conn:
            conn.execute("DELETE FROM conversation_goals WHERE conversation_id = ?", (conversation_id,))

    def pending_conversations(self) -> list[str]:
        with self.persistence.connect() as conn:
            rows = conn.execute(
                "SELECT g.conversation_id FROM conversation_goals g JOIN conversations c ON c.id = g.conversation_id "
                "WHERE g.status = 'active' OR (g.status != 'complete' AND json_extract(c.settings_json, '$.supervised') = 1) "
                "UNION SELECT conversation_id FROM queued_messages WHERE error IS NULL AND dispatched_run_id IS NULL"
            ).fetchall()
        return [str(row[0]) for row in rows]

    def queue(self, conversation_id: str) -> list[dict[str, Any]]:
        with self.persistence.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM queued_messages WHERE conversation_id = ? AND dispatched_run_id IS NULL ORDER BY ordinal", (conversation_id,),
            ).fetchall()
        return [{**dict(row), "request": json.loads(row["request_json"]),
                 "blocking_run_ids": json.loads(row["blocking_run_ids_json"])} for row in rows]

    def save_queued(self, message: dict[str, Any]) -> None:
        with self.persistence.connect() as conn:
            conn.execute(
                "INSERT INTO queued_messages (id, conversation_id, request_json, blocking_run_ids_json, request_fingerprint, error) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                "request_json=excluded.request_json, blocking_run_ids_json=excluded.blocking_run_ids_json, error=excluded.error",
                (message["id"], message["conversation_id"], json.dumps(message["request"], ensure_ascii=False),
                 json.dumps(message["blocking_run_ids"]), message["request_fingerprint"], message.get("error")),
            )

    def queued_receipt(self, message_id: str) -> dict[str, Any] | None:
        with self.persistence.connect() as conn:
            row = conn.execute("SELECT conversation_id, request_fingerprint, dispatched_run_id FROM queued_messages WHERE id = ?", (message_id,)).fetchone()
        return dict(row) if row else None

    def mark_dispatched(self, message_id: str, run_id: str) -> None:
        with self.persistence.connect() as conn:
            conn.execute("UPDATE queued_messages SET dispatched_run_id = ? WHERE id = ?", (run_id, message_id))

    def delete_queued(self, conversation_id: str, message_id: str) -> None:
        with self.persistence.connect() as conn:
            conn.execute("DELETE FROM queued_messages WHERE conversation_id = ? AND id = ?", (conversation_id, message_id))

    def bind_goal_run(self, goal_id: str, run_id: str, record_index: int = -1) -> None:
        with self.persistence.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO goal_run_usage (goal_id, run_id, record_index) VALUES (?, ?, ?)",
                (goal_id, run_id, record_index),
            )

    def bound_goal_id(self, run_id: str) -> str | None:
        with self.persistence.connect() as conn:
            row = conn.execute("SELECT goal_id FROM goal_run_usage WHERE run_id = ?", (run_id,)).fetchone()
        return str(row[0]) if row else None

    def account(self, goal_id: str, run_id: str, records: list[dict[str, Any]]) -> None:
        from ..model.usage import usage_total

        with self.persistence.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT record_index FROM goal_run_usage WHERE goal_id = ? AND run_id = ?", (goal_id, run_id)).fetchone()
            previous = int(row[0]) if row else -1
            fresh = [record for record in records if record["record_index"] > previous]
            if not fresh:
                return
            tokens = 0
            for record in fresh:
                usage = record.get("usage") if record["record_type"] in {"message_committed", "usage_committed"} else None
                if usage:
                    tokens += max(0, usage_total(usage) - int(usage.get("cached_tokens", 0)) - int(usage.get("cache_read_input_tokens", 0)))
            conn.execute(
                "INSERT INTO goal_run_usage (goal_id, run_id, record_index) VALUES (?, ?, ?) "
                "ON CONFLICT(goal_id, run_id) DO UPDATE SET record_index=excluded.record_index",
                (goal_id, run_id, fresh[-1]["record_index"]),
            )
            conn.execute("UPDATE conversation_goals SET tokens_used=tokens_used+?, updated_at=? WHERE goal_id=?", (tokens, time(), goal_id))
