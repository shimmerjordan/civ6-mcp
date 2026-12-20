"""Provider-neutral request types and the streaming backend interface."""

from __future__ import annotations

import base64
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

log = logging.getLogger(__name__)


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
    # Progress for whoever shows the answer being prepared. The router calls
    # on_attempt(backend name, the backend that just failed or "", its error)
    # before it asks each model; backends pass the model's reasoning, when it
    # streams any, to on_reasoning. Neither is sent anywhere.
    on_attempt: Callable[[str, str, str], None] | None = field(
        default=None, repr=False, compare=False
    )
    on_reasoning: Callable[[str], None] | None = field(
        default=None, repr=False, compare=False
    )


def notify(hook: Callable[..., None] | None, *args: Any) -> None:
    """Call a progress hook; a failing hook never breaks the answer."""
    if hook is None:
        return
    try:
        hook(*args)
    except Exception:
        log.debug("progress hook failed", exc_info=True)


class ThinkSplitter:
    """Separates a ``<think>…</think>`` block at the start of streamed text.

    Some OpenAI-compatible servers put the model's reasoning into the answer
    text itself instead of a separate field. Left there it would be shown
    and spoken; this hands it to ``on_reasoning`` instead. Only a block at
    the very start counts, so an answer that merely mentions the tag is kept.
    """

    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self) -> None:
        self._state = "start"  # start | think | after (the block ended) | text
        self._buf = ""

    def feed(self, text: str) -> list[tuple[str, str]]:
        """(kind, text) pieces, kind "think" or "text", in order."""
        out: list[tuple[str, str]] = []
        self._buf += text
        while self._buf:
            if self._state == "text":
                out.append(("text", self._buf))
                self._buf = ""
            elif self._state == "after":  # drop the blank lines before the answer
                self._buf = self._buf.lstrip()
                if self._buf:
                    self._state = "text"
            elif self._state == "start":
                head = self._buf.lstrip()
                if head.startswith(self.OPEN):
                    self._state = "think"
                    self._buf = head[len(self.OPEN) :]
                elif self.OPEN.startswith(head):
                    break  # could still become "<think>": wait for more
                else:
                    self._state = "text"
            else:  # think
                end = self._buf.find(self.CLOSE)
                if end >= 0:
                    if end:
                        out.append(("think", self._buf[:end]))
                    self._buf = self._buf[end + len(self.CLOSE) :]
                    self._state = "after"
                    continue
                keep = _partial_suffix(self._buf, self.CLOSE)
                if len(self._buf) > keep:
                    out.append(("think", self._buf[: len(self._buf) - keep]))
                    self._buf = self._buf[len(self._buf) - keep :]
                break
        return out

    def flush(self) -> list[tuple[str, str]]:
        buf, self._buf = self._buf, ""
        if not buf:
            return []
        return [("think" if self._state == "think" else "text", buf)]


def _partial_suffix(text: str, tag: str) -> int:
    """Length of the longest end of ``text`` that starts ``tag`` (a tag cut in two)."""
    for n in range(min(len(tag) - 1, len(text)), 0, -1):
        if tag.startswith(text[-n:]):
            return n
    return 0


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
