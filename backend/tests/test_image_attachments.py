"""图片格式、对象回收与第六版附件迁移的验收。"""
import asyncio
import base64
import io
import json
import sqlite3

import pytest
from PIL import Image

from backend.core.model.providers.multimodal import normalize_image
from backend.core.persistence.blob_store import BlobStore
from backend.core.runs import RunKind, RunStatus
from backend.core.storage.chat_storage import ChatStorage
from backend.core.tools.code import CodeToolConfig, ReadFileTool
from backend.tests.run_journal_support import message_record
from backend.tests.test_conversation_deletion import _runtime, CONTEXT, _purge


def _image(format="PNG", color=(17, 34, 51)):
    output = io.BytesIO()
    Image.new("RGB", (7, 5), color).save(output, format=format)
    return output.getvalue()


@pytest.mark.parametrize("format,extension", [("PNG", ".png"), ("JPEG", ".jpg"), ("WEBP", ".webp"), ("GIF", ".gif")])
def test_read_image_preserves_original_bytes_and_dimensions(tmp_path, format, extension):
    original = _image(format)
    path = tmp_path / ("image" + extension)
    path.write_bytes(original)
    tool = ReadFileTool(CodeToolConfig.from_dict({"workspace_roots": [str(tmp_path)]}))
    result = asyncio.run(tool.execute(path=str(path), _runtime_context={"model_route": {"capabilities": {"supports_vision": True}}}))
    metadata = json.loads(result[0]["text"])
    assert metadata["width"] == 7 and metadata["height"] == 5
    assert base64.b64decode(result[1]["image_url"]["url"].split(";base64,", 1)[1]) == original
    rejected = asyncio.run(tool.execute(path=str(path), line_count=1, _runtime_context={"model_route": {"capabilities": {"supports_vision": True}}}))
    assert json.loads(rejected)["error"]["type"] == "invalid_image_parameters"


def test_animated_image_normalizes_to_first_frame_without_resizing():
    output = io.BytesIO()
    Image.new("RGB", (7, 5), (17, 34, 51)).save(output, format="GIF", save_all=True,
        append_images=[Image.new("RGB", (7, 5), (255, 0, 0))], duration=100, loop=0)
    data, mime, size, animated = normalize_image(output.getvalue())
    assert animated and mime == "image/png" and size == (7, 5)
    with Image.open(io.BytesIO(data)) as image:
        assert image.convert("RGB").getpixel((0, 0)) == (17, 34, 51)
        assert not getattr(image, "is_animated", False)


def test_unsent_attachments_keep_shared_blobs_until_last_conversation_is_deleted(tmp_path):
    persistence, chat, _manager = _runtime(tmp_path)
    storage = ChatStorage(str(tmp_path / "conversations"))
    first = chat.create_conversation("第一会话", provider_id="provider", model_id="model")
    second = chat.create_conversation("第二会话", provider_id="provider", model_id="model")
    ref = storage.save_import_file(first, "same.png", _image(), mime_type="image/png")
    shared = storage.save_import_file(second, "other.png", _image(), mime_type="image/png")
    assert ref["blob"] == shared["blob"]
    persistence.reclaim_blobs()
    chat.delete_conversation(first)
    _purge(persistence, batch_size=1)
    assert storage.read_attachment(second, ref["blob"]["blob_id"])[0] == _image()
    chat.delete_conversation(second)
    _purge(persistence, batch_size=1)
    with pytest.raises(KeyError):
        BlobStore(persistence).get_bytes_by_id(ref["blob"]["blob_id"])


