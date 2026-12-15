"""Environment-variable switches shared across the server.

Anything that deletes files, kills processes or opens a network listener
is opt-in. The benchmark harness sets the opt-ins it needs
in ``evals/civbench.py``; an interactive user gets the conservative default.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

_FALSE_VALUES = frozenset({"", "0", "false", "no", "off"})


def env_flag(name: str, environ: Mapping[str, str] | None = None) -> bool:
    """True when ``name`` is set to anything other than ''/0/false/no/off."""
    env = os.environ if environ is None else environ
    return env.get(name, "").strip().lower() not in _FALSE_VALUES


AUTO_RECOVER_ENV = "CIV_MCP_AUTO_RECOVER"


def auto_recover_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the server may kill and relaunch the game without being asked.

    Covers the two automatic recovery paths: repeated connection failures in
    any tool, and an AI-turn hang in end_turn. Off by default — both force-
    kill the game process and load a save over whatever was on screen. The
    explicit kill_game / restart_and_load tools are not affected.
    """
    return env_flag(AUTO_RECOVER_ENV, environ)


PRUNE_OLD_SAVES_ENV = "CIV_MCP_PRUNE_OLD_SAVES"


def prune_old_saves_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether 0_MCP_* saves this process did not write may be deleted.

    Off by default: per-turn cleanup then only rotates the saves written by
    the running server, and auto-boot leaves existing saves alone. On, the
    per-turn cleanup keeps the newest eight 0_MCP_* saves from any run and
    auto-boot deletes them all before loading its scenario.
    """
    return env_flag(PRUNE_OLD_SAVES_ENV, environ)


READ_ONLY_ENV = "CIV_MCP_READ_ONLY"
ADVISOR_MODE_ENV = "CIV_MCP_ADVISOR_MODE"
LOG_SCOPE_ENV = "CIV_MCP_LOG_SCOPE"
LOCAL_PLAYER_ENV = "CIV_MCP_LOCAL_PLAYER"
LOGS_DIR_ENV = "CIV_MCP_LOGS_DIR"
SAVES_DIR_ENV = "CIV_MCP_SAVES_DIR"
CAPTURES_DIR_ENV = "CIV_MCP_CAPTURES_DIR"
DATA_DIR_ENV = "CIV_MCP_DATA_DIR"
TARGET_TURN_ENV = "CIV_MCP_TARGET_TURN"
MATCH_ID_ENV = "CIV_MCP_MATCH_ID"
ADVISOR_PROFILE_ENV = "CIV_MCP_ADVISOR_PROFILE"
TRANSPORT_ENV = "CIV_MCP_TRANSPORT"
PUBLIC_URL_ENV = "CIV_MCP_PUBLIC_URL"

VALID_LOG_SCOPES = frozenset({"fair", "self", "all"})
VALID_ADVISOR_PROFILES = frozenset({"full", "readonly", "compact"})


def advisor_profile(environ: Mapping[str, str] | None = None) -> str:
    """Resolve active server tool profile: ``'full'`` | ``'readonly'`` | ``'compact'``.

    - ``compact``: exposes only the 6 high-density pure read-only advisor tools
      (+ ``civ6_novice_advisor`` prompt), ideal for Gemini App Custom Apps & low-turn advising.
    - ``readonly``: exposes all read-only tools (original read queries + multi-source advisor tools).
    - ``full``: exposes all tools including gameplay mutations.
    """
    env = os.environ if environ is None else environ
    raw = env.get(ADVISOR_PROFILE_ENV, "").strip().lower()
    if raw in VALID_ADVISOR_PROFILES:
        return raw
    if env_flag(READ_ONLY_ENV, env) or env_flag(ADVISOR_MODE_ENV, env):
        return "readonly"
    return "full"


def read_only_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the server runs in strict read-only / advisor mode.

    Enabled when ``CIV_MCP_READ_ONLY`` or ``CIV_MCP_ADVISOR_MODE`` is set, or
    when ``CIV_MCP_ADVISOR_PROFILE`` is ``'readonly'`` or ``'compact'``.
    """
    return (
        env_flag(READ_ONLY_ENV, environ)
        or env_flag(ADVISOR_MODE_ENV, environ)
        or advisor_profile(environ) in ("readonly", "compact")
    )


def default_log_scope(environ: Mapping[str, str] | None = None) -> str:
    """Default fog-of-war scope for native Civ 6 log readers.

    - ``fair`` (default): local player details + HUD-equivalent public stats
      for met civilizations + global public events (Great People, World
      Congress). Masks unmet civs and other players' private build queues.
    - ``self``: strictly local player + global public events.
    - ``all``: unfiltered logs (for post-game replay / analysis).
    """
    env = os.environ if environ is None else environ
    raw = env.get(LOG_SCOPE_ENV, "fair").strip().lower()
    return raw if raw in VALID_LOG_SCOPES else "fair"


def local_player_hint(environ: Mapping[str, str] | None = None) -> str | None:
    """Optional hint (player ID, nickname, or civ name) identifying the local
    player in log-based multiplayer advisor mode."""
    env = os.environ if environ is None else environ
    val = env.get(LOCAL_PLAYER_ENV, "").strip()
    return val or None
