"""Per-role fallback chains.

A role (``fast``, ``strategist``) lists backends in order. The router tries
them in turn and only moves on if a backend fails before producing any text;
once words have been spoken a mid-answer failure is raised instead of
silently switching voice. A failing backend sits out a short cooldown.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from civ_mcp.mentor.config import MentorConfig, RoleConfig, get_secret
from civ_mcp.mentor.llm.base import BackendError, ChatBackend, ChatMessage, ChatRequest

log = logging.getLogger(__name__)


@dataclass
class _Health:
    failures: int = 0
    cooldown_until: float = 0.0
    last_error: str = ""


@dataclass
class RoleRouter:
    role_name: str
    role: RoleConfig
    backends: list[ChatBackend]
    unavailable: dict[str, str] = field(default_factory=dict)
    cooldown_s: float = 60.0
    _health: dict[str, _Health] = field(default_factory=dict)
    last_backend: str | None = None

    def request(
        self, system: str, messages: list[ChatMessage], **overrides: Any
    ) -> ChatRequest:
        req = ChatRequest(
            system=system,
            messages=messages,
            max_output_tokens=self.role.max_output_tokens,
            reasoning_effort=self.role.reasoning_effort,
            service_tier=self.role.service_tier,
            temperature=self.role.temperature,
            timeout_s=self.role.timeout_s,
        )
        for key, value in overrides.items():
            setattr(req, key, value)
        return req

    def _ordered(self) -> list[ChatBackend]:
        now = time.monotonic()
        ready = [
            b
            for b in self.backends
            if self._health.get(b.name, _Health()).cooldown_until <= now
        ]
        return ready or list(self.backends)

    async def stream(self, req: ChatRequest) -> AsyncIterator[str]:
        if not self.backends:
            reasons = (
                "; ".join(f"{k}: {v}" for k, v in self.unavailable.items())
                or "empty chain"
            )
            raise BackendError(
                f"Role {self.role_name!r} has no usable backend ({reasons})"
            )
        errors: list[str] = []
        for backend in self._ordered():
            produced = False
            try:
                async for delta in backend.stream(req):
                    produced = True
                    self.last_backend = backend.name
                    yield delta
                self._health[backend.name] = _Health()
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                health = self._health.setdefault(backend.name, _Health())
                health.failures += 1
                health.last_error = str(exc)
                health.cooldown_until = time.monotonic() + self.cooldown_s
                log.warning(
                    "Backend %s failed for role %s: %s",
                    backend.name,
                    self.role_name,
                    exc,
                )
                if produced:
                    raise
                errors.append(f"{backend.name}: {exc}")
        raise BackendError(
            f"All backends failed for role {self.role_name!r}: " + " | ".join(errors)
        )

    async def complete(self, req: ChatRequest) -> str:
        return "".join([delta async for delta in self.stream(req)])

    async def prewarm(self) -> None:
        for backend in self._ordered()[:1]:
            try:
                await backend.prewarm()
            except Exception as exc:
                log.debug("prewarm failed for %s: %s", backend.name, exc)

    def status(self) -> list[dict[str, Any]]:
        rows = []
        for b in self.backends:
            h = self._health.get(b.name, _Health())
            rows.append(
                {
                    "backend": b.name,
                    "failures": h.failures,
                    "cooling_down": h.cooldown_until > time.monotonic(),
                    "last_error": h.last_error,
                }
            )
        for name, reason in self.unavailable.items():
            rows.append({"backend": name, "unavailable": reason})
        return rows

    async def aclose(self) -> None:
        for b in self.backends:
            try:
                await (
                    b.aclose()
                )  # backends shared between roles close twice; that is harmless
            except Exception:
                pass


def build_router(
    cfg: MentorConfig, role_name: str, *, clients: dict[str, Any] | None = None
) -> RoleRouter:
    """Instantiate the backends listed in ``roles.<role_name>.chain``."""
    from civ_mcp.mentor.llm.cli_backend import (
        AgyProtocol,
        QoderProtocol,
        StreamJsonCliBackend,
        resolve_cli,
        resolve_qoder_cli,
    )
    from civ_mcp.mentor.llm.openai_backend import (
        OpenAIChatBackend,
        OpenAIResponsesBackend,
        make_async_client,
    )

    role = cfg.roles.get(role_name)
    if role is None:
        raise ValueError(f"Unknown role {role_name!r}")
    clients = clients if clients is not None else {}
    backends: list[ChatBackend] = []
    unavailable: dict[str, str] = {}
    workdir = cfg.data_dir / "cli-workdir"

    for item in role.chain:
        provider_name, _, model = item.partition(":")
        provider = cfg.providers[provider_name]
        label = f"{provider_name}:{model or 'default'}"
        if provider.kind in ("openai", "openai_chat"):
            if not model:
                unavailable[label] = "没写模型名（写法：提供方:模型）"
                continue
            client = clients.get(provider_name)
            if client is None:
                key = get_secret(cfg, provider_name)
                if not key:
                    unavailable[label] = (
                        "没有 API key（在控制面板“设置”页填写，或 civ-mentor set-key "
                        + provider_name
                        + "）"
                    )
                    continue
                client = make_async_client(
                    key, base_url=provider.base_url, proxy=provider.proxy
                )
                clients[provider_name] = client
            cls = (
                OpenAIResponsesBackend
                if provider.kind == "openai"
                else OpenAIChatBackend
            )
            backends.append(cls(client, model, name=provider_name))
        elif provider.kind in ("qodercn", "agy"):
            if provider.kind == "qodercn":
                cli, reason = resolve_qoder_cli(provider.cli, cfg.data_dir / "bin")
                if cli is None:
                    unavailable[label] = reason
                    continue
            else:
                cli = provider.cli or provider.kind
                if resolve_cli(cli) is None:
                    unavailable[label] = f"没有找到 {cli} 命令（没安装或不在 PATH 里）"
                    continue
            # reasoning_effort "none" (the fast role) turns Qoder's thinking off: measured
            # 2026-12-20, DeepSeek-Flash then starts answering in 1.4 s instead of 7.5 s for Auto.
            thinking = "disabled" if role.reasoning_effort == "none" else ""
            # Roles share one backend per CLI, model and thinking mode, so they share its warm spare.
            shared_key = f"cli:{provider_name}:{model}:{thinking}"
            if shared_key in clients:
                backends.append(clients[shared_key])
                continue
            env = dict(provider.env)
            if provider.proxy:
                env.setdefault("HTTPS_PROXY", provider.proxy)
                env.setdefault("HTTP_PROXY", provider.proxy)
            secret = get_secret(cfg, provider_name)
            if secret and provider.kind == "qodercn":
                env.setdefault("QODERCN_PERSONAL_ACCESS_TOKEN", secret)
            if provider.kind == "qodercn":
                protocol: Any = QoderProtocol(
                    model=model, thinking=thinking, extra_args=provider.extra_args
                )
            else:
                protocol = AgyProtocol(
                    model=model,
                    effort=role.reasoning_effort,
                    extra_args=provider.extra_args,
                )
            backend = StreamJsonCliBackend(
                provider_name,
                cli,
                protocol,
                model=model,
                env=env,
                workdir=workdir / provider_name,
                keep_warm=provider.keep_warm,
            )
            clients[shared_key] = backend
            backends.append(backend)
        else:
            unavailable[label] = f"未知的提供方类型 {provider.kind!r}"
    return RoleRouter(
        role_name=role_name, role=role, backends=backends, unavailable=unavailable
    )