def test_schema_six_upgrade_migrates_completed_and_active_images_with_full_backup(tmp_path):
    persistence, chat, manager = _runtime(tmp_path)
    storage = ChatStorage(str(tmp_path / "conversations"))
    cid = chat.create_conversation("附件升级", provider_id="provider", model_id="model")
    node = chat.create_node(cid, None)
    ref = storage.save_import_file(cid, "legacy.png", _image(), mime_type="image/png")
    async def prepare():
        completed = await manager.create_run(conversation_id=cid, kind=RunKind.CHAT,
            target_node_id=node, metadata=CONTEXT, initial_records=[message_record("user", "图片", image_refs=[ref])])
        await manager.append_event(completed.run_id, message_record("assistant", "已读图"))
        await manager.finish_run(completed.run_id, RunStatus.COMPLETED)
        active = await manager.create_run(conversation_id=cid, kind=RunKind.CHAT,
            target_node_id=node, metadata=CONTEXT, initial_records=[message_record("user", "活动图片", image_refs=[ref])])
        return completed.run_id, active.run_id
    completed, active = asyncio.run(prepare())
    legacy = {"filename": "legacy.png", "mime_type": "image/png"}
    with persistence.connect() as conn:
        rows = conn.execute("SELECT run_id, record_index, payload_json FROM run_records WHERE record_type='message_committed'").fetchall()
        for row in rows:
            payload = json.loads(row["payload_json"])
            if "image_refs" not in payload:
                continue
            payload["image_refs"] = [legacy]
            conn.execute("UPDATE run_records SET payload_json=? WHERE run_id=? AND record_index=?",
                         (json.dumps(payload), row["run_id"], row["record_index"]))
        conn.execute("DELETE FROM run_blob_refs WHERE blob_id=?", (ref["blob"]["blob_id"],))
        conn.execute("DROP TABLE conversation_attachments")
        conn.execute("PRAGMA user_version=6")
    imports = tmp_path / "conversations" / cid / "imports"
    imports.mkdir()
    (imports / "legacy.png").write_bytes(_image())
    journal = tmp_path / "conversations" / cid / "runs" / f"{active}.jsonl"
    rows = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    for row in rows:
        if row[1] == "message_committed":
            row[2]["image_refs"] = [legacy]
    old_journal = ("".join(json.dumps(row) + "\n" for row in rows)).encode("utf-8")
    journal.write_bytes(old_journal)

    backup = persistence.upgrade()
    assert backup.with_suffix("").joinpath(cid, "imports", "legacy.png").read_bytes() == _image()
    assert backup.with_suffix("").joinpath(cid, "runs", f"{active}.jsonl").read_bytes() == old_journal
    with sqlite3.connect(backup) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
    assert not imports.exists()
    with persistence.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
        payload = json.loads(conn.execute("SELECT payload_json FROM run_records WHERE run_id=? AND record_type='message_committed'", (completed,)).fetchone()[0])
        assert payload["image_refs"] == [ref]
        assert conn.execute("SELECT 1 FROM run_blob_refs WHERE run_id=? AND blob_id=?", (completed, ref["blob"]["blob_id"])).fetchone()
    assert manager.read_records(active)[-1]["image_refs"] == [ref]
    asyncio.run(manager.finish_run(active, RunStatus.CANCELLED))
    assert ChatStorage(str(tmp_path / "conversations")).read_attachment(cid, ref["blob"]["blob_id"])[0] == _image()

def test_attachment_read_uses_text_limits_and_rejects_them_for_images(tmp_path):
    _persistence, chat, _manager = _runtime(tmp_path)
    storage = ChatStorage(str(tmp_path / "conversations"))
    cid = chat.create_conversation("附件读取参数", provider_id="provider", model_id="model")
    text = "完整文字附件" * 200
    ref = storage.save_import_file(cid, "notes.txt", text.encode("utf-8"))
    tool = ReadFileTool(CodeToolConfig.from_dict({"workspace_roots": [str(tmp_path)], "max_read_chars": 10}))
    context = {"storage": storage, "conversation_id": cid, "model_route": {"capabilities": {"supports_vision": True}}}
    result = asyncio.run(tool.execute(attachment_id=ref["blob"]["blob_id"], offset=5,
                                      max_chars_per_file=100, _runtime_context=context))
    assert json.loads(result)["content"] == text[5:105]
    assert json.loads(result)["next_offset"] == 105
    image_ref = storage.save_import_file(cid, "image.png", _image(), mime_type="image/png")
    result = asyncio.run(tool.execute(attachment_id=image_ref["blob"]["blob_id"], limit=10, _runtime_context=context))
    assert json.loads(result)["error"]["type"] == "invalid_image_parameters"
