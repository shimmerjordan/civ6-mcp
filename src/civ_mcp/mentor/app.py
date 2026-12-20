"""Builds a ready-to-run :class:`Mentor` from ``mentor.toml``."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from civ_mcp.mentor.brain.mentor import Mentor, MentorParts
from civ_mcp.mentor.config import MentorConfig, get_secret
from civ_mcp.mentor.game.briefing import BriefingBuilder
from civ_mcp.mentor.game.store import GameStore, LogFeeds

log = logging.getLogger(__name__)


def logs_dir(cfg: MentorConfig) -> Path:
    from civ_mcp.sources.paths import get_logs_dir

    return Path(cfg.game.logs_dir) if cfg.game.logs_dir else get_logs_dir()


def local_player_id(cfg: MentorConfig) -> int | None:
    value = cfg.game.local_player.strip()
    return int(value) if value.isdigit() else None


def openai_client(
    cfg: MentorConfig, clients: dict[str, Any], provider: str = "openai"
) -> Any | None:
    from civ_mcp.mentor.llm.openai_backend import client_for

    if provider not in cfg.providers:
        return None
    return client_for(cfg, provider, clients)


def build_stt(
    cfg: MentorConfig, clients: dict[str, Any], notes: list[str]
) -> Any | None:
    from civ_mcp.mentor.stt.base import FallbackSTT

    engines: list[Any] = []
    for name in dict.fromkeys([cfg.stt.engine, cfg.stt.fallback]):
        if not name:
            continue
        if name == "sensevoice":
            from civ_mcp.mentor.stt.sensevoice import SenseVoiceSTT

            sv = SenseVoiceSTT(
                cfg.sensevoice_dir,
                num_threads=cfg.stt.num_threads,
                language=cfg.stt.language,
            )
            if sv.available():
                engines.append(sv)
            else:
                notes.append(
                    f"本地识别模型不在 {cfg.sensevoice_dir}（在控制面板“组件”页下载，或 civ-mentor models sensevoice）"
                )
        elif name == "openai":
            provider = cfg.stt.provider
            client = openai_client(cfg, clients, provider)
            if client is None:
                notes.append(
                    f"没有 {cfg.provider_label(provider)} 的 API key，云端语音识别不可用（在控制面板“模型”页填写）"
                )
                continue
            from civ_mcp.mentor.stt.openai_stt import OpenAISTT

            engines.append(
                OpenAISTT(
                    client,
                    model=cfg.stt.openai_model,
                    language=cfg.stt.language,
                    name=f"{provider}:{cfg.stt.openai_model}",
                )
            )
        else:
            notes.append(f"未知的语音识别引擎 {name!r}")
    return FallbackSTT(engines) if engines else None


def build_tts(cfg: MentorConfig, notes: list[str]) -> Any | None:
    from civ_mcp.mentor.tts.base import FallbackTTS

    engines: list[Any] = []
    for name in dict.fromkeys([cfg.tts.engine, cfg.tts.fallback]):
        if not name:
            continue
        if name == "edge":
            from civ_mcp.mentor.tts.edge import EdgeTTS

            engines.append(
                EdgeTTS(
                    cfg.tts.edge_voice, rate=cfg.tts.edge_rate, proxy=cfg.tts.edge_proxy
                )
            )
        elif name == "sapi":
            from civ_mcp.mentor.tts.sapi import SapiTTS

            engines.append(SapiTTS(cfg.tts.sapi_voice))
        else:
            notes.append(f"未知的语音合成引擎 {name!r}")
    return FallbackTTS(engines) if engines else None


ROLE_LABELS = {"fast": "快速回答", "strategist": "深度分析", "briefing": "回合提醒"}


def build_routers(
    cfg: MentorConfig, clients: dict[str, Any], notes: list[str]
) -> dict[str, Any]:
    """{"fast", "strategist", "briefing"} -> router or None (stage turned off).

    The briefing stage without models of its own uses the fast stage's router.
    """
    from civ_mcp.mentor.llm.router import build_router

    routers: dict[str, Any] = {}
    for role in ("fast", "strategist", "briefing"):
        rc = cfg.roles.get(role)
        if rc is None or not rc.enabled:
            routers[role] = None
            continue
        if role == "briefing" and not rc.chain:
            routers[role] = routers.get("fast")
            continue
        router = build_router(cfg, role, clients=clients)
        for backend, reason in router.unavailable.items():
            notes.append(f"{ROLE_LABELS[role]}的 {backend} 不可用：{reason}")
        routers[role] = router
    return routers


def build_parts(cfg: MentorConfig, *, audio: bool = True) -> MentorParts:
    notes: list[str] = []
    clients: dict[str, Any] = {}
    routers = build_routers(cfg, clients, notes)
    parts = MentorParts(
        stt=build_stt(cfg, clients, notes) if audio else None,
        tts=build_tts(cfg, notes),
        fast=routers["fast"],
        strategist=routers["strategist"],
        briefing=routers["briefing"],
        notes=notes,
    )
    if audio:
        from civ_mcp.mentor.audio.devices import resolve_device
        from civ_mcp.mentor.audio.mic import MicRecorder
        from civ_mcp.mentor.audio.player import AudioPlayer

        try:
            parts.player = AudioPlayer(
                device=resolve_device(cfg.audio.output_device, "output"),
                volume=cfg.tts.volume,
            )
            parts.player.start()
        except Exception as exc:
            notes.append(f"打不开扬声器：{exc}")
            parts.player = None
        try:
            parts.mic = MicRecorder(
                device=resolve_device(cfg.audio.input_device, "input"),
                preroll_ms=cfg.audio.preroll_ms,
                max_seconds=cfg.audio.max_utterance_s,
            )
            parts.mic.start()
        except Exception as exc:
            notes.append(f"打不开麦克风：{exc}")
            parts.mic = None
    return parts


def build_mentor(
    cfg: MentorConfig,
    *,
    audio: bool = True,
    hud: bool = True,
    console: Any = None,
    on_event: Any = None,
) -> Mentor:
    from civ_mcp.mentor.game import capture
    from civ_mcp.mentor.trace import TraceLog

    parts = build_parts(cfg, audio=audio)
    ldir = logs_dir(cfg)
    store = GameStore(local_player=local_player_id(cfg))
    briefing = BriefingBuilder(
        store,
        logs_dir=ldir,
        scope=cfg.game.scope,
        external_refresh_s=cfg.coach.briefing_refresh_s,
    )
    overlay = None
    if hud and cfg.hud.enabled:
        from civ_mcp.mentor.hud.overlay import Overlay

        overlay = Overlay(
            font_size=cfg.hud.font_size,
            width_ratio=cfg.hud.width_ratio,
            bottom_margin=cfg.hud.bottom_margin,
            opacity=cfg.hud.opacity,
        )
        if not overlay.start():
            parts.notes.append(f"字幕窗口不可用：{overlay.error}")
            overlay = None
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    return Mentor(
        cfg,
        parts,
        store=store,
        briefing=briefing,
        feeds=LogFeeds(ldir),
        hud=overlay,
        trace_log=TraceLog(cfg.trace_path),
        capture_fn=capture.capture,
        window_fn=capture.detect_window,
        console=console,
        on_event=on_event,
    )


def close_parts(parts: MentorParts) -> None:
    for item in (parts.mic, parts.player):
        if item is not None:
            try:
                item.close()
            except Exception:
                pass
