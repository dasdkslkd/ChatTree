"""通过真实模拟供应商请求验收读图、附件快照、回放与结果分片。"""
import base64
import hashlib
import io
import json

import pytest
from PIL import Image

from backend.core.persistence.blob_store import BlobStore
from backend.core.transcript import TranscriptAssembler
from backend.tests.test_mock_provider_http_v3 import (
    http_v3_runtime, _create_conversation, _start_run, _wait_finished, _wait_value, _records,
)


def _image_bytes(color=(17, 34, 51)):
    output = io.BytesIO()
    Image.new("RGB", (7, 5), color).save(output, format="PNG")
    return output.getvalue()


def _assert_completed(runtime, run):
    finished = _wait_finished(runtime, run["run_id"])
    assert finished["status"] == "completed", finished
    assert runtime.mock_state.snapshot()["errors"] == 0
    return finished


def _request_images(request):
    return [
        base64.b64decode(block["image_url"]["url"].split(";base64,", 1)[1], validate=True)
        for message in request["messages"] if isinstance(message.get("content"), list)
        for block in message["content"] if block["type"] == "image_url"
    ]


def test_read_image_parallel_tools_replay_and_slice(http_v3_runtime):
    runtime = http_v3_runtime
    original = _image_bytes()
    path = runtime.home / "vision.png"
    path.write_bytes(original)
    (runtime.home / "hello.txt").write_text("MOCK_IMAGE_TEXT", encoding="utf-8")
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, "test_read_image", "read-image", model_id="kimi-k2.6")
    _assert_completed(runtime, run)
    assert _request_images(runtime.mock_state.snapshot()["requests"][-1]) == [original]

    records = _records(runtime, run["run_id"])
    result = next(record for record in records
                  if record["record_type"] == "tool_result_committed" and record.get("image_refs"))
    reference = result["image_refs"][0]
    blob = reference["blob"]
    assert blob["blob_id"] == hashlib.sha256(original).hexdigest()
    assert blob["char_count"] is None
    assert "base64," not in json.dumps(records)
    with runtime.persistence.connect() as conn:
        row = conn.execute("SELECT * FROM blobs WHERE id = ?", (blob["blob_id"],)).fetchone()
        assert row["char_count"] is None and row["mime_type"] == "image/png"
        assert conn.execute("SELECT 1 FROM run_blob_refs WHERE run_id = ? AND blob_id = ?",
                            (run["run_id"], blob["blob_id"])).fetchone()

    path.unlink()
    snapshot = TranscriptAssembler(runtime.persistence).snapshot(conversation["id"], run["target_node_id"])
    block = next(block for item in snapshot["items"] if item["type"] == "assistant_process"
                 for block in item["blocks"] if block["type"] == "tool_call" and block.get("image_refs"))
    assert block["image_refs"] == result["image_refs"]
    response = runtime.client.get(f"/api/v1/conversations/{conversation['id']}/attachments/{blob['blob_id']}")
    assert response.status_code == 200 and response.content == original
    slice_ = runtime.run_repository.get_tool_result_slice(conversation["id"], result["result_id"], offset=0, limit=20)
    assert slice_["image_refs"] == result["image_refs"]
    from backend.core.chat.canonical_reader import tool_context_by_node
    from backend.core.chat.prune_summary import _tool_history_packet
    from backend.core.chat.refer_context import _tool_message_sections
    tool_messages = tool_context_by_node(runtime.app.state.chat_repository, conversation["id"], [run["target_node_id"]])[run["target_node_id"]]
    lines, _ = _tool_message_sections(tool_messages)
    assert result["result_id"] in "\n".join(lines)
    packets, _ = _tool_history_packet([{"tool_result": tool_messages[0]}])
    assert packets[0]["tool_result"]["image_refs"] == result["image_refs"]
    parent_context = runtime.app.state.subagent_executor._format_parent_context(
        runtime.chat_manager.get_conversation(conversation["id"]), run["target_node_id"])
    assert result["result_id"] in parent_context
    from backend.core.tools.code import ReadFileTool, CodeToolConfig
    tool = ReadFileTool(CodeToolConfig.from_dict({"workspace_roots": [str(runtime.home)]}))
    import asyncio
    later = asyncio.run(tool.execute(tool_result_id=result["result_id"], offset=1, limit=20,
        _runtime_context={"conversation_id": conversation["id"], "persistence": runtime.persistence,
                          "model_route": {"capabilities": {"supports_vision": False}}}))
    assert isinstance(later, str) and json.loads(later)["offset"] == 1

    replay = _start_run(runtime, conversation, "test_image_replay", "image-replay",
                        parent_node_id=run["target_node_id"], model_id="kimi-k2.6")
    _assert_completed(runtime, replay)
    assert _request_images(runtime.mock_state.snapshot()["requests"][-1]) == [original]
    reread = _start_run(runtime, conversation, f"test_read_image_result tool_result_id={result['result_id']}",
                        "image-result-read", parent_node_id=replay["target_node_id"], model_id="kimi-k2.6")
    _assert_completed(runtime, reread)
    assert _request_images(runtime.mock_state.snapshot()["requests"][-1]) == [original, original]


