from __future__ import annotations

import json
import shutil
from time import time_ns
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Iterator

from backend.core.home import resolve_chattree_home
from .schema import CURRENT_SCHEMA_VERSION, SCHEMA_SQL


class SQLitePersistence:
    def __init__(self, home: str | Path | None = None) -> None:
        self.home = resolve_chattree_home(home)
        self.db_path = self.home / "chattree.sqlite"
        self.blobs_dir = self.home / "blobs"
        self.tmp_dir = self.home / "tmp"
        self.backup_dir = self.home / "backups"

    def initialize(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        for path in self.tmp_dir.glob("*.tmp"):
            path.unlink()
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        try:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            application_tables = {
                str(row[0])
                for row in conn.execute(
                    """
                    SELECT name
                    FROM sqlite_master
                    WHERE type = 'table'
                      AND name NOT LIKE 'sqlite_%'
                    """
                ).fetchall()
            }
            if version == 0 and not application_tables:
                conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
                conn.executescript(SCHEMA_SQL)
                conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION}")
            elif version != CURRENT_SCHEMA_VERSION:
                raise RuntimeError(
                    "检测到不受支持的旧版 ChatTree 数据库"
                    f"（schema={version}，需要={CURRENT_SCHEMA_VERSION}）。"
                    "V3 不会自动迁移或删除现有数据；请停止服务后使用 upgrade-storage 显式升级受支持的存储版本。"
                )
            else:
                conn.executescript(SCHEMA_SQL)
            self._apply_storage_pragmas(conn)
        finally:
            conn.close()

    def upgrade(self) -> Path:
        """停服一次性迁移第五、六版存储；原文件和日志随数据库一起备份。"""
        from backend.core.persistence.blob_store import BlobStore
        from backend.core.runs.projector import collect_blob_references
        from backend.core.storage.atomic import atomic_write_bytes
        from backend.core.model.providers.multimodal import normalize_image

        conn = sqlite3.connect(self.db_path.as_uri() + "?mode=rw", uri=True)
        conn.row_factory = sqlite3.Row
        rewritten_journals: list[tuple[Path, bytes]] = []
        try:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version not in {5, 6}:
                raise RuntimeError(f"存储升级只接受第五、六版数据库，实际为 {version}")
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            backup_path = self.backup_dir / f"schema-{version}-{time_ns()}.sqlite"
            backup = sqlite3.connect(backup_path)
            try:
                conn.backup(backup)
            finally:
                backup.close()
            conn.execute("PRAGMA foreign_keys = ON")
            alteration = "ALTER TABLE conversations ADD COLUMN deleted_at REAL;" if version == 5 else ""
            conn.executescript("BEGIN IMMEDIATE;" + alteration + SCHEMA_SQL)
            blobs = BlobStore(self)
            attachments: dict[tuple[str, str], dict] = {}
            imports_dirs = list((self.home / "conversations").glob("*/imports"))
            for imports_dir in imports_dirs:
                conversation_id = imports_dir.parent.name
                shutil.copytree(imports_dir, backup_path.with_suffix("") / conversation_id / "imports")
                for path in imports_dir.rglob("*"):
                    if not path.is_file():
                        continue
                    filename = path.relative_to(imports_dir).as_posix()
                    data = path.read_bytes()
                    image = path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp"}
                    if image:
                        data, mime_type, _, _ = normalize_image(data)
                    else:
                        mime_type = "text/plain; charset=utf-8"
                    record = blobs.put_journal_bytes(data)
                    reference = blobs.reference(
                        record, char_count=None if image else len(data.decode("utf-8")), mime_type=mime_type,
                    )
                    blobs.register_in_connection(conn, reference)
                    conn.execute(
                        "INSERT INTO conversation_attachments VALUES (?, ?, ?) "
                        "ON CONFLICT(conversation_id, filename) DO UPDATE SET blob_id = excluded.blob_id",
                        (conversation_id, filename, record.blob_id),
                    )
                    attachments[(conversation_id, filename)] = {"filename": filename, "blob": reference}

            def migrate_payload(conversation_id: str, payload: dict) -> dict:
                for field in ("image_refs", "import_files"):
                    if field not in payload:
                        continue
                    references = []
                    for item in payload[field]:
                        if "blob" in item:
                            references.append(item)
                        else:
                            key = (conversation_id, item["filename"])
                            if key not in attachments:
                                raise FileNotFoundError(f"历史附件缺失：{conversation_id}/{item['filename']}")
                            references.append(attachments[key])
                    payload[field] = references
                for value in payload.values():
                    if isinstance(value, dict):
                        migrate_payload(conversation_id, value)
                    elif isinstance(value, list):
                        for item in value:
                            if isinstance(item, dict):
                                migrate_payload(conversation_id, item)
                return payload

            references = set()
            for row in conn.execute(
                "SELECT rr.run_id, rr.record_index, rr.payload_json, r.conversation_id "
                "FROM run_records rr JOIN runs r ON r.id = rr.run_id"
            ).fetchall():
                payload = migrate_payload(row["conversation_id"], json.loads(row["payload_json"]))
                conn.execute(
                    "UPDATE run_records SET payload_json = ? WHERE run_id = ? AND record_index = ?",
                    (json.dumps(payload, ensure_ascii=False), row["run_id"], row["record_index"]),
                )
                references.update((row["run_id"], blob_id) for blob_id in collect_blob_references(payload))
            conn.executemany(
                "INSERT OR IGNORE INTO run_blob_refs (run_id, blob_id) VALUES (?, ?)", references,
            )
            for journal_path in (self.home / "conversations").glob("*/runs/*.jsonl"):
                original = journal_path.read_bytes()
                rows = [json.loads(line) for line in original.decode("utf-8").splitlines()]
                for row in rows:
                    row[2] = migrate_payload(journal_path.parent.parent.name, row[2])
                backup_journal = backup_path.with_suffix("") / journal_path.relative_to(self.home / "conversations")
                backup_journal.parent.mkdir(parents=True, exist_ok=True)
                backup_journal.write_bytes(original)
                rewritten_journals.append((journal_path, original))
                atomic_write_bytes(
                    str(journal_path), ("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)).encode("utf-8"),
                    fsync=True,
                )
            conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION}")
            conn.commit()
        except BaseException:
            conn.rollback()
            for journal_path, original in rewritten_journals:
                atomic_write_bytes(str(journal_path), original, fsync=True)
            raise
        finally:
            conn.close()
        for imports_dir in imports_dirs:
            if imports_dir.resolve().parent.parent != (self.home / "conversations").resolve():
                raise ValueError("附件迁移目录越界")
            shutil.rmtree(imports_dir)
        return backup_path

    def purge_deleted_conversation_batch(self, *, batch_size: int = 32768) -> bool:
        """准入锁内且无活动运行时，定向清理一批已删除的对话或分支附件。"""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conversation = conn.execute(
                "SELECT id FROM conversations WHERE deleted_at IS NOT NULL "
                "ORDER BY deleted_at, id LIMIT 1"
            ).fetchone()
            if conversation is None:
                blob_ids = [str(row[0]) for row in conn.execute(
                    "SELECT blob_id FROM pending_blob_reclaims LIMIT ?", (batch_size,),
                )]
                self._reclaim_blob_ids(conn, blob_ids)
                conn.executemany(
                    "DELETE FROM pending_blob_reclaims WHERE blob_id = ?",
                    [(blob_id,) for blob_id in blob_ids],
                )
                return len(blob_ids) == batch_size
            conversation_id = str(conversation["id"])
            remaining = batch_size
            # 先移除指向运行和节点的业务引用，避免每删一条历史都更新同一批引用。
            for table in ("conversation_attachments", "plans", "task_notifications", "active_task_steps", "active_tasks"):
                blob_column = (
                    ", blob_id" if table == "conversation_attachments"
                    else ", detail_blob_id" if table in {"active_tasks", "active_task_steps"} else ""
                )
                rows = conn.execute(
                    f"SELECT rowid{blob_column} FROM {table} WHERE conversation_id = ? LIMIT ?",
                    (conversation_id, remaining),
                ).fetchall()
                conn.executemany(f"DELETE FROM {table} WHERE rowid = ?", [(row[0],) for row in rows])
                if blob_column:
                    self._reclaim_blob_ids(conn, {str(row[1]) for row in rows if row[1]})
                remaining -= len(rows)
                if not remaining:
                    return True

            # 一次事务可清理多个短运行；大运行仍按剩余行数截断。
            while remaining:
                run = conn.execute(
                    "SELECT id FROM runs WHERE conversation_id = ? ORDER BY committed_at, created_at LIMIT 1",
                    (conversation_id,),
                ).fetchone()
                if run is None:
                    break
                run_id = str(run["id"])
                deleted = conn.execute(
                    "DELETE FROM run_records WHERE rowid IN "
                    "(SELECT rowid FROM run_records WHERE run_id = ? LIMIT ?)",
                    (run_id, remaining),
                ).rowcount
                remaining -= deleted
                if not remaining:
                    return True
                blob_ids = [str(row[0]) for row in conn.execute(
                    "SELECT blob_id FROM run_blob_refs WHERE run_id = ? LIMIT ?",
                    (run_id, remaining),
                )]
                conn.executemany(
                    "DELETE FROM run_blob_refs WHERE run_id = ? AND blob_id = ?",
                    [(run_id, blob_id) for blob_id in blob_ids],
                )
                self._reclaim_blob_ids(conn, blob_ids)
                remaining -= len(blob_ids)
                if not remaining:
                    return True
                conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))
                remaining -= 1
            if not remaining:
                return True

            # 从最深层移除节点，在剩余预算内继续；长链不会触发递归级联。
            while remaining:
                deleted = conn.execute(
                    "DELETE FROM nodes WHERE id IN (SELECT id FROM nodes "
                    "WHERE conversation_id = ? AND depth = "
                    "(SELECT MAX(depth) FROM nodes WHERE conversation_id = ?) LIMIT ?)",
                    (conversation_id, conversation_id, remaining),
                ).rowcount
                if not deleted:
                    break
                remaining -= deleted
            if not remaining:
                return True
            directory = (self.home / "conversations" / conversation_id).resolve()
            if directory.parent != (self.home / "conversations").resolve():
                raise ValueError("对话目录越界")
            if directory.exists():
                shutil.rmtree(directory)
            conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
            return True

    def _reclaim_blob_ids(self, conn: sqlite3.Connection, blob_ids: Iterable[str]) -> None:
        for blob_id in blob_ids:
            row = conn.execute(
                """
                DELETE FROM blobs WHERE id = ?
                  AND NOT EXISTS (SELECT 1 FROM conversation_attachments WHERE blob_id = blobs.id)
                  AND NOT EXISTS (SELECT 1 FROM run_blob_refs WHERE blob_id = blobs.id)
                  AND NOT EXISTS (SELECT 1 FROM active_tasks WHERE detail_blob_id = blobs.id)
                  AND NOT EXISTS (SELECT 1 FROM active_task_steps WHERE detail_blob_id = blobs.id)
                  AND NOT EXISTS (
                    SELECT 1 FROM queued_messages q, json_tree(q.request_json) item
                    WHERE q.dispatched_run_id IS NULL AND item.key = 'blob_id' AND item.value = blobs.id
                  )
                RETURNING id
                """,
                (blob_id,),
            ).fetchone()
            if row is not None:
                (self.blobs_dir / blob_id[:2] / f"{blob_id}.gz").unlink(missing_ok=True)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self.home.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            self._apply_storage_pragmas(conn)
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _apply_storage_pragmas(conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA temp_store = MEMORY")

    def reclaim_blobs(self, *, compact: bool = False) -> int:
        """按真实外键引用回收 Blob；不维护容易漂移的引用计数。"""
        if compact:
            while self.purge_deleted_conversation_batch():
                pass
        with self.connect() as conn:
            referenced = {
                str(row[0])
                for row in conn.execute(
                    """
                    SELECT blob_id FROM conversation_attachments
                    UNION
                    SELECT blob_id FROM run_blob_refs
                    UNION
                    SELECT detail_blob_id FROM active_tasks WHERE detail_blob_id IS NOT NULL
                    UNION
                    SELECT detail_blob_id FROM active_task_steps WHERE detail_blob_id IS NOT NULL
                    """
                ).fetchall()
            }
            for journal_path in (self.home / "conversations").glob("*/runs/*.jsonl"):
                for raw_line in journal_path.read_text(encoding="utf-8").splitlines():
                    row = json.loads(raw_line)
                    if not isinstance(row, list) or len(row) != 3:
                        raise ValueError("V2 run journal is not supported")
                    self._collect_blob_ids(row[2], referenced)
            for row in conn.execute("SELECT request_json FROM queued_messages WHERE dispatched_run_id IS NULL"):
                self._collect_blob_ids(json.loads(row[0]), referenced)
            rows = conn.execute("SELECT id, path FROM blobs").fetchall()
            stale = [row for row in rows if str(row["id"]) not in referenced]
            if stale:
                conn.executemany(
                    "DELETE FROM blobs WHERE id = ?",
                    [(str(row["id"]),) for row in stale],
                )

        tracked_paths = {
            (self.blobs_dir / blob_id[:2] / f"{blob_id}.gz").resolve()
            for blob_id in referenced
        }
        with self.connect() as conn:
            for row in conn.execute("SELECT path FROM blobs").fetchall():
                tracked_paths.add((self.home / str(row["path"])).resolve())
        if self.blobs_dir.exists():
            for path in self.blobs_dir.rglob("*.gz"):
                if path.resolve() not in tracked_paths:
                    path.unlink(missing_ok=True)
        for directory in sorted(
            (path for path in self.blobs_dir.rglob("*") if path.is_dir()),
            key=lambda path: len(path.parts),
            reverse=True,
        ):
            try:
                directory.rmdir()
            except OSError:
                pass

        if compact:
            # 全量 VACUUM 真正回收散布的空闲页（incremental_vacuum 只能回收文件末尾的连续空闲页，实测无效）。
            # VACUUM 不能在事务内执行，须用独立连接，且要求无其他活跃写连接。
            vacuum_conn = sqlite3.connect(self.db_path)
            try:
                vacuum_conn.execute("VACUUM")
                vacuum_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                vacuum_conn.close()
        return len(stale)

    @classmethod
    def _collect_blob_ids(cls, value: object, target: set[str]) -> None:
        if isinstance(value, dict):
            blob_id = value.get("blob_id")
            if isinstance(blob_id, str) and blob_id:
                target.add(blob_id)
            for item in value.values():
                cls._collect_blob_ids(item, target)
        elif isinstance(value, list):
            for item in value:
                cls._collect_blob_ids(item, target)

    def stats(self) -> dict:
        """返回存储占用统计（字节）。freelist 为可回收的空闲页字节。"""
        db_bytes = 0
        page_size = freelist_pages = logical_pages = 0
        if self.db_path.exists():
            db_bytes = self.db_path.stat().st_size
            with self.connect() as conn:
                page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
                freelist_pages = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
                logical_pages = int(conn.execute("PRAGMA page_count").fetchone()[0])
        return {
            "db_file_bytes": db_bytes,
            "logical_bytes": logical_pages * page_size,
            "freelist_bytes": freelist_pages * page_size,
            "blobs_bytes": sum(
                path.stat().st_size
                for path in self.blobs_dir.rglob("*.gz")
            ),
            "blobs_count": sum(1 for _ in self.blobs_dir.rglob("*.gz")),
        }
