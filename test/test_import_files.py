"""导入文件存储方法 + 路径穿越防护 验证。
从仓库根运行：  python test/test_import_files.py
"""
import os
import shutil
import sys
import tempfile
import asyncio
import io
from time import time

import pytest
from PIL import Image

sys.path.insert(0, ".")

from starlette.datastructures import Headers, UploadFile

from backend.api.routes.conversations import read_import_file, upload_import_file
from backend.core.chat.chat_manager import ChatManager
from backend.core.chat.canonical_reader import messages_by_node
from backend.core.config.types import Message, ModelRoute, Role
from backend.core.model.providers.anthropic_provider import AnthropicProvider
from backend.core.model.providers.gemini_provider import GeminiProvider
from backend.core.model.providers.openai_compatible import OpenAICompatibleProvider
from backend.core.storage.chat_storage import ChatStorage
from backend.core.storage.prompt_storage import PromptStorage
from backend.core.runs import RunStatus
from backend.tests.run_journal_support import commit_records, message_record


def _route(protocol: str) -> ModelRoute:
    endpoints = {
        "openai_chat_completions": "/chat/completions",
        "openai_responses": "/responses",
        "anthropic_messages": "/v1/messages",
        "gemini_generate_content": "/models/{model}:generateContent",
    }
    return ModelRoute(
        route_id=f"test:model:{protocol}",
        provider_id="test",
        model_id="model",
        protocol=protocol,
        endpoint=endpoints[protocol],
        reasoning_profile={
            "name": "test",
            "carrier": "responses_items" if protocol == "openai_responses" else "none",
            "history_policy": "provider_state" if protocol == "openai_responses" else "drop",
            "strict": protocol == "openai_responses",
            "controls": {},
        },
    )


class _DummyModelManager:
    def get_provider_for_model(self, model):
        raise AssertionError("provider should not be needed")


def main():
    tmp = tempfile.mkdtemp(prefix="chattree_imp_")
    try:
        storage = ChatStorage(storage_dir=os.path.join(tmp, "conversations"))
        manager = ChatManager(_DummyModelManager(), storage, PromptStorage(os.path.join(tmp, "prompts")))
        cid = manager.create_conversation("附件存储").metadata["id"]

        # save + read
        storage.save_import_file(cid, "notes.txt", b"hello world")
        assert storage.read_import_file(cid, "notes.txt") == "hello world", "读回内容不符"

        # list
        listed = storage.list_import_files(cid)
        assert any(f["filename"] == "notes.txt" and f["size"] == 11 for f in listed), f"list 不正确: {listed}"

        # 路径穿越：read 越界返回 None
        assert storage.read_import_file(cid, "../../../main.py") is None, "路径穿越未被拦截 (read)"
        assert storage.read_import_file(cid, "..\\..\\..\\main.py") is None, "路径穿越未被拦截 (read win)"

        # 路径穿越：save 越界抛 ValueError
        try:
            storage.save_import_file(cid, "../escape.txt", b"x")
            raise AssertionError("路径穿越未被拦截 (save)")
        except ValueError:
            pass

        # delete：存在 -> True，再次 -> False
        assert storage.delete_import_file(cid, "notes.txt") is True, "首次删除应为 True"
        assert storage.delete_import_file(cid, "notes.txt") is False, "重复删除应为 False"
        assert storage.read_import_file(cid, "notes.txt") is None, "删除后应读不到"

        # 越界 delete 返回 False（不抛）
        assert storage.delete_import_file(cid, "../../../main.py") is False, "越界删除应为 False"

        print("PASS: 导入文件 CRUD + 路径穿越防护正确")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_image_references_are_injected_as_multimodal_user_content():
    tmp = tempfile.mkdtemp(prefix="chattree_image_context_")
    try:
        storage = ChatStorage(storage_dir=os.path.join(tmp, "conversations"))
        prompts = PromptStorage(storage_dir=os.path.join(tmp, "prompts"))
        manager = ChatManager(_DummyModelManager(), storage, prompts)
        conv = manager.create_conversation("image references")
        image = io.BytesIO()
        Image.new("RGB", (1537, 1023)).save(image, format="PNG")
        reference = storage.save_import_file(conv.metadata["id"], "diagram.png", image.getvalue(), mime_type="image/png")

        current_node_id = asyncio.run(
            manager.create_visible_user_anchor_node(
                conversation_id=conv.metadata["id"],
                content="看看这张图",
                parent_node_id=conv.current_node_id,
                model_id="fake-model",
                slash_metadata=None,
            )
        )
        asyncio.run(commit_records(
            manager.chat_repository, conv.metadata["id"], current_node_id,
            [message_record("user", "看看这张图", image_refs=[
                reference,
            ])],
            status=RunStatus.CANCELLED,
        ))

        messages = manager._prepare_messages_for_api_with_conversation(manager.get_conversation(conv.metadata["id"]))

        assert messages[-1]["role"] == "user"
        assert messages[-1]["content"][0] == {"type": "text", "text": "看看这张图"}
        blocks = messages[-1]["content"]
        images = [block for block in blocks if block["type"] == "image_url"]
        assert len(images) == 1 and images[0]["image_url"]["url"].startswith("data:image/png;base64,")
        assert any(reference["blob"]["blob_id"] in block["text"] for block in blocks if block["type"] == "text")
        sources = manager._input_token_breakdown(messages)
        text_tokens = manager._rough_token_count_for_messages([
            {**messages[-1], "content": [block for block in blocks if block["type"] == "text"]},
        ])
        assert sources["user_input"] == text_tokens + 1568
        assert sum(sources.values()) == manager._rough_token_count_for_messages(messages)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@pytest.mark.parametrize("format", ["PNG", "JPEG", "GIF", "WEBP"])
