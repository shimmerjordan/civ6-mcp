"""Per-role fallback chains.

A role (``fast``, ``strategist``, ``briefing``) lists models in order. The
router tries them in turn and only moves on if a backend fails before
producing any text; once words have been spoken a mid-answer failure is
raised instead of silently switching voice. A failing backend sits out a
short cooldown. Each entry has its own reasoning effort, and entries for
text-only models never receive the game screenshot.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from civ_mcp.mentor.config import HTTP_KINDS, MentorConfig, RoleConfig
from civ_mcp.mentor.llm.base import (
    BackendError,
    ChatBackend,
    ChatMessage,
    ChatRequest,
    notify,
)

log = logging.getLogger(__name__)


@dataclass
class _Health:
    failures: int = 0
    cooldown_until: float = 0.0
    last_error: str = ""


@dataclass
class RouteOpts:
    """How one chain entry is called."""

    effort: str | None = (
        None  # None: the request's effort (CLI backends bake it into argv)
    )
    vision: bool = True  # False: the screenshot is left out for this model


@dataclass
class RoleRouter:
    role_name: str
    role: RoleConfig
    backends: list[ChatBackend]
    unavailable: dict[str, str] = field(default_factory=dict)
    opts: list[RouteOpts] = field(default_factory=list)  # parallel to backends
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

    def _opt(self, index: int) -> RouteOpts:
        return self.opts[index] if index < len(self.opts) else RouteOpts()

    def _ordered(self) -> list[int]:
        now = time.monotonic()
        ready = [
            i
            for i, b in enumerate(self.backends)
            if self._health.get(b.name, _Health()).cooldown_until <= now
        ]
        return ready or list(range(len(self.backends)))

    def takes_images(self) -> bool:
        """Whether the model asked first accepts the game screenshot."""
        order = self._ordered()
        return bool(order) and self._opt(order[0]).vision

    def _request_for(self, index: int, req: ChatRequest) -> ChatRequest:
        opt = self._opt(index)
        changes: dict[str, Any] = {}
        if req.effort_override is not None:
            # The player's thinking depth wins over the row's own effort. Command-line
            # backends read effort_override themselves (it picks their process).
            if req.reasoning_effort != req.effort_override:
                changes["reasoning_effort"] = req.effort_override
        elif opt.effort is not None:
            changes["reasoning_effort"] = opt.effort
        if not opt.vision and any(m.images for m in req.messages):
            changes["messages"] = [
                dataclasses.replace(m, images=[]) if m.images else m
                for m in req.messages
            ]
        return dataclasses.replace(req, **changes) if changes else req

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
        failed = ("", "")  # the backend that failed just before, and why
        for index in self._ordered():
            backend = self.backends[index]
            produced = False
            notify(req.on_attempt, backend.name, *failed)
            try:
                async for delta in backend.stream(self._request_for(index, req)):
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
                failed = (backend.name, str(exc))
        raise BackendError(
            f"All backends failed for role {self.role_name!r}: " + " | ".join(errors)
        )

    async def complete(self, req: ChatRequest) -> str:
        return "".join([delta async for delta in self.stream(req)])

    async def prewarm(self) -> None:
        for index in self._ordered()[:1]:
            try:
                await self.backends[index].prewarm()
            except Exception as exc:
                log.debug("prewarm failed for %s: %s", self.backends[index].name, exc)

    def prefer_effort(self, effort: str | None) -> None:
        """The effort most requests will now carry (the player's thinking depth).

        Command-line backends start their spare process with it, so the next
        question does not wait for a process with the new effort. None goes
        back to each row's own effort.
        """
        for backend in self.backends:
            prefer = getattr(backend, "prefer_effort", None)
            if prefer is not None:
                try:
                    prefer(effort, role=self.role_name)
                except Exception as exc:
                    log.debug("prefer_effort failed for %s: %s", backend.name, exc)

    def describe(self) -> list[str]:
        """Backend names with their effort, for status displays."""
        out = []
        for i, b in enumerate(self.backends):
            effort = self._opt(i).effort
            if effort is None:
                effort = getattr(b, "effort", "") or ""
            out.append(f"{b.name}（{effort}）" if effort else b.name)
        return out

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
        resolve_agy_cli,
        resolve_qoder_cli,
    )
    from civ_mcp.mentor.llm.openai_backend import (
        OpenAIChatBackend,
        OpenAIResponsesBackend,
        client_for,
    )

    role = cfg.roles.get(role_name)
    if role is None:
        raise ValueError(f"Unknown role {role_name!r}")
    clients = clients if clients is not None else {}
    backends: list[ChatBackend] = []
    opts: list[RouteOpts] = []
    unavailable: dict[str, str] = {}
    workdir = cfg.data_dir / "cli-workdir"

    for entry in role.chain:
        provider_name, model = entry.provider, entry.model
        provider = cfg.providers[provider_name]
        effort = cfg.entry_effort(role, entry)
        vision = cfg.entry_vision(entry)
        label = entry.label
        if provider.kind in HTTP_KINDS:
            if not model:
                unavailable[label] = "没写模型名（在“模型”页选一个模型）"
                continue
            client = client_for(cfg, provider_name, clients)
            if client is None:
                unavailable[label] = (
                    "没有 API key（在控制面板“模型”页填写，或 civ-mentor set-key "
                    + provider_name
                    + "）"
                )
                continue
            if provider.kind == "openai":
                backend: Any = OpenAIResponsesBackend(
                    client, model, name=provider_name, extra_body=provider.extra_body
                )
            else:
                backend = OpenAIChatBackend(
                    client,
                    model,
                    name=provider_name,
                    effort_style=provider.effort_style,
                    base_url=provider.base_url,
                    extra_body=provider.extra_body,
                )
            backends.append(backend)
            opts.append(RouteOpts(effort=effort, vision=vision))
        elif provider.kind in ("qodercn", "agy"):
            if provider.kind == "qodercn":
                cli, reason = resolve_qoder_cli(
                    provider.cli,
                    [cfg.qoder_dir, cfg.legacy_tool_dirs["qoder"]],
                )
            else:
                cli, reason = resolve_agy_cli(provider.cli)
            if cli is None:
                unavailable[label] = reason
                continue
            # Effort is part of the CLI's command line, so it is fixed per process.
            # Roles share one backend per CLI, model and effort, so they share its warm spare.
            shared_key = f"cli:{provider_name}:{model}:{effort}"
            if shared_key in clients:
                shared = clients[shared_key]
                # This role asks with the configured effort until the player picks a depth.
                shared.prefer_effort(None, role=role_name)
                backends.append(shared)
                opts.append(RouteOpts(effort=None, vision=vision))
                continue
            env = dict(provider.env)
            if provider.proxy:
                env.setdefault("HTTPS_PROXY", provider.proxy)
                env.setdefault("HTTP_PROXY", provider.proxy)
            if provider.kind == "qodercn":
                from civ_mcp.mentor.config import get_secret

                secret = get_secret(cfg, provider_name)
                if secret:
                    env.setdefault("QODERCN_PERSONAL_ACCESS_TOKEN", secret)
                # Effort "none" turns Qoder's thinking off: measured 2026-12-20, DeepSeek-Flash
                # then starts answering in 1.4 s instead of 7.5 s for Auto.
                protocol: Any = QoderProtocol(
                    model=model,
                    thinking="disabled" if effort == "none" else "",
                    reasoning_effort="" if effort == "none" else effort,
                    extra_args=provider.extra_args,
                )
            else:
                protocol = AgyProtocol(
                    model=model, effort=effort, extra_args=provider.extra_args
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
            backend.effort = effort
            backend.prefer_effort(None, role=role_name)
            clients[shared_key] = backend
            backends.append(backend)
            opts.append(RouteOpts(effort=None, vision=vision))
        else:
            unavailable[label] = f"未知的提供方类型 {provider.kind!r}"
    return RoleRouter(
        role_name=role_name,
        role=role,
        backends=backends,
        unavailable=unavailable,
        opts=opts,
    )
