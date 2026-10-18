import base64
from html import escape
from io import BytesIO

from PIL import Image

from typing import Any, Dict, List, Optional, Tuple


def parse_data_image_url(url: str) -> Optional[Tuple[str, str]]:
    prefix = "data:"
    marker = ";base64,"
    if not isinstance(url, str) or not url.startswith(prefix) or marker not in url:
        return None
    header, data = url[len(prefix):].split(marker, 1)
    if not header.startswith("image/") or not data:
        return None
    return header, data


def normalize_image(data: bytes) -> tuple[bytes, str, tuple[int, int], bool]:
    """校验支持的栅格编码；动态图像明确使用首帧，保持原分辨率。"""
    with Image.open(BytesIO(data)) as image:
        if image.format not in {"PNG", "JPEG", "WEBP", "GIF"}:
            raise ValueError(f"不支持的图片编码：{image.format}")
        mime_type = Image.MIME[image.format]
        size = image.size
        animated = bool(getattr(image, "is_animated", False))
        image.load()
        if animated:
            output = BytesIO()
            image.convert("RGBA").save(output, format="PNG")
            data, mime_type = output.getvalue(), "image/png"
    return data, mime_type, size, animated


def image_content(data: bytes, mime_type: str) -> Dict[str, Any]:
    return {
        "type": "image_url",
        "image_url": {"url": f"data:{mime_type};base64,{base64.b64encode(data).decode('ascii')}"},
    }


def to_openai_responses_content(content: Any) -> Any:
    if not isinstance(content, list):
        return content
    converted: List[Dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict):
            converted.append({"type": "input_text", "text": str(block)})
            continue
        block_type = block.get("type")
        if block_type == "text":
            converted.append({"type": "input_text", "text": block.get("text", "")})
        elif block_type == "image_url":
            image_url = (block.get("image_url") or {}).get("url")
            if image_url:
                converted.append({"type": "input_image", "image_url": image_url})
        else:
            converted.append(block)
    return converted


def to_anthropic_content(content: Any) -> Any:
    if not isinstance(content, list):
        return content
    converted: List[Dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict):
            converted.append({"type": "text", "text": str(block)})
            continue
        block_type = block.get("type")
        if block_type == "text":
            converted.append({"type": "text", "text": block.get("text", "")})
        elif block_type == "image_url":
            parsed = parse_data_image_url((block.get("image_url") or {}).get("url"))
            if parsed:
                media_type, data = parsed
                converted.append({
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media_type,
                        "data": data,
                    },
                })
        else:
            converted.append(block)
    return converted


def to_gemini_parts(content: Any) -> List[Dict[str, Any]]:
    if not isinstance(content, list):
        return [{"text": str(content)}]
    parts: List[Dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict):
            parts.append({"text": str(block)})
            continue
        block_type = block.get("type")
        if block_type == "text":
            parts.append({"text": block.get("text", "")})
        elif block_type == "image_url":
            parsed = parse_data_image_url((block.get("image_url") or {}).get("url"))
            if parsed:
                mime_type, data = parsed
                parts.append({"inlineData": {"mimeType": mime_type, "data": data}})
        else:
            text = block.get("text") or str(block)
            parts.append({"text": text})
    return parts


def standalone_tool_content(message: Dict[str, Any]) -> str:
    """独立工具信息保留来源，不能被提升为用户指令。"""
    return (
        '<codex_delegation>\n'
        f'  <source_thread_id>{escape(message["source_conversation_id"])}</source_thread_id>\n'
        f'  <source_run_id>{escape(message["source_run_id"])}</source_run_id>\n'
        f'  <input>{escape(str(message["content"]))}</input>\n'
        '</codex_delegation>'
    )
