from __future__ import annotations

import gzip
import hashlib
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

from .database import SQLitePersistence


@dataclass(frozen=True)
class BlobRecord:
    blob_id: str
    path: Path
    byte_size: int
    stored_size: int
    compression: str


class BlobStore:
    def __init__(self, persistence: SQLitePersistence) -> None:
        self.persistence = persistence

    def put_text(
        self, text: str, mime_type: str = "text/plain; charset=utf-8"
    ) -> BlobRecord:
        record = self.put_journal_text(text, mime_type=mime_type)
        with self.persistence.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.register_in_connection(
                conn,
                self.reference(record, char_count=len(text or ""), mime_type=mime_type),
            )
        return record

    def put_journal_text(
        self,
        text: str,
        mime_type: str = "text/plain; charset=utf-8",
    ) -> BlobRecord:
        """文件先耐久落位；活动 journal 不依赖 SQL blob 行。"""
        return self.put_journal_bytes((text or "").encode("utf-8"))

    def put_journal_bytes(self, data: bytes) -> BlobRecord:
        """以原始字节寻址；文件先耐久落位，再由附件或运行登记引用。"""
        blob_id = hashlib.sha256(data).hexdigest()
        final_path = self.persistence.blobs_dir / blob_id[:2] / f"{blob_id}.gz"
        compressed = gzip.compress(data)
        if not final_path.exists():
            final_path.parent.mkdir(parents=True, exist_ok=True)
            self.persistence.tmp_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = (
                self.persistence.tmp_dir
                / f"{blob_id}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
            )
            try:
                with tmp_path.open("xb") as handle:
                    handle.write(compressed)
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    os.link(tmp_path, final_path)
                except FileExistsError:
                    pass
                self._sync_directory(final_path.parent)
            finally:
                if tmp_path.exists():
                    tmp_path.unlink()
        return BlobRecord(
            blob_id=blob_id,
            path=final_path,
            byte_size=len(data),
            stored_size=len(compressed),
            compression="gzip",
        )

    @staticmethod
    def reference(
        record: BlobRecord,
        *,
        char_count: int | None,
        mime_type: str = "text/plain; charset=utf-8",
    ) -> dict[str, object]:
        return {
            "blob_id": record.blob_id,
            "byte_size": record.byte_size,
            "char_count": char_count,
            "mime_type": mime_type,
            "compression": record.compression,
        }

    def register_in_connection(self, conn, reference: dict[str, object]) -> None:
        blob_id = str(reference["blob_id"])
        final_path = self.persistence.blobs_dir / blob_id[:2] / f"{blob_id}.gz"
        if not final_path.exists():
            raise KeyError(blob_id)
        compressed = final_path.read_bytes()
        try:
            data = gzip.decompress(compressed)
            char_count = reference["char_count"]
            text = data.decode("utf-8") if char_count is not None else None
        except (OSError, EOFError, UnicodeDecodeError) as exc:
            raise ValueError(f"blob content is corrupt: {blob_id}") from exc
        if (
            hashlib.sha256(data).hexdigest() != blob_id
            or len(data) != int(reference["byte_size"])
            or (text is not None and len(text) != int(char_count))
        ):
            raise ValueError(f"blob reference does not match content: {blob_id}")
        conn.execute(
            """
            INSERT INTO blobs (
              id, path, mime_type, compression, byte_size, stored_size,
              char_count, created_at, last_accessed_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, strftime('%s', 'now'), strftime('%s', 'now'))
            ON CONFLICT(id) DO UPDATE SET
              last_accessed_at = excluded.last_accessed_at
            """,
            (
                blob_id,
                f"blobs/{blob_id[:2]}/{blob_id}.gz",
                str(reference["mime_type"]),
                str(reference["compression"]),
                int(reference["byte_size"]),
                len(compressed),
                reference["char_count"],
            ),
        )

    def get_text(self, blob_id: str) -> str:
        with self.persistence.connect() as conn:
            return self.get_text_in_connection(conn, blob_id)

    def get_text_by_id(self, blob_id: str) -> str:
        return self.get_bytes_by_id(blob_id).decode("utf-8")

    def get_reference(self, blob_id: str) -> dict[str, object]:
        with self.persistence.connect() as conn:
            row = conn.execute(
                "SELECT id AS blob_id, byte_size, char_count, mime_type, compression FROM blobs WHERE id = ?",
                (blob_id,),
            ).fetchone()
        if row is None:
            raise KeyError(blob_id)
        return dict(row)

    def get_bytes_by_id(self, blob_id: str) -> bytes:
        if not isinstance(blob_id, str) or len(blob_id) != 64:
            raise KeyError(blob_id)
        path = self.persistence.blobs_dir / blob_id[:2] / f"{blob_id}.gz"
        if not path.exists():
            raise KeyError(blob_id)
        return gzip.decompress(path.read_bytes())

    def get_text_in_connection(self, conn, blob_id: str) -> str:
        row = conn.execute(
            "SELECT path, compression FROM blobs WHERE id = ?", (blob_id,)
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE blobs SET last_accessed_at = strftime('%s', 'now') WHERE id = ?",
                (blob_id,),
            )

        if row is None:
            raise KeyError(blob_id)

        path = self._resolve_stored_path(row["path"])
        if not path.exists():
            raise KeyError(blob_id)

        data = path.read_bytes()
        if row["compression"] == "gzip":
            data = gzip.decompress(data)
        return data.decode("utf-8")

    def _resolve_stored_path(self, stored_path: str) -> Path:
        relative_path = Path(stored_path)
        if relative_path.is_absolute():
            raise ValueError(f"Blob path is outside persistence home: {stored_path}")

        home = self.persistence.home.resolve()
        path = (home / relative_path).resolve()
        try:
            path.relative_to(home)
        except ValueError as exc:
            raise ValueError(
                f"Blob path is outside persistence home: {stored_path}"
            ) from exc
        return path

    @staticmethod
    def _sync_directory(path: Path) -> None:
        if os.name == "nt":
            return
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