def test_uploaded_image_reference_survives_same_name_upload_and_delete(http_v3_runtime):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    cid = conversation["id"]
    original = _image_bytes()
    upload = runtime.client.post(f"/api/v1/conversations/{cid}/imports",
                                 files={"file": ("upload.png", original, "image/png")})
    assert upload.status_code == 200
    reference = {"filename": "upload.png", "blob": upload.json()["blob"]}
    start = runtime.client.post(f"/api/v1/conversations/{cid}/messages/runs",
        headers={"Idempotency-Key": "image-upload"}, json={
            "content": "test_image_attachment", "parent_node_id": conversation["current_node_id"],
            "provider_id": "mock", "model_id": "kimi-k2.6", "image_refs": [reference],
        })
    assert start.status_code == 202, start.text
    run = start.json()
    _assert_completed(runtime, run)
    assert _request_images(runtime.mock_state.snapshot()["requests"][-1]) == [original]
    overwrite = runtime.client.post(f"/api/v1/conversations/{cid}/imports",
        files={"file": ("upload.png", _image_bytes((255, 0, 0)), "image/png")})
    assert overwrite.status_code == 200
    assert overwrite.json()["blob"]["blob_id"] != reference["blob"]["blob_id"]
    assert runtime.client.delete(f"/api/v1/conversations/{cid}/imports/upload.png").status_code == 200
    assert runtime.client.get(f"/api/v1/conversations/{cid}/imports").json() == []
    runtime.persistence.reclaim_blobs()
    assert BlobStore(runtime.persistence).get_bytes_by_id(reference["blob"]["blob_id"]) == original
    transcript = TranscriptAssembler(runtime.persistence).snapshot(cid, run["target_node_id"])
    user = next(item for item in transcript["items"] if item["type"] == "user_message")
    assert user["image_refs"] == [reference]
    from backend.core.chat.refer_context import _message_section
    lines, _ = _message_section("用户", user, 8000)
    assert reference["blob"]["blob_id"] in "\n".join(lines)
    parent_context = runtime.app.state.subagent_executor._format_parent_context(
        runtime.chat_manager.get_conversation(cid), run["target_node_id"])
    assert reference["blob"]["blob_id"] in parent_context
    demand = _start_run(runtime, conversation,
                       f"test_read_attachment_image attachment_id={reference['blob']['blob_id']}",
                       "deleted-alias-reread", model_id="kimi-k2.6")
    _assert_completed(runtime, demand)
    assert _request_images(runtime.mock_state.snapshot()["requests"][-1]) == [original]
    replay = _start_run(runtime, conversation, "test_image_attachment", "attachment-replay",
                        parent_node_id=run["target_node_id"], model_id="kimi-k2.6")
    _assert_completed(runtime, replay)
    assert _request_images(runtime.mock_state.snapshot()["requests"][-1]) == [original]


def test_nonvision_tool_rejects_image_without_binary_or_fake_success(http_v3_runtime):
    runtime = http_v3_runtime
    (runtime.home / "vision.png").write_bytes(_image_bytes())
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, "test_image_unsupported", "image-unsupported")
    _assert_completed(runtime, run)
    records = _records(runtime, run["run_id"])
    result = next(record for record in records if record["record_type"] == "tool_result_committed")
    assert result["status"] == "failed"
    assert "vision_unsupported" in result["output"]
    assert not result.get("image_refs")
    assert not _request_images(runtime.mock_state.snapshot()["requests"][-1])


def test_subagent_uses_own_vision_route_with_text_only_parent(http_v3_runtime):
    from backend.core.capabilities.types import AgentDefinition
    runtime = http_v3_runtime
    (runtime.home / "vision.png").write_bytes(_image_bytes())
    (runtime.home / "hello.txt").write_text("MOCK_IMAGE_TEXT", encoding="utf-8")
    conversation = _create_conversation(runtime)
    parent = _start_run(runtime, conversation, "echo:父会话使用文字模型", "text-parent")
    _assert_completed(runtime, parent)
    runtime.chat_manager.capability_registry.add_agents([
        AgentDefinition(name="vision-agent", tools=["read"], model_id="kimi-k2.6", provider_id="mock"),
    ])
    async def start():
        return await runtime.app.state.subagent_executor.start(
            conversation_id=conversation["id"], agent_name="vision-agent",
            input_data="test_read_image", parent_node_id=parent["target_node_id"],
            permission_mode="auto_approve", workspace={"cwd": str(runtime.home), "workspace_roots": [str(runtime.home)]},
        )
    run = runtime.client.portal.call(start)
    _assert_completed(runtime, run)
    request = runtime.mock_state.snapshot()["requests"][-1]
    assert request["model"] == "kimi-k2.6"
    assert _request_images(request) == [_image_bytes()]


