"""OpenAI backends.

``OpenAIResponsesBackend`` talks to the official Responses API (used for the
fast spoken answers). ``OpenAIChatBackend`` speaks Chat Completions and covers
OpenAI-compatible services (SiliconFlow, DeepSeek, DashScope, local servers,
...). Those services take the reasoning effort in different ways; the
provider's ``effort_style`` says which (see :func:`effort_params`).
"""

from __future__ import annotations

import copy
import logging
import time
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlparse

from civ_mcp.mentor.llm.base import (
    BackendError,
    ChatRequest,
    ThinkSplitter,
    Usage,
    notify,
)

log = logging.getLogger(__name__)

# thinking_budget (tokens) for endpoints that take enable_thinking + thinking_budget.
THINKING_BUDGETS = {
    "minimal": 512,
    "low": 1024,
    "medium": 4096,
    "high": 16384,
    "xhigh": 32768,
    "max": 32768,
}


def make_async_client(
    api_key: str,
    *,
    base_url: str = "",
    proxy: str = "",
    headers: dict[str, str] | None = None,
    timeout_s: float = 60.0,
    max_retries: int = 1,
) -> Any:
    import openai

    http_client = openai.DefaultAsyncHttpxClient(proxy=proxy) if proxy else None
    return openai.AsyncOpenAI(
        api_key=api_key,
        base_url=base_url or None,
        http_client=http_client,
        default_headers=dict(headers) if headers else None,
        timeout=timeout_s,
        max_retries=max_retries,
    )


def client_for(cfg: Any, provider_name: str, clients: dict[str, Any]) -> Any | None:
    """The shared async client of an OpenAI-type provider; None without an API key."""
    if provider_name in clients:
        return clients[provider_name]
    from civ_mcp.mentor.config import get_secret

    key = get_secret(cfg, provider_name)
    if not key:
        return None
    p = cfg.providers[provider_name]
    clients[provider_name] = make_async_client(
        key, base_url=p.base_url, proxy=p.proxy, headers=p.headers
    )
    return clients[provider_name]


def guess_effort_style(base_url: str) -> str:
    """How an OpenAI-compatible endpoint takes the reasoning effort, from its address."""
    if not base_url.strip():
        return "reasoning_effort"  # api.openai.com
    host = (urlparse(base_url.strip()).hostname or "").lower()
    if any(h in host for h in ("siliconflow", "dashscope", "aliyuncs")):
        return "enable_thinking"
    if any(h in host for h in ("bigmodel.cn", "z.ai", "volces.com", "volcengine")):
        return "thinking_type"
    if any(h in host for h in ("deepseek.com", "moonshot")):
        return "none"  # these pick thinking by model name
    return "reasoning_effort"


def effort_params(style: str, effort: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """(request parameters, extra body fields) that carry ``effort`` in ``style``."""
    if not effort or style == "none":
        return {}, {}
    if style == "reasoning_effort":
        return {"reasoning_effort": "xhigh" if effort == "max" else effort}, {}
    if style == "enable_thinking":
        if effort == "none":
            return {}, {"enable_thinking": False}
        return {}, {
            "enable_thinking": True,
            "thinking_budget": THINKING_BUDGETS.get(effort, 4096),
        }
    if style == "thinking_type":
        return {}, {"thinking": {"type": "disabled" if effort == "none" else "enabled"}}
    return {}, {}


class OpenAIResponsesBackend:
    def __init__(
        self,
        client: Any,
        model: str,
        *,
        name: str = "openai",
        extra_body: dict[str, Any] | None = None,
    ):
        self.client = client
        self.model = model
        self.name = f"{name}:{model}"
        self.extra_body = copy.deepcopy(extra_body or {})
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
        if self.extra_body:
            params["extra_body"] = copy.deepcopy(self.extra_body)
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
                elif etype in (
                    "response.reasoning_summary_text.delta",
                    "response.reasoning_text.delta",
                ):
                    # Only sent when reasoning summaries are asked for (extra_body).
                    notify(req.on_reasoning, getattr(event, "delta", "") or "")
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

    def __init__(
        self,
        client: Any,
        model: str,
        *,
        name: str = "openai_chat",
        effort_style: str = "",
        base_url: str = "",
        extra_body: dict[str, Any] | None = None,
    ):
        self.client = client
        self.model = model
        self.name = f"{name}:{model}"
        self.effort_style = effort_style or guess_effort_style(base_url)
        self.extra_body = copy.deepcopy(extra_body or {})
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
        top, extra = effort_params(self.effort_style, req.reasoning_effort)
        params.update(top)
        extra.update(copy.deepcopy(self.extra_body))  # the provider's own settings win
        if req.temperature is not None:
            params["temperature"] = req.temperature
        if extra:
            params["extra_body"] = extra
        return params

    async def stream(self, req: ChatRequest) -> AsyncIterator[str]:
        # Thinking models send their reasoning as reasoning_content (DeepSeek,
        # SiliconFlow, DashScope), as reasoning (OpenRouter, newer vLLM) or
        # inside the text as a leading <think> block; none of it is answer text.
        splitter = ThinkSplitter()
        try:
            chunks = await self.client.chat.completions.create(
                **self.build_params(req), timeout=req.timeout_s
            )
            async for chunk in chunks:
                for choice in getattr(chunk, "choices", None) or []:
                    delta = getattr(choice, "delta", None)
                    for name in ("reasoning_content", "reasoning"):
                        thought = getattr(delta, name, None)
                        if isinstance(thought, str) and thought:
                            notify(req.on_reasoning, thought)
                            break
                    content = getattr(delta, "content", None)
                    if content:
                        for kind, text in splitter.feed(content):
                            if kind == "think":
                                notify(req.on_reasoning, text)
                            else:
                                yield text
            for kind, text in splitter.flush():
                if kind == "think":
                    notify(req.on_reasoning, text)
                else:
                    yield text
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
