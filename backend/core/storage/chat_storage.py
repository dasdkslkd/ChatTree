# storage/chat_storage.py - 修改为多文件存储
import os
from typing import List, Dict, Any, Optional
from backend.core.home import resolve_chattree_home
from pathlib import Path
from ..persistence.blob_store import BlobStore
from ..persistence.database import SQLitePersistence
from ..runs.journal import RunJournal
from ..runs.projector import collect_blob_references
from ..utils.logger import setup_logger

logger = setup_logger('ChatStorage')

class ChatStorage:
    """会话附件的名称关联；字节统一存于内容寻址对象，历史由规范记录持有。"""

    def __init__(self, storage_dir: str | None = None):
        self.storage_dir = str(storage_dir or resolve_chattree_home() / "conversations")
        os.makedirs(self.storage_dir, exist_ok=True)
        self.persistence = SQLitePersistence(Path(self.storage_dir).parent)
        self.persistence.initialize()
        self.blobs = BlobStore(self.persistence)
        logger.info(f"Chat存储初始化完成，目录: {self.storage_dir}")

    def _get_conversation_dir(self, conversation_id: str) -> str:
        """获取对话目录路径"""
        return os.path.join(self.storage_dir, conversation_id)

    # 保留既有逻辑文件名边界校验；附件字节不再使用该路径读写。
    def _get_imports_dir(self, conversation_id: str) -> str:
        """获取导入文件目录"""
        return os.path.join(self._get_conversation_dir(conversation_id), "imports")

    def _safe_import_path(self, conversation_id: str, filename: str) -> Optional[str]:
        """解析并校验导入文件的安全路径；越界返回 None。"""
        imports_dir = os.path.realpath(self._get_imports_dir(conversation_id))
        target = os.path.realpath(os.path.join(imports_dir, filename))
        try:
            if os.path.commonpath([imports_dir, target]) != imports_dir:
                return None
        except ValueError:
            # 不同盘符（Windows）等无法比较的情况，视为越界
            return None
        if target == imports_dir:
            return None
        return target

    def save_import_file(
        self, conversation_id: str, filename: str, data: bytes,
        mime_type: str = "text/plain; charset=utf-8",
    ) -> Dict[str, Any]:
        if self._safe_import_path(conversation_id, filename) is None:
            raise ValueError(f"非法文件名: {filename}")
        record = self.blobs.put_journal_bytes(data)
        reference = self.blobs.reference(
            record, char_count=None if mime_type.startswith("image/") else len(data.decode("utf-8")),
            mime_type=mime_type,
        )
        with self.persistence.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.blobs.register_in_connection(conn, reference)
            conn.execute(
                "INSERT INTO conversation_attachments (conversation_id, filename, blob_id) VALUES (?, ?, ?) "
                "ON CONFLICT(conversation_id, filename) DO UPDATE SET blob_id = excluded.blob_id",
                (conversation_id, filename, record.blob_id),
            )
        return {"filename": filename, "blob": reference}

    def get_import_file_reference(self, conversation_id: str, filename: str) -> Optional[Dict[str, Any]]:
        if self._safe_import_path(conversation_id, filename) is None:
            return None
        with self.persistence.connect() as conn:
            row = conn.execute(
                "SELECT blob_id FROM conversation_attachments WHERE conversation_id = ? AND filename = ?",
                (conversation_id, filename),
            ).fetchone()
        return {"filename": filename, "blob": self.blobs.get_reference(row["blob_id"])} if row else None

    def read_import_file(self, conversation_id: str, filename: str) -> Optional[str]:
        data = self.read_import_file_bytes(conversation_id, filename)
        return data.decode("utf-8") if data is not None else None

    def read_import_file_bytes(self, conversation_id: str, filename: str) -> Optional[bytes]:
        reference = self.get_import_file_reference(conversation_id, filename)
        return self.blobs.get_bytes_by_id(reference["blob"]["blob_id"]) if reference else None

    def list_import_files(self, conversation_id: str) -> List[Dict[str, Any]]:
        with self.persistence.connect() as conn:
            rows = conn.execute(
                "SELECT filename, blob_id FROM conversation_attachments WHERE conversation_id = ? ORDER BY filename",
                (conversation_id,),
            ).fetchall()
        references = [{"filename": row["filename"], "blob": self.blobs.get_reference(row["blob_id"])} for row in rows]
        return [{**reference, "size": reference["blob"]["byte_size"]} for reference in references]

    def delete_import_file(self, conversation_id: str, filename: str) -> bool:
        if self._safe_import_path(conversation_id, filename) is None:
            return False
        with self.persistence.connect() as conn:
            cursor = conn.execute(
                "DELETE FROM conversation_attachments WHERE conversation_id = ? AND filename = ?",
                (conversation_id, filename),
            )
        return bool(cursor.rowcount)

    def read_attachment(self, conversation_id: str, blob_id: str) -> tuple[bytes, str]:
        """按会话内的附件或运行引用读取对象，包括尚未封存的工具结果。"""
        with self.persistence.connect() as conn:
            associated = conn.execute(
                "SELECT blob_id FROM conversation_attachments WHERE conversation_id = ? AND blob_id = ? "
                "UNION SELECT rb.blob_id FROM run_blob_refs rb JOIN runs r ON r.id = rb.run_id "
                "WHERE r.conversation_id = ? AND rb.blob_id = ?",
                (conversation_id, blob_id, conversation_id, blob_id),
            ).fetchone()
            active_runs = conn.execute(
                "SELECT id FROM runs WHERE conversation_id = ? AND committed_at IS NULL",
                (conversation_id,),
            ).fetchall()
        if associated:
            reference = self.blobs.get_reference(blob_id)
        else:
            reference = None
            journal = RunJournal(self.persistence.home / "conversations")
            for row in active_runs:
                reference = collect_blob_references(journal.read_records(conversation_id, row["id"])).get(blob_id)
                if reference:
                    break
        if reference is None:
            raise KeyError(blob_id)
        return self.blobs.get_bytes_by_id(blob_id), reference["mime_type"]