@pytest.mark.parametrize("vision", [True, False])
def test_mcp_real_image_content_reaches_provider_or_explicitly_fails(http_v3_runtime, monkeypatch, vision):
    from backend.core.tools.mcp_client import MCPClient
    from backend.core.tools.mcp_tools import MCPSearchTool
    runtime = http_v3_runtime
    original = _image_bytes()
    client = MCPClient()
    async def rpc(method, params):
        assert method == "tools/call"
        return {"content": [
            {"type": "text", "text": "MCP_IMAGE_RESULT"},
            {"type": "image", "mimeType": "image/png", "data": base64.b64encode(original).decode("ascii")},
        ]}
    monkeypatch.setattr(client, "_send_request", rpc)
    tool = MCPSearchTool(client)
    tool.update_schema({"inputSchema": {
        "type": "object", "additionalProperties": False,
        "properties": {"query": {"type": "string"}}, "required": ["query"],
    }})
    runtime.tool_manager.register(tool)
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, "test_mcp_image" if vision else "test_mcp_image_unsupported",
                    f"mcp-image-{vision}", model_id="kimi-k2.6" if vision else "mock-model", permission_mode="auto_approve")
    _assert_completed(runtime, run)
    result = next(record for record in _records(runtime, run["run_id"])
                  if record["record_type"] == "tool_result_committed")
    assert result["image_refs"][0]["blob"]["blob_id"] == hashlib.sha256(original).hexdigest()
    assert result["status"] == ("completed" if vision else "failed")
    assert _request_images(runtime.mock_state.snapshot()["requests"][-1]) == ([original] if vision else [])


def test_attachment_id_reads_uploaded_image_for_model_on_demand(http_v3_runtime):
    runtime = http_v3_runtime
    conversation = _create_conversation(runtime)
    uploaded = runtime.client.post(f"/api/v1/conversations/{conversation['id']}/imports",
        files={"file": ("on-demand.png", _image_bytes(), "image/png")})
    assert uploaded.status_code == 200
    blob_id = uploaded.json()["blob"]["blob_id"]
    run = _start_run(runtime, conversation, f"test_read_attachment_image attachment_id={blob_id}",
                    "read-attachment", model_id="kimi-k2.6")
    _assert_completed(runtime, run)
    assert _request_images(runtime.mock_state.snapshot()["requests"][-1]) == [_image_bytes()]


def test_active_tool_image_has_preview_and_live_projection_before_sql_commit(http_v3_runtime):
    runtime = http_v3_runtime
    (runtime.home / "vision.png").write_bytes(_image_bytes())
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, "test_live_image", "active-image", model_id="kimi-k2.6")
    result = _wait_value(lambda: next((record for record in
        runtime.client.portal.call(runtime.run_manager.read_records, run["run_id"], 0)
        if record["record_type"] == "tool_result_committed" and record.get("image_refs")), None))
    blob_id = result["image_refs"][0]["blob"]["blob_id"]
    with runtime.persistence.connect() as conn:
        assert conn.execute("SELECT 1 FROM blobs WHERE id=?", (blob_id,)).fetchone() is None
    preview = runtime.client.get(f"/api/v1/conversations/{conversation['id']}/attachments/{blob_id}")
    assert preview.status_code == 200 and preview.content == _image_bytes()
    live = runtime.client.get(f"/api/v1/conversations/{conversation['id']}/transcript",
                              params={"node_id": run["target_node_id"]})
    assert live.status_code == 200
    assert any(block.get("image_refs") == result["image_refs"] for item in live.json()["items"]
               if item["type"] == "assistant_process" for block in item["blocks"])
    from backend.core.runs.timeline import RunTimelineReducer
    reducer = RunTimelineReducer(run["run_id"], conversation_id=conversation["id"],
                                node_id=run["target_node_id"], blobs=BlobStore(runtime.persistence))
    for record in runtime.client.portal.call(runtime.run_manager.read_records, run["run_id"], 0):
        reducer.apply(record)
    assert next(iter(reducer.result_overrides_by_call_id.values()))["image_refs"] == result["image_refs"]
    _assert_completed(runtime, run)


def test_nonvision_history_fails_before_provider_request(http_v3_runtime):
    runtime = http_v3_runtime
    (runtime.home / "vision.png").write_bytes(_image_bytes())
    (runtime.home / "hello.txt").write_text("MOCK_IMAGE_TEXT", encoding="utf-8")
    conversation = _create_conversation(runtime)
    first = _start_run(runtime, conversation, "test_read_image", "vision-history", model_id="kimi-k2.6")
    _assert_completed(runtime, first)
    request_count = len(runtime.mock_state.snapshot()["requests"])
    second = _start_run(runtime, conversation, "echo:切换为文字模型", "text-history",
                        parent_node_id=first["target_node_id"])
    failed = _wait_finished(runtime, second["run_id"])
    assert failed["status"] == "failed" and "不支持图片" in failed["metadata"]["error"]
    assert len(runtime.mock_state.snapshot()["requests"]) == request_count
    records = _records(runtime, second["run_id"])
    assert sum(record["record_type"] == "run_finished" for record in records) == 1
