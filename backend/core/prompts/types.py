from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Optional


@dataclass(frozen=True)
class PromptSection:
    """A model-visible prompt block inserted into the message list."""

    name: str
    role: str
    content: str
    priority: int = 100
    metadata: dict[str, Any] = field(default_factory=dict)

    def as_message(self) -> dict[str, Any]:
        message: dict[str, Any] = {
            "role": self.role,
            "content": self.content,
            "metadata": {**self.metadata, "prompt_section": self.name},
        }
        return message


@dataclass(frozen=True)
class RuntimePromptContext:
    """Runtime-specific prompt block supplied by the caller."""

    name: str
    content: str
    role: str = "system"
    metadata: dict[str, Any] = field(default_factory=dict)

    def as_section(self, *, priority: int = 15) -> PromptSection:
        metadata = {"runtime_context": self.name}
        metadata.update(self.metadata)
        return PromptSection(
            name=f"runtime_context:{self.name}",
            role=self.role,
            content=self.content,
            priority=priority,
            metadata=metadata,
        )


@dataclass(frozen=True)
class PromptBuildRequest:
    """Inputs needed to build provider-ready prompt messages."""

    base_messages: Iterable[dict[str, Any]]
    active_skill_names: Iterable[str] = ()
    extra_sections: Iterable[PromptSection] = ()
    runtime_context: Optional[RuntimePromptContext] = None
    capability_char_budget: Optional[int] = None
    include_available_capabilities: bool = True
    include_core_prompt: bool = True
    custom_system_prompt: Optional[str] = None
    custom_system_prompt_mode: str = "override"
    runtime_mode: str = "main"


def request_time_message() -> dict[str, Any]:
    """仅在发送时追加时间，避免重写可缓存的历史前缀。"""
    now = datetime.now().astimezone()
    offset = now.strftime("%z")
    zone = f"UTC{offset[0]}{int(offset[1:3])}"
    if offset[3:] != "00":
        zone += f":{offset[3:]}"
    return PromptSection(
        name="request_time",
        role="system",
        content=f"本次请求发送时间：{now:%Y-%m-%d %H:%M:%S} {zone}",
    ).as_message()