@pytest.mark.parametrize("size, expected", [((32, 32), 1), ((33, 65), 6)])
def test_image_estimate_uses_pixel_dimensions_for_supported_formats(tmp_path, format, size, expected):
    storage = ChatStorage(storage_dir=str(tmp_path / "conversations"))
    manager = ChatManager(_DummyModelManager(), storage, PromptStorage(str(tmp_path / "prompts")))
    image = io.BytesIO()
    Image.new("RGB", size).save(image, format=format)
    conv = manager.create_conversation("图片词元")
    reference = storage.save_import_file(conv.metadata["id"], "image", image.getvalue(), mime_type=Image.MIME[format])
    content = manager._prepare_multimodal_messages([{"content": "看图", "image_refs": [reference]}])[0]["content"]
    text_tokens = manager._rough_token_count_for_messages([
        {"content": [block for block in content if block["type"] == "text"]},
    ])
    assert manager._rough_token_count_for_messages([{"content": content}]) == text_tokens + expected


def test_image_estimate_is_independent_of_compression_and_counts_each_image(tmp_path):
    storage = ChatStorage(storage_dir=str(tmp_path / "conversations"))
    manager = ChatManager(_DummyModelManager(), storage, PromptStorage(str(tmp_path / "prompts")))
    sizes = []
    conv = manager.create_conversation("图片词元")
    references = []
    for level in (0, 9):
        image = io.BytesIO()
        Image.new("RGB", (1537, 1023)).save(image, format="PNG", compress_level=level)
        raw = image.getvalue()
        sizes.append(len(raw))
        reference = storage.save_import_file(conv.metadata["id"], f"{level}.png", raw, mime_type="image/png")
        references.append(reference)
        content = manager._prepare_multimodal_messages([{"content": "", "image_refs": [reference]}])[0]["content"]
        text_tokens = manager._rough_token_count_for_messages([
            {"content": [block for block in content if block["type"] == "text"]},
        ])
        assert manager._rough_token_count_for_messages([{"content": content}]) == text_tokens + 1568
    assert sizes[0] > sizes[1] * 10
    content = manager._prepare_multimodal_messages([{"content": "看图", "image_refs": references}])[0]["content"]
    text_tokens = manager._rough_token_count_for_messages([
        {"content": [block for block in content if block["type"] == "text"]},
    ])
    assert manager._rough_token_count_for_messages([{"content": content}]) == text_tokens + 1568 * 2


