from __future__ import annotations

import json
from collections import defaultdict
from copy import deepcopy
from typing import Any, Iterable, Mapping

from backend.core.persistence.blob_store import BlobStore
from backend.core.persistence.database import SQLitePersistence
from .events import decode_record_row
from .journal import RunJournal


INLINE_TEXT_LIMIT = 64 * 1024
TEXT_PREVIEW_LIMIT = 4 * 1024


def store_text(
    value: str,
    blobs: BlobStore,
    *,
    inline_limit: int = INLINE_TEXT_LIMIT,
) -> dict[str, Any]:
    text = value or ""
    if len(text.encode("utf-8")) <= inline_limit:
        return {"inline": text}
    record = blobs.put_journal_text(text)
    return {
        "blob": blobs.reference(record, char_count=len(text)),
        "preview": text[:TEXT_PREVIEW_LIMIT],
    }


def resolve_text(value: Mapping[str, Any], blobs: BlobStore | None) -> str:
    if "inline" in value:
        return str(value["inline"])
    reference = value.get("blob")
    if not isinstance(reference, Mapping):
        raise ValueError("StoredText is missing blob reference")
    if blobs is None:
        raise RuntimeError("blob-backed StoredText requires BlobStore")
    return blobs.get_text_by_id(str(reference["blob_id"]))


def collect_blob_references(value: Any) -> dict[str, dict[str, Any]]:
    references: dict[str, dict[str, Any]] = {}

    def visit(item: Any) -> None:
        if isinstance(item, Mapping):
            if {
                "blob_id",
                "byte_size",
                "char_count",
                "mime_type",
                "compression",
            } <= set(item):
                references[str(item["blob_id"])] = dict(item)
            for nested in item.values():
                visit(nested)
        elif isinstance(item, list):
            for nested in item:
                visit(nested)

    visit(value)
    return references


