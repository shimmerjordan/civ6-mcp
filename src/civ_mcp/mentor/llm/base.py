"""Provider-neutral request types and the streaming backend interface."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol


class BackendError(RuntimeError):
    """A backend failed before or while producing text."""


@dataclass
class ImageInput:
    data: bytes
    mime: str = "image/jpeg"
    detail: str = "auto"

    def data_url(self) -> str:
        return f"data:{self.mime};base64,{base64.b64encode(self.data).decode('ascii')}"

    def b64(self) -> str:
        return base64.b64encode(self.data).decode("ascii")


@dataclass
class ChatMessage:
    role: str  # "developer" (context), "user" or "assistant"
    text: str
    images: list[ImageInput] = field(default_factory=list)


@dataclass
class ChatRequest:
    system: str
    messages: list[ChatMessage]
    max_output_tokens: int = 400
    reasoning_effort: str = ""
    service_tier: str = ""
    temperature: float | None = None
    cache_key: str | None = None
    timeout_s: float = 30.0


@dataclass
class Usage:
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


class ChatBackend(Protocol):
    name: str
    model: str

    def stream(self, req: ChatRequest) -> AsyncIterator[str]:
        """Yield text deltas. Raises ``BackendError`` on failure."""
        ...

    async def prewarm(self) -> None:
        """Make the next request faster (open connections, start processes)."""
        ...

    async def aclose(self) -> None: ...


def flatten_for_cli(req: ChatRequest, *, include_system: bool = False) -> str:
    """Render a request as one prompt for backends that take a single message."""
    parts: list[str] = []
    if include_system and req.system:
        parts.append("【回答规则】\n" + req.system.strip())
    context = [m for m in req.messages if m.role == "developer"]
    dialogue = [m for m in req.messages if m.role != "developer"]
    for m in context:
        parts.append(m.text.strip())
    if len(dialogue) > 1:
        lines = ["【之前的对话】"]
        for m in dialogue[:-1]:
            speaker = "玩家" if m.role == "user" else "导师"
            lines.append(f"{speaker}：{m.text.strip()}")
        parts.append("\n".join(lines))
    if dialogue:
        parts.append(dialogue[-1].text.strip())
    return "\n\n".join(p for p in parts if p)