def test_upload_import_accepts_images_as_image_references():
    tmp = tempfile.mkdtemp(prefix="chattree_image_upload_")
    try:
        storage = ChatStorage(storage_dir=os.path.join(tmp, "conversations"))
        prompts = PromptStorage(storage_dir=os.path.join(tmp, "prompts"))
        manager = ChatManager(_DummyModelManager(), storage, prompts)
        conv = manager.create_conversation("image upload")
        image = io.BytesIO()
        Image.new("RGB", (8, 8)).save(image, format="PNG")
        upload = UploadFile(
            filename="diagram.png",
            file=io.BytesIO(image.getvalue()),
            headers=Headers({"content-type": "image/png"}),
        )

        result = asyncio.run(upload_import_file(conv.metadata["id"], upload, manager))

        assert result["filename"] == "diagram.png"
        assert result["kind"] == "image"
        assert result["mime_type"] == "image/png"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_read_import_returns_binary_image_response():
    tmp = tempfile.mkdtemp(prefix="chattree_image_read_")
    try:
        storage = ChatStorage(storage_dir=os.path.join(tmp, "conversations"))
        prompts = PromptStorage(storage_dir=os.path.join(tmp, "prompts"))
        manager = ChatManager(_DummyModelManager(), storage, prompts)
        conv = manager.create_conversation("image read")
        image = io.BytesIO()
        Image.new("RGB", (8, 8)).save(image, format="PNG")
        storage.save_import_file(conv.metadata["id"], "diagram.png", image.getvalue(), mime_type="image/png")

        response = asyncio.run(read_import_file(conv.metadata["id"], "diagram.png", manager))

        assert response.media_type == "image/png"
        assert response.body == image.getvalue()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_multimodal_image_blocks_convert_for_provider_formats():
    image_url = "data:image/png;base64,aGVsbG8="
    messages = [Message({
        "id": "m",
        "role": Role.USER,
        "content": [
            {"type": "text", "text": "看看这张图"},
            {"type": "image_url", "image_url": {"url": image_url}},
        ],
        "timestamp": int(time()),
    })]

    openai = OpenAICompatibleProvider({"api_key": "test"}, _route("openai_responses"))
    _, responses_input = openai._convert_messages_to_responses_input(messages)
    assert responses_input[0]["content"] == [
        {"type": "input_text", "text": "看看这张图"},
        {"type": "input_image", "image_url": image_url},
    ]

    anthropic = AnthropicProvider({"api_key": "test"}, _route("anthropic_messages"))
    _, anthropic_messages = anthropic._convert_messages(messages)
    assert anthropic_messages[0]["content"] == [
        {"type": "text", "text": "看看这张图"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aGVsbG8="}},
    ]

    gemini = GeminiProvider({"api_key": "test"}, _route("gemini_generate_content"))
    _, gemini_messages = gemini._convert_messages(messages)
    assert gemini_messages[0]["parts"] == [
        {"text": "看看这张图"},
        {"inlineData": {"mimeType": "image/png", "data": "aGVsbG8="}},
    ]


@pytest.mark.parametrize("image_count", [1, 2])
def test_tool_images_use_each_provider_protocol_and_preserve_parallel_batch(image_count):
    url = "data:image/png;base64,aGVsbG8="
    content = [{"type": "text", "text": '{"kind":"image"}'}] + [
        {"type": "image_url", "image_url": {"url": url}} for _ in range(image_count)
    ]
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "image-call", "function": {"name": "read", "arguments": "{}"}},
            {"id": "text-call", "function": {"name": "read", "arguments": "{}"}},
        ]},
        {"role": "tool", "name": "read", "tool_call_id": "image-call", "content": content},
        {"role": "tool", "name": "read", "tool_call_id": "text-call", "content": '{"content":"文字"}'},
    ]
    responses = OpenAICompatibleProvider({"api_key": "test"}, _route("openai_responses"))
    _, inputs = responses._convert_messages_to_responses_input(messages)
    assert inputs[2]["output"] == [{"type": "input_text", "text": '{"kind":"image"}'}] + [
        {"type": "input_image", "image_url": url} for _ in range(image_count)
    ]
    chat = OpenAICompatibleProvider({"api_key": "test"}, _route("openai_chat_completions"))
    converted = chat._convert_messages(messages)
    assert [item["role"] for item in converted] == ["assistant", "tool", "tool", "user"]
    assert converted[1]["content"] == '{"kind":"image"}'
    assert converted[3]["content"][1] == content[1]
    assert "image-call" in converted[3]["content"][0]["text"]
    anthropic = AnthropicProvider({"api_key": "test"}, _route("anthropic_messages"))
    _, converted = anthropic._convert_messages(messages)
    results = converted[1]["content"]
    assert [block["type"] for block in results] == ["tool_result", "tool_result"]
    assert results[0]["content"][1] == {
        "type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aGVsbG8="},
    }
    gemini = GeminiProvider({"api_key": "test"}, _route("gemini_generate_content"))
    _, converted = gemini._convert_messages(messages)
    assert [part["functionCall"]["id"] for part in converted[0]["parts"]] == ["image-call", "text-call"]
    assert converted[1] == {"role": "user", "parts": [
        {"functionResponse": {
            "id": "image-call", "name": "read", "response": {"kind": "image"},
            "parts": [{"inlineData": {"mimeType": "image/png", "data": "aGVsbG8="}} for _ in range(image_count)],
        }},
        {"functionResponse": {"id": "text-call", "name": "read", "response": {"content": "文字"}}},
    ]}


if __name__ == "__main__":
    main()
