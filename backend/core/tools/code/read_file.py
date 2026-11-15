from __future__ import annotations

import asyncio
from typing import Any, Dict
from PIL import UnidentifiedImageError
from ...model.providers.multimodal import image_content, normalize_image
from ...persistence.blob_store import BlobStore

from . import common, patch
from ...persistence.run_repository import SQLiteRunRepository


class ReadFileTool(common._CodeTool):
    @property
    def name(self) -> str:
        return "read"

    @property
    def description(self) -> str:
        return (
            "Read UTF-8 workspace files, inspect PNG/JPEG/WebP/GIF images, or restore a persisted tool result. "
            "Read images when visual inspection is needed; image inputs require the current model to support vision. "
            "Images are returned at original resolution; animated images use the first frame. "
            "Choose exactly one input: path, "
            "non-empty targets, attachment_id, or tool_result_id. Use this instead of shell for cat/head/tail/type/Get-Content/sed. "
            "File reads return numbered lines by default. Explicit read lengths are returned in full "
            "without tool-result preview or round-budget truncation; omitted lengths use default limits. "
            "Embedded base64 data URLs are shown as references, leaving surrounding source intact. "
            "Each reference gives tool_result_id, offset and length in the saved original tool result. "
            "Use tool_result_id with offset and a bounded limit to read the original encoding when needed; "
            "these raw-result reads are not replaced again. Keep reference markers out of file edits."
        )

    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "path": {"type": "string", "description": "Workspace-relative path of one text file or image."},
                "attachment_id": {"type": "string", "description": "Immutable attachment blob id from conversation context. Do not combine with path, targets or tool_result_id."},
                "tool_result_id": {
                    "type": "string",
                    "description": "Persisted tool result id. Do not combine with path, targets or attachment_id.",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Zero-based character offset for tool_result_id or text attachment_id reads.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Maximum characters for tool_result_id or text attachment_id reads. An explicit limit is returned in full.",
                },
                "targets": {
                    "type": "array",
                    "minItems": 1,
                    "description": "Batch file reads. Do not combine with path or tool_result_id. Specify a length for every target to keep the full batch result.",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "path": {"type": "string"},
                            "start_line": {"type": "integer", "minimum": 1},
                            "line_count": {"type": "integer", "minimum": 1, "description": "Explicit line count is returned without the default character cap."},
                            "max_chars": {"type": "integer", "minimum": 1, "description": "Explicit character limit is returned in full."},
                        },
                        "required": ["path"],
                    },
                },
                "start_line": {"type": "integer", "minimum": 1},
                "line_count": {"type": "integer", "minimum": 1, "description": "Explicit line count is returned without the default character cap."},
                "max_chars_per_file": {"type": "integer", "minimum": 1, "description": "Explicit character limit per file is returned in full."},
                "format": {"type": "string", "enum": ["numbered", "raw", "json"]},
            },
        }

    async def execute(self, **kwargs) -> str | list[Dict[str, Any]]:
        return await asyncio.to_thread(self._execute_sync, dict(kwargs))

    def _execute_sync(self, kwargs: Dict[str, Any]) -> str | list[Dict[str, Any]]:
        event_sink = common._tool_event_sink(kwargs)
        if sum(bool(kwargs.get(key)) for key in ("path", "targets", "attachment_id", "tool_result_id")) > 1:
            return common._error("invalid_path", "只允许选择一种读取来源。")
        if kwargs.get("attachment_id"):
            context = kwargs["_runtime_context"]
            try:
                data, mime_type = context["storage"].read_attachment(context["conversation_id"], kwargs["attachment_id"])
            except KeyError:
                return common._error("not_found", "附件不存在。")
            if mime_type.startswith("image/"):
                if any(key in kwargs for key in ("start_line", "line_count", "max_chars_per_file", "offset", "limit")):
                    return common._error("invalid_image_parameters", "图片读取不接受文字行数或字符限制。")
                if not context["model_route"]["capabilities"]["supports_vision"]:
                    return common._error("vision_unsupported", "当前模型不支持图片输入。")
                return [
                    {"type": "text", "text": common._json({"attachment_id": kwargs["attachment_id"], "kind": "image", "mime_type": mime_type})},
                    image_content(data, mime_type),
                ]
            offset = max(0, int(kwargs.get("offset") or 0))
            limit = max(1, int(kwargs.get("limit") or kwargs.get("max_chars_per_file") or self.config.max_read_chars))
            text = data.decode("utf-8")
            return common._json({
                "attachment_id": kwargs["attachment_id"], "offset": offset, "content": text[offset:offset + limit],
                **({"next_offset": offset + limit} if offset + limit < len(text) else {}),
            })
        if kwargs.get("tool_result_id"):
            common._emit_tool_observation(
                event_sink,
                "tool_progress",
                status="running",
                progress={"phase": "read_tool_result", "tool_result_id": kwargs.get("tool_result_id")},
            )
            return self._read_tool_result(kwargs)
        targets = patch._read_targets(kwargs)
        if not targets:
            return common._error("invalid_path", "path or targets is required")
        output_format = str(kwargs.get("format") or "numbered")
        files: list[Dict[str, Any]] = []
        images: list[Dict[str, Any]] = []
        observations = common._file_observations(kwargs)
        for target_spec in targets:
            raw_path = target_spec["path"]
            try:
                target = self.workspace.check_read(raw_path)
            except common.CodeToolError as exc:
                files.append({"path": str(raw_path), "error": {"type": exc.error_type, "message": str(exc)}})
                continue
            if target.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp"}:
                route = (kwargs.get("_runtime_context") or {}).get("model_route") or {}
                if not (route.get("capabilities") or {}).get("supports_vision"):
                    files.append({"path": str(raw_path), "error": {"type": "vision_unsupported", "message": "当前模型不支持图片输入。"}})
                    continue
                if any(key in target_spec or key in kwargs for key in ("start_line", "line_count", "max_chars", "max_chars_per_file")):
                    files.append({"path": str(raw_path), "error": {"type": "invalid_image_parameters", "message": "图片读取不接受文字行数或字符限制。"}})
                    continue
                try:
                    with common._path_locks([target]):
                        data, mime_type, size, animated = normalize_image(target.read_bytes())
                except (OSError, ValueError, UnidentifiedImageError) as exc:
                    files.append({"path": str(raw_path), "error": {"type": "invalid_image", "message": str(exc)}})
                    continue
                images.append(image_content(data, mime_type))
                files.append({
                    "path": self.workspace.relative(target), "kind": "image", "mime_type": mime_type,
                    "width": size[0], "height": size[1], "image_index": len(images),
                    **({"frame": 0, "note": "动态图像已取首帧"} if animated else {}),
                })
                continue
            start_line = max(1, int(target_spec.get("start_line") or kwargs.get("start_line") or 1))
            line_count = target_spec.get("line_count", kwargs.get("line_count"))
            requested_max_chars = target_spec.get("max_chars", kwargs.get("max_chars_per_file"))
            max_chars = (
                max(1, int(requested_max_chars)) if requested_max_chars is not None
                else None if line_count is not None else self.config.max_read_chars
            )
            with common._path_locks([target]):
                payload = patch._read_payload(
                    workspace=self.workspace,
                    target=target,
                    start_line=start_line,
                    line_count=int(line_count) if line_count is not None else None,
                    max_chars=max_chars,
                    output_format=output_format,
                )
                if "error" not in payload:
                    if start_line == 1 and not payload["truncated"]:
                        observations[str(target)] = patch._file_version(target)
                    elif observations.get(str(target)) not in (None, patch._file_version(target)):
                        observations.pop(str(target), None)
            files.append(payload)
            common._emit_tool_observation(
                event_sink,
                "tool_progress",
                status="running",
                progress={
                    "phase": "read_file",
                    "path": self.workspace.relative(target),
                    "completed_files": len(files),
                    "target_count": len(targets),
                },
            )
        text = common._json(files[0] if len(files) == 1 else {"files": files})
        return [{"type": "text", "text": text}, *images] if images else text

    def _read_tool_result(self, kwargs: Dict[str, Any]) -> str | list[Dict[str, Any]]:
        source = self._runtime_run_repository(kwargs)
        if source is None:
            return common._error("tool_result_unavailable", "canonical tool result repository is not configured")
        repository, conversation_id = source
        tool_result_id = str(kwargs.get("tool_result_id") or "").strip()
        if not tool_result_id:
            return common._error("invalid_path", "tool_result_id is required")
        offset = max(0, int(kwargs.get("offset") or 0))
        requested_limit = kwargs.get("limit") or kwargs.get("max_chars_per_file") or self.config.max_read_chars
        limit = max(1, int(requested_limit))
        try:
            result = repository.get_tool_result_slice(
                conversation_id,
                tool_result_id,
                offset=offset,
                limit=limit,
            )
        except KeyError:
            result = None
        if result is None:
            with repository.persistence.connect() as conn:
                parent = conn.execute(
                    "SELECT json_extract(settings_json, '$.sidebar_parent_id') FROM conversations "
                    "WHERE id = ? AND json_extract(settings_json, '$.supervised') = 1 AND deleted_at IS NULL",
                    (conversation_id,),
                ).fetchone()
            if parent and parent[0]:
                result = repository.get_tool_result_slice(parent[0], tool_result_id, offset=offset, limit=limit)
        if result is None:
            return common._error("not_found", "tool result not found", tool_result_id=tool_result_id)
        payload = {
            "source": "tool_result",
            "tool_result_id": tool_result_id,
            "offset": offset,
            "content": result.get("content", ""),
        }
        next_offset = result.get("next_offset")
        if next_offset is not None:
            payload["next_offset"] = next_offset
            payload["read_more"] = {
                "tool_result_id": tool_result_id,
                "offset": next_offset,
                "limit": limit,
            }
        image_refs = result.get("image_refs") or []
        if image_refs and offset == 0:
            route = (kwargs.get("_runtime_context") or {}).get("model_route") or {}
            if not (route.get("capabilities") or {}).get("supports_vision"):
                return common._error("vision_unsupported", "当前模型不支持图片输入。")
            payload["image_refs"] = image_refs
            blobs = BlobStore(repository.persistence)
            return [
                {"type": "text", "text": common._json(payload)},
                *[image_content(blobs.get_bytes_by_id(ref["blob"]["blob_id"]), ref["blob"]["mime_type"]) for ref in image_refs],
            ]
        return common._json(payload)

    def _runtime_run_repository(
        self,
        kwargs: Dict[str, Any],
    ) -> tuple[SQLiteRunRepository, str] | None:
        context = kwargs.get("_runtime_context")
        if not isinstance(context, dict):
            return None
        conversation_id = str(context.get("conversation_id") or "")
        if not conversation_id:
            return None
        persistence = context.get("persistence")
        if persistence is not None and hasattr(persistence, "connect"):
            return SQLiteRunRepository(persistence), conversation_id
        return None
