"""OpenAI backends.

``OpenAIResponsesBackend`` talks to the official Responses API (used for the
fast spoken answers). ``OpenAIChatBackend`` speaks Chat Completions and covers
OpenAI-compatible services (DeepSeek, Qwen, local servers, ...).
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from typing import Any

from civ_mcp.mentor.llm.base import BackendError, ChatRequest, Usage

log = logging.getLogger(__name__)


def make_async_client(
    api_key: str,
    *,
    base_url: str = "",
    proxy: str = "",
    timeout_s: float = 60.0,
    max_retries: int = 1,
) -> Any:
    import openai

    http_client = openai.DefaultAsyncHttpxClient(proxy=proxy) if proxy else None
    return openai.AsyncOpenAI(
        api_key=api_key,
        base_url=base_url or None,
        http_client=http_client,
        timeout=timeout_s,
        max_retries=max_retries,
    )


class OpenAIResponsesBackend:
    def __init__(self, client: Any, model: str, *, name: str = "openai"):
        self.client = client
        self.model = model
        self.name = f"{name}:{model}"
        self.last_usage: Usage | None = None
        self._last_prewarm = 0.0

    def build_params(self, req: ChatRequest) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        for m in req.messages:
            if m.images and m.role == "user":
                content: Any = [{"type": "input_text", "text": m.text}] + [
                    {
                        "type": "input_image",
                        "image_url": img.data_url(),
                        "detail": img.detail,
                    }
                    for img in m.images
                ]
            else:
                content = m.text
            items.append({"role": m.role, "content": content})
        params: dict[str, Any] = {
            "model": self.model,
            "instructions": req.system,
            "input": items,
            "stream": True,
            "store": False,
            "max_output_tokens": max(16, req.max_output_tokens),
        }
        if req.reasoning_effort:
            params["reasoning"] = {"effort": req.reasoning_effort}
        if req.service_tier:
            params["service_tier"] = req.service_tier
        if req.cache_key:
            params["prompt_cache_key"] = req.cache_key
        if req.temperature is not None:
            params["temperature"] = req.temperature
        return params

    async def stream(self, req: ChatRequest) -> AsyncIterator[str]:
        params = self.build_params(req)
        try:
            events = await self.client.responses.create(**params, timeout=req.timeout_s)
        except Exception as exc:
            raise BackendError(f"{self.name}: {exc}") from exc
        try:
            async for event in events:
                etype = getattr(event, "type", "")
                if etype == "response.output_text.delta":
                    delta = getattr(event, "delta", "")
                    if delta:
                        yield delta
                elif etype == "response.completed":
                    self.last_usage = _usage_from(getattr(event, "response", None))
                elif etype == "response.incomplete":
                    self.last_usage = _usage_from(getattr(event, "response", None))
                    log.info(
                        "%s: response incomplete (likely max_output_tokens)", self.name
                    )
                elif etype in ("response.failed", "error"):
                    raise BackendError(f"{self.name}: {_error_text(event)}")
        except BackendError:
            raise
        except Exception as exc:
            raise BackendError(f"{self.name}: {exc}") from exc

    async def prewarm(self) -> None:
        """Open (or keep alive) the HTTPS connection before the question arrives."""
        now = time.monotonic()
        if now - self._last_prewarm < 3.0:
            return
        self._last_prewarm = now
        try:
            await self.client.models.retrieve(self.model, timeout=5.0)
        except Exception as exc:
            log.debug("%s prewarm failed: %s", self.name, exc)

    async def aclose(self) -> None:
        try:
            await self.client.close()
        except Exception:
            pass


class OpenAIChatBackend:
    """Chat Completions for OpenAI-compatible endpoints."""

    def __init__(self, client: Any, model: str, *, name: str = "openai_chat"):
        self.client = client
        self.model = model
        self.name = f"{name}:{model}"
        self.last_usage: Usage | None = None

    def build_params(self, req: ChatRequest) -> dict[str, Any]:
        messages: list[dict[str, Any]] = [{"role": "system", "content": req.system}]
        for m in req.messages:
            role = "system" if m.role == "developer" else m.role
            if m.images and m.role == "user":
                content: Any = [{"type": "text", "text": m.text}] + [
                    {"type": "image_url", "image_url": {"url": img.data_url()}}
                    for img in m.images
                ]
            else:
                content = m.text
            messages.append({"role": role, "content": content})
        params: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "max_tokens": max(16, req.max_output_tokens),
        }
        if req.reasoning_effort:
            params["reasoning_effort"] = req.reasoning_effort
        if req.temperature is not None:
            params["temperature"] = req.temperature
        return params

    async def stream(self, req: ChatRequest) -> AsyncIterator[str]:
        try:
            chunks = await self.client.chat.completions.create(
                **self.build_params(req), timeout=req.timeout_s
            )
            async for chunk in chunks:
                for choice in getattr(chunk, "choices", None) or []:
                    delta = getattr(getattr(choice, "delta", None), "content", None)
                    if delta:
                        yield delta
        except BackendError:
            raise
        except Exception as exc:
            raise BackendError(f"{self.name}: {exc}") from exc

    async def prewarm(self) -> None:
        return None

    async def aclose(self) -> None:
        try:
            await self.client.close()
        except Exception:
            pass


def _usage_from(response: Any) -> Usage | None:
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    details = getattr(usage, "input_tokens_details", None)
    return Usage(
        input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
        cached_tokens=int(getattr(details, "cached_tokens", 0) or 0) if details else 0,
        output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
    )


def _error_text(event: Any) -> str:
    response = getattr(event, "response", None)
    err = getattr(response, "error", None) if response is not None else None
    if err is None:
        err = getattr(event, "error", None) or event
    message = getattr(err, "message", None)
    return str(message or err)