def records_from_sql_rows(rows: Iterable[Any]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for row in rows:
        payload = json.loads(str(row["payload_json"]))
        records.append(
            decode_record_row(
                [int(row["record_index"]), str(row["record_type"]), payload]
            )
        )
    return records


def load_records_for_runs(
    persistence: SQLitePersistence,
    run_ids: Iterable[str],
) -> dict[str, list[dict[str, Any]]]:
    ids = list(dict.fromkeys(str(run_id) for run_id in run_ids if run_id))
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    with persistence.connect() as conn:
        rows = conn.execute(
            f"""
            SELECT run_id, record_index, record_type, payload_json
            FROM run_records
            WHERE run_id IN ({placeholders})
            ORDER BY run_id, record_index
            """,
            ids,
        ).fetchall()
    grouped: dict[str, list[Any]] = defaultdict(list)
    for row in rows:
        grouped[str(row["run_id"])].append(row)
    return {
        run_id: records_from_sql_rows(run_rows)
        for run_id, run_rows in grouped.items()
    }


def load_node_run_records(
    persistence: SQLitePersistence,
    conversation_id: str,
    node_ids: Iterable[str],
) -> dict[str, list[tuple[str, list[dict[str, Any]]]]]:
    ids = list(dict.fromkeys(str(node_id) for node_id in node_ids if node_id))
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    with persistence.connect() as conn:
        bindings = conn.execute(
            f"""
            SELECT nr.node_id, nr.run_id, nr.ordinal, r.committed_at
            FROM node_runs AS nr
            JOIN runs AS r ON r.id = nr.run_id
            WHERE nr.conversation_id = ?
              AND nr.node_id IN ({placeholders})
            ORDER BY nr.node_id, nr.ordinal
            """,
            (conversation_id, *ids),
        ).fetchall()
    run_ids = [str(row["run_id"]) for row in bindings]
    records_by_run = load_records_for_runs(persistence, run_ids)
    journal = RunJournal(persistence.home / "conversations")
    grouped: dict[str, list[tuple[str, list[dict[str, Any]]]]] = defaultdict(list)
    for row in bindings:
        run_id = str(row["run_id"])
        records = (
            records_by_run.get(run_id, [])
            if row["committed_at"] is not None
            else journal.read_records(conversation_id, run_id)
        )
        grouped[str(row["node_id"])].append((run_id, records))
    return dict(grouped)


def project_run(
    *,
    run_id: str,
    conversation_id: str,
    created_at: float,
    committed_at: float | None,
    records: list[dict[str, Any]],
    node_id: str | None = None,
) -> dict[str, Any]:
    if not records or records[0].get("record_type") != "run_opened":
        raise ValueError(f"run {run_id} is missing run_opened")
    opened = records[0]
    status = "running"
    updated_at = float(opened["created_at"])
    finished_at = None
    target_node_id = opened.get("target_node_id") or node_id
    anchor_node_id = opened.get("anchor_node_id")
    cancellation_parent = opened.get("cancellation_parent_run_id")
    permission_mode = (opened.get("context") or {}).get("permission_mode")
    metadata: dict[str, Any] = {
        **deepcopy(dict(opened.get("context") or {})),
        **({"permission_mode": permission_mode} if permission_mode else {}),
    }
    for record in records[1:]:
        record_type = str(record["record_type"])
        if record_type == "message_committed" and record.get("slash_command"):
            metadata["slash_command"] = deepcopy(record["slash_command"])
        elif record_type == "run_anchor_bound":
            anchor_node_id = record["anchor_node_id"]
            updated_at = float(record["bound_at"])
        elif record_type == "run_target_bound":
            target_node_id = record["target_node_id"]
            updated_at = float(record["bound_at"])
        elif record_type == "run_cancellation_parent_updated":
            cancellation_parent = record["parent_run_id"]
            updated_at = float(record["updated_at"])
        elif record_type == "run_status_changed":
            status = str(record["status"])
            updated_at = float(record["changed_at"])
        elif record_type == "provider_status":
            metadata["provider_status"] = {
                key: record[key] for key in ("phase", "started_at", "retry_count", "error_code")
            }
        elif record_type == "permission_mode_changed":
            permission_mode = str(record["permission_mode"])
            metadata["permission_mode"] = permission_mode
            updated_at = float(record["changed_at"])
        elif record_type == "run_finished":
            status = str(record["status"])
            finished_at = float(record["finished_at"])
            updated_at = finished_at
            if record.get("error"):
                metadata["error"] = str(record["error"])
            if status != "failed":
                metadata.pop("provider_status", None)
    return {
        "id": run_id,
        "run_id": run_id,
        "conversation_id": conversation_id,
        "kind": str(opened["kind"]),
        "status": status,
        "created_by_run_id": opened.get("created_by_run_id"),
        "cancellation_parent_run_id": cancellation_parent,
        "anchor_node_id": anchor_node_id,
        "target_node_id": target_node_id,
        "summary": str(opened.get("summary") or ""),
        "metadata": metadata,
        "idempotency_key": opened.get("idempotency_key"),
        "request_fingerprint": opened.get("request_fingerprint"),
        # 状态查询可以省略正文事件，日志序号仍保留完整记录数量。
        "record_count": int(records[-1]["record_index"]) + 1,
        "stream_revision": 0,
        "created_at": float(created_at),
        "updated_at": updated_at,
        "finished_at": finished_at,
        "committed_at": committed_at,
    }


def is_prune_summary_run(records: Iterable[Mapping[str, Any]]) -> bool:
    return any(
        record.get("record_type") == "message_committed"
        and (
            record.get("subtype") == "prune_summary"
            or (record.get("slash_command") or {}).get("name") == "prune-summary"
        )
        for record in records
    )


def terminal_result(
    records: list[dict[str, Any]], blobs: BlobStore | None
) -> dict[str, Any]:
    if not records or records[-1].get("record_type") != "run_finished":
        raise ValueError("terminal result requires a sealed record sequence")
    terminal = records[-1]
    result: dict[str, Any] = {"status": str(terminal["status"])}
    if terminal.get("error"):
        result["error"] = str(terminal["error"])
    if is_prune_summary_run(records):
        for record in records:
            if record.get("subtype") == "prune_summary":
                result["content"] = resolve_text(record["content"], blobs)
        return result
    stopped_output = next((
        record for record in reversed(records) if record["record_type"] == "message_committed"
    ), None) if terminal["status"] == "cancelled" else None
    for record in reversed(records[:-1]):
        record_type = str(record["record_type"])
        if record_type == "run_result":
            if record.get("content"):
                result["content"] = str(record["content"])
            if "data" in record:
                result["result"] = deepcopy(record["data"])
            break
        if record_type == "message_committed" and record.get("role") == "assistant":
            if not record.get("tool_calls") and (not record.get("interrupted") or record is stopped_output):
                result["content"] = resolve_text(record["content"], blobs)
                break
    return result


__all__ = [
    "INLINE_TEXT_LIMIT",
    "TEXT_PREVIEW_LIMIT",
    "collect_blob_references",
    "is_prune_summary_run",
    "load_node_run_records",
    "load_records_for_runs",
    "project_run",
    "records_from_sql_rows",
    "resolve_text",
    "store_text",
    "terminal_result",
]
