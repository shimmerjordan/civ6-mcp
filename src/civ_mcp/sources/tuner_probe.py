"""Non-destructive, multiplayer-aware FireTuner probe.

Checks whether Civ 6's FireTuner TCP port (4318) is reachable without triggering
crash recovery, and when in-game runs a single read-only Lua query to inspect
multiplayer mode, client/host role, local player identity, and turn activity.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from civ_mcp.connection import GameConnection, LuaError
from civ_mcp.lua._helpers import SENTINEL

_MP_PROBE_LUA = """
local me = Game.GetLocalPlayer()
local turn = Game.GetCurrentGameTurn()
local isMP = false
local isLAN = false
local isNet = false
local isHost = false
local isTurnActive = false
local civ = ""
local leader = ""
pcall(function() isMP = GameConfiguration.IsAnyMultiplayer() end)
pcall(function() isLAN = GameConfiguration.IsLANMultiplayer() end)
pcall(function() isNet = GameConfiguration.IsInternetMultiplayer() end)
pcall(function() isHost = Network.IsHost() end)
pcall(function()
    local p = Players[me]
    if p and p.IsTurnActive then isTurnActive = p:IsTurnActive() end
end)
pcall(function()
    local pc = PlayerConfigurations[me]
    if pc then
        civ = pc:GetCivilizationTypeName() or ""
        leader = pc:GetLeaderTypeName() or ""
    end
end)
print("MP_PROBE|" .. tostring(me) .. "|" .. tostring(turn) .. "|" .. tostring(isMP) .. "|" .. tostring(isLAN) .. "|" .. tostring(isNet) .. "|" .. tostring(isHost) .. "|" .. tostring(isTurnActive) .. "|" .. civ .. "|" .. leader)
print("{SENTINEL}")
""".replace("{SENTINEL}", SENTINEL)


@dataclass(frozen=True)
class TunerProbeResult:
    """Result of a non-destructive FireTuner probe."""

    reachable: bool
    in_game: bool = False
    app_identity: str | None = None
    local_player_id: int | None = None
    turn: int | None = None
    is_multiplayer: bool | None = None
    is_lan: bool | None = None
    is_internet: bool | None = None
    is_host: bool | None = None
    is_turn_active: bool | None = None
    civ_type: str | None = None
    leader_type: str | None = None
    reason: str | None = None


def _parse_bool(s: str) -> bool:
    return s.strip().lower() == "true"


def parse_mp_probe_lines(lines: list[str]) -> TunerProbeResult | None:
    """Parse ``MP_PROBE|...`` line returned by ``_MP_PROBE_LUA``."""
    for line in lines:
        if not line.startswith("MP_PROBE|"):
            continue
        parts = line.split("|")
        if len(parts) < 10:
            continue
        try:
            pid = int(parts[1])
            turn = int(parts[2])
        except ValueError:
            continue
        return TunerProbeResult(
            reachable=True,
            in_game=True,
            local_player_id=pid if pid >= 0 else None,
            turn=turn,
            is_multiplayer=_parse_bool(parts[3]),
            is_lan=_parse_bool(parts[4]),
            is_internet=_parse_bool(parts[5]),
            is_host=_parse_bool(parts[6]),
            is_turn_active=_parse_bool(parts[7]),
            civ_type=parts[8] or None,
            leader_type=parts[9] or None,
        )
    return None


async def probe_tuner(
    conn: GameConnection | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 4318,
    tcp_timeout: float = 0.6,
) -> TunerProbeResult:
    """Probe FireTuner safely without blocking or triggering crash recovery."""
    # Fast TCP port check before touching GameConnection
    if conn is None or not conn.is_connected:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=tcp_timeout
            )
            writer.close()
            await writer.wait_closed()
        except (asyncio.TimeoutError, OSError):
            return TunerProbeResult(
                reachable=False,
                reason=f"TCP {host}:{port} not open (game not running, EnableTuner=0, or Tuner disabled by multiplayer lobby).",
            )

    if conn is None:
        return TunerProbeResult(
            reachable=True,
            in_game=False,
            reason="TCP port open (no active GameConnection provided).",
        )

    try:
        if not conn.is_connected:
            await asyncio.wait_for(conn.connect(), timeout=2.5)
        if conn.gamecore_index is None:
            return TunerProbeResult(
                reachable=True,
                in_game=False,
                app_identity=conn.app_identity,
                reason="Connected to FireTuner, but GameCore_Tuner state is absent (main menu, loading, or restricted MP client).",
            )
        lines = await asyncio.wait_for(
            conn.execute_read(_MP_PROBE_LUA, timeout=2.5), timeout=3.0
        )
        parsed = parse_mp_probe_lines(lines)
        if parsed is None:
            return TunerProbeResult(
                reachable=True,
                in_game=True,
                app_identity=conn.app_identity,
                reason="FireTuner reachable, but MP probe returned no output.",
            )
        return TunerProbeResult(
            reachable=True,
            in_game=True,
            app_identity=conn.app_identity,
            local_player_id=parsed.local_player_id,
            turn=parsed.turn,
            is_multiplayer=parsed.is_multiplayer,
            is_lan=parsed.is_lan,
            is_internet=parsed.is_internet,
            is_host=parsed.is_host,
            is_turn_active=parsed.is_turn_active,
            civ_type=parsed.civ_type,
            leader_type=parsed.leader_type,
        )
    except (asyncio.TimeoutError, ConnectionError, LuaError, OSError) as exc:
        return TunerProbeResult(
            reachable=False,
            reason=f"FireTuner probe failed: {exc}",
        )
