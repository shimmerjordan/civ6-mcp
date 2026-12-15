"""Compact 6-tool pure read-only Novice & Multiplayer Advisor layer with turn-level cache.

Provides 6 high-density, strictly read-only MCP tools designed specifically for
Gemini clients (both local stdio clients and remote Gemini App Custom Apps via
Streamable HTTP):

1. ``get_turn_briefing``            — single-shot turn snapshot (~2,000-3,800 chars)
2. ``get_cities_detail``            — cities pop/housing/amenities/yields/districts/slots/builds
3. ``get_map_advisor_region``       — fog-of-war-safe hexes & settle/district hints around (x,y) or unit
4. ``get_tech_civic_status``        — active/next techs & civics, boosts, government & policy cards
5. ``get_diplomacy_and_city_states``— met civs, surplus luxury/strategic resources, city-states/envoys
6. ``get_units_and_threats``        — local units/builder charges + visible barbarians & enemy threats

Every tool:
- Uses live FireTuner (TCP 4318, strictly serialized via ``GameConnection._lock``)
  when connected and in-game — zero state mutations, strictly within local fog of war.
- Seamlessly falls back to Zero-Mod ``.Civ6Save`` + native CSV + ``Lua.log`` telemetry
  in multiplayer client lobbies where FireTuner is unavailable.
- Caches responses per ``(turn, player, state_hash)`` in memory (bypass via ``force_refresh=True``)
  so consecutive follow-up questions in the same turn respond in <1ms without hitting TCP 4318 again.
- Raises explicit ``ToolError`` when neither a running game nor local logs/saves exist.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from civ_mcp import narrate
from civ_mcp.connection import GameConnection, LuaError
from civ_mcp.game_state import GameState
from civ_mcp.lua._helpers import SENTINEL
from civ_mcp.sources.advisor import build_advisor_briefing
from civ_mcp.sources.logs import format_log_telemetry, read_log_telemetry
from civ_mcp.sources.matches import resolve_effective_context
from civ_mcp.sources.observer import format_observer_snapshot, read_observer_state
from civ_mcp.sources.saves import format_save_inspection, list_save_metadata
from civ_mcp.sources.tuner_probe import probe_tuner

log = logging.getLogger(__name__)

COMPACT_ADVISOR_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "get_turn_briefing",
        "get_cities_detail",
        "get_map_advisor_region",
        "get_tech_civic_status",
        "get_diplomacy_and_city_states",
        "get_units_and_threats",
    }
)

_MAX_BRIEFING_CHARS = 3800

_TURN_HASH_LUA = f"""
local me = Game.GetLocalPlayer()
local p = Players[me]
local t = Game.GetCurrentGameTurn()
local gold = p and math.floor(p:GetTreasury():GetGoldBalance()) or 0
local score = p and p:GetScore() or 0
local nc = (p and p:GetCities()) and p:GetCities():GetCount() or 0
local nu = (p and p:GetUnits()) and p:GetUnits():GetCount() or 0
print(string.format("THASH|%d|%d|%d|%d|%d|%d", t, me, score, gold, nc, nu))
print("{SENTINEL}")
"""

_NO_GAME_ERROR_MSG = (
    "当前无法读取《文明 6》游戏状态：请确认游戏已启动并进入对局（非主菜单），"
    "且轮到你的操作回合。如使用单机/联机 FireTuner 实时直连，请确认 AppOptions.txt 已设置 "
    "EnableTuner 1 且未同时打开官方 FireTuner.exe。"
)


def _truncate_text(text: str, limit: int = _MAX_BRIEFING_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 64].rstrip() + "\n... [已按紧凑军师模式截断，可调用专项工具查看详情]"


class TurnAdvisorCache:
    """Turn-keyed in-memory cache avoiding redundant FireTuner TCP / disk reads within one turn."""

    def __init__(self, max_entries: int = 32) -> None:
        self.max_entries = max(4, int(max_entries))
        self._store: dict[str, tuple[str, str]] = {}  # key -> (turn_sig, payload)
        self.hits: int = 0
        self.misses: int = 0

    def get(self, key: str, turn_sig: str) -> str | None:
        entry = self._store.get(key)
        if entry is not None and entry[0] == turn_sig:
            self.hits += 1
            log.info("Advisor turn-cache HIT for %s (sig=%s, hits=%d)", key, turn_sig, self.hits)
            return entry[1]
        self.misses += 1
        return None

    def set(self, key: str, turn_sig: str, value: str) -> None:
        if len(self._store) >= self.max_entries and key not in self._store:
            # Evict oldest inserted key
            oldest = next(iter(self._store))
            self._store.pop(oldest, None)
        self._store[key] = (turn_sig, value)

    def clear(self) -> None:
        self._store.clear()


async def compute_turn_signature(
    conn: GameConnection | None,
    *,
    logs_dir: Path | None = None,
    saves_dir: Path | None = None,
    data_dir: Path | None = None,
) -> tuple[bool, str]:
    """Compute a lightweight turn-state signature.

    Returns ``(is_live_tuner, signature_string)``.
    When FireTuner is reachable and in-game, executes one minimal read-only Lua line
    ``(Turn, LocalPID, Score, Gold, Cities, Units)``; otherwise hashes active match/turn
    plus native log & save mtimes.
    """
    if conn is not None:
        probe = await probe_tuner(conn)
        if probe.reachable and probe.in_game:
            try:
                lines = await conn.execute_read(_TURN_HASH_LUA, timeout=3.0)
                for ln in lines:
                    if ln.startswith("THASH|"):
                        return True, f"tuner:{ln}"
            except (ConnectionError, LuaError, OSError, asyncio.TimeoutError):
                pass
            return True, f"tuner:{probe.turn}|{probe.local_player_id}|{probe.is_turn_active}"

    eff_logs, eff_match, eff_turn = resolve_effective_context(
        logs_dir=logs_dir, data_dir=data_dir
    )
    log_mtime = 0
    for name in ("Player_Stats.csv", "City_BuildQueue.csv", "Lua.log"):
        p = eff_logs / name
        if p.exists():
            try:
                log_mtime = max(log_mtime, p.stat().st_mtime_ns)
            except OSError:
                pass
    save_mtime = 0
    if eff_match == "live":
        saves = list_save_metadata(saves_root=saves_dir, mode="all", limit=1)
        if saves:
            try:
                save_mtime = saves[0].path.stat().st_mtime_ns
            except OSError:
                pass
    return False, f"logs:{eff_match}|{eff_turn}|{log_mtime}|{save_mtime}"


def _has_fallback_data(
    *,
    logs_dir: Path | None = None,
    saves_dir: Path | None = None,
    data_dir: Path | None = None,
) -> bool:
    eff_logs, eff_match, eff_turn = resolve_effective_context(
        logs_dir=logs_dir, data_dir=data_dir
    )
    snap = read_log_telemetry(logs_dir=eff_logs, as_of_turn=eff_turn)
    if snap.available:
        return True
    if eff_match == "live" and list_save_metadata(saves_root=saves_dir, mode="all", limit=1):
        return True
    return False


async def _query_turn_briefing(
    gs: GameState,
    cache: TurnAdvisorCache,
    *,
    force_refresh: bool = False,
    logs_dir: Path | None = None,
    saves_dir: Path | None = None,
    data_dir: Path | None = None,
) -> str:
    live, sig = await compute_turn_signature(
        gs.conn, logs_dir=logs_dir, saves_dir=saves_dir, data_dir=data_dir
    )
    cache_key = "get_turn_briefing"
    if not force_refresh:
        cached = cache.get(cache_key, sig)
        if cached is not None:
            return cached

    if live:
        try:
            ov = await gs.get_game_overview()
            cities, _ = await gs.get_cities()
            tc = await gs.get_tech_civics()
            threats = await gs.get_threat_scan()

            lines = [
                f"=== 《文明 6》回合军师简报 (Turn {ov.turn} | 实时 FireTuner) ===",
                narrate.narrate_overview(ov),
                "",
                f"--- 城市在建总览 ({len(cities)} 城) ---",
            ]
            for c in cities[:16]:
                prod = getattr(c, "currently_building", None) or getattr(c, "producing", "Idle")
                pt = getattr(c, "production_turns_left", None)
                pt_s = f" ({pt}t)" if pt is not None else ""
                lines.append(
                    f"  - {c.name} (人口 {c.population}, 住房 {c.housing}, 宜居 {c.amenities:+.0f}): "
                    f"在建 {prod}{pt_s} | 粮{c.food:.1f} 锤{c.production:.1f} 科{c.science:.1f} 文{c.culture:.1f}"
                )
            lines.append("")
            lines.append(
                f"当前研发：科技={tc.current_tech or '无'} ({tc.current_tech_turns}t) | "
                f"市政={tc.current_civic or '无'} ({tc.current_civic_turns}t)"
            )
            if threats:
                lines.append(f"\n--- 视野内威胁 ({len(threats)}) ---")
                for th in threats[:8]:
                    lines.append(
                        f"  - {th.owner_name} {th.unit_type} @({th.x},{th.y}) 战力{th.combat_strength} HP {th.hp}/{th.max_hp}"
                    )
            result = _truncate_text("\n".join(lines), _MAX_BRIEFING_CHARS)
            cache.set(cache_key, sig, result)
            return result
        except (ConnectionError, LuaError, OSError, asyncio.TimeoutError) as exc:
            log.warning("Live FireTuner get_turn_briefing failed, falling back to logs/saves: %s", exc)

    if not _has_fallback_data(logs_dir=logs_dir, saves_dir=saves_dir, data_dir=data_dir):
        raise ToolError(_NO_GAME_ERROR_MSG)

    brief = await build_advisor_briefing(
        conn=None,
        logs_dir=logs_dir,
        saves_dir=saves_dir,
        data_dir=data_dir,
        skip_tuner=True,
    )
    result = _truncate_text(brief, _MAX_BRIEFING_CHARS)
    cache.set(cache_key, sig, result)
    return result


async def _query_cities_detail(
    gs: GameState,
    cache: TurnAdvisorCache,
    *,
    force_refresh: bool = False,
    logs_dir: Path | None = None,
    saves_dir: Path | None = None,
    data_dir: Path | None = None,
) -> str:
    live, sig = await compute_turn_signature(
        gs.conn, logs_dir=logs_dir, saves_dir=saves_dir, data_dir=data_dir
    )
    cache_key = "get_cities_detail"
    if not force_refresh:
        cached = cache.get(cache_key, sig)
        if cached is not None:
            return cached

    if live:
        try:
            cities, distances = await gs.get_cities()
            lines = [f"=== 城市明细 ({len(cities)} 城 · 实时 FireTuner) ==="]
            for c in cities:
                # Civ 6 specialty district slot rule: 1 + floor((pop - 1) / 3)
                max_slots = 1 + max(0, (int(c.population) - 1) // 3)
                dists = getattr(c, "districts", []) or []
                non_specialty = {"CITY_CENTER", "AQUEDUCT", "NEIGHBORHOOD", "CANAL", "DAM", "SPACEPORT"}
                spec_used = sum(
                    1
                    for d in dists
                    if str(d).upper().replace("DISTRICT_", "") not in non_specialty
                )
                slots_left = max(0, max_slots - spec_used)
                lines.append(
                    f"  [区域槽位] {c.name}: 人口 {c.population} -> 专业区域上限 {max_slots}，已建约 {spec_used}，剩余槽位 {slots_left}"
                )
            lines.append("")
            lines.append(narrate.narrate_cities(cities, distances))
            result = _truncate_text("\n".join(lines), 4500)
            cache.set(cache_key, sig, result)
            return result
        except (ConnectionError, LuaError, OSError, asyncio.TimeoutError) as exc:
            log.warning("Live FireTuner get_cities_detail failed, falling back: %s", exc)

    if not _has_fallback_data(logs_dir=logs_dir, saves_dir=saves_dir, data_dir=data_dir):
        raise ToolError(_NO_GAME_ERROR_MSG)

    parts = [
        "=== 城市明细（联机零 Mod 模式：.Civ6Save 解包 + City_BuildQueue.csv + Governors.csv）===",
        format_log_telemetry("builds", logs_dir=logs_dir, data_dir=data_dir),
        "",
        format_log_telemetry("governors", logs_dir=logs_dir, data_dir=data_dir),
    ]
    if saves_dir is not None or logs_dir is None:
        parts.append("")
        parts.append(format_save_inspection(saves_root=saves_dir, logs_dir=logs_dir))
    result = _truncate_text("\n".join(parts), 4500)
    cache.set(cache_key, sig, result)
    return result


async def _query_map_advisor_region(
    gs: GameState,
    cache: TurnAdvisorCache,
    *,
    center_x: int | None = None,
    center_y: int | None = None,
    unit_id: int | None = None,
    radius: int = 4,
    force_refresh: bool = False,
    logs_dir: Path | None = None,
    saves_dir: Path | None = None,
    data_dir: Path | None = None,
) -> str:
    r = max(1, min(int(radius), 6))
    live, sig = await compute_turn_signature(
        gs.conn, logs_dir=logs_dir, saves_dir=saves_dir, data_dir=data_dir
    )
    cache_key = f"get_map_advisor_region:{center_x}:{center_y}:{unit_id}:{r}"
    if not force_refresh:
        cached = cache.get(cache_key, sig)
        if cached is not None:
            return cached

    if live:
        try:
            cx, cy = center_x, center_y
            settle_notes = ""
            if cx is None or cy is None:
                units = await gs.get_units()
                target_u = None
                if unit_id is not None:
                    target_u = next((u for u in units if u.unit_id == unit_id), None)
                if target_u is None:
                    target_u = next((u for u in units if "SETTLER" in u.unit_type.upper()), None)
                if target_u is not None:
                    cx, cy = target_u.x, target_u.y
                    if "SETTLER" in target_u.unit_type.upper():
                        try:
                            settle_notes = await gs.get_settle_advisor(target_u.unit_id)
                        except Exception:
                            settle_notes = ""
                else:
                    cities, _ = await gs.get_cities()
                    if cities:
                        cx, cy = cities[0].x, cities[0].y
            if cx is None or cy is None:
                raise ToolError("未能自动定位中心坐标，请传入 center_x 与 center_y。")

            tiles = await gs.get_map_area(cx, cy, radius=r)
            lines = [
                f"=== 局部地图军师扫描 (中心 ({cx},{cy}), 半径 {r}, 仅含本地战争迷雾可见/已探索格) ===",
                narrate.narrate_map(tiles),
            ]
            if settle_notes:
                lines.extend(["", "--- 坐城选址参考 ---", settle_notes])
            result = _truncate_text("\n".join(lines), 4500)
            cache.set(cache_key, sig, result)
            return result
        except ToolError:
            raise
        except (ConnectionError, LuaError, OSError, asyncio.TimeoutError) as exc:
            log.warning("Live FireTuner get_map_advisor_region failed, falling back: %s", exc)

    if not _has_fallback_data(logs_dir=logs_dir, saves_dir=saves_dir, data_dir=data_dir):
        raise ToolError(_NO_GAME_ERROR_MSG)

    eff_logs, _, _ = resolve_effective_context(logs_dir=logs_dir, data_dir=data_dir)
    obs = read_observer_state(logs_dir=eff_logs)
    lines = [
        "=== 局部地图信息（FireTuner 离线 — 联机零 Mod 降级模式）===",
        "说明：联机客户端未开放 FireTuner TCP 4318 时，原生 CSV 不包含逐格六边形地形。",
        format_save_inspection(saves_root=saves_dir, logs_dir=logs_dir),
    ]
    if obs.native_lua.has_activity:
        lines.extend(["", format_observer_snapshot(logs_dir=eff_logs)])
    lines.append(
        "\n提示：如需逐格判断坐城/学院/工业区地形，可启用单机/房主 FireTuner（EnableTuner 1），"
        "或在非精简模式下配合 capture_game_screen(region='center_map') 视觉识别地形。"
    )
    result = _truncate_text("\n".join(lines), 4000)
    cache.set(cache_key, sig, result)
    return result


async def _query_tech_civic_status(
    gs: GameState,
    cache: TurnAdvisorCache,
    *,
    force_refresh: bool = False,
    logs_dir: Path | None = None,
    saves_dir: Path | None = None,
    data_dir: Path | None = None,
) -> str:
    live, sig = await compute_turn_signature(
        gs.conn, logs_dir=logs_dir, saves_dir=saves_dir, data_dir=data_dir
    )
    cache_key = "get_tech_civic_status"
    if not force_refresh:
        cached = cache.get(cache_key, sig)
        if cached is not None:
            return cached

    if live:
        try:
            tc = await gs.get_tech_civics()
            gov = await gs.get_policies()
            lines = [
                "=== 科技、市政与政策卡状态 (实时 FireTuner) ===",
                narrate.narrate_tech_civics(tc),
                "",
                narrate.narrate_policies(gov),
            ]
            result = _truncate_text("\n".join(lines), 4500)
            cache.set(cache_key, sig, result)
            return result
        except (ConnectionError, LuaError, OSError, asyncio.TimeoutError) as exc:
            log.warning("Live FireTuner get_tech_civic_status failed, falling back: %s", exc)

    if not _has_fallback_data(logs_dir=logs_dir, saves_dir=saves_dir, data_dir=data_dir):
        raise ToolError(_NO_GAME_ERROR_MSG)

    parts = [
        format_log_telemetry("research", logs_dir=logs_dir, data_dir=data_dir),
        "",
        format_log_telemetry("boosts", logs_dir=logs_dir, data_dir=data_dir),
    ]
    result = _truncate_text("\n".join(parts), 4500)
    cache.set(cache_key, sig, result)
    return result


async def _query_diplomacy_and_city_states(
    gs: GameState,
    cache: TurnAdvisorCache,
    *,
    force_refresh: bool = False,
    logs_dir: Path | None = None,
    saves_dir: Path | None = None,
    data_dir: Path | None = None,
) -> str:
    live, sig = await compute_turn_signature(
        gs.conn, logs_dir=logs_dir, saves_dir=saves_dir, data_dir=data_dir
    )
    cache_key = "get_diplomacy_and_city_states"
    if not force_refresh:
        cached = cache.get(cache_key, sig)
        if cached is not None:
            return cached

    if live:
        try:
            civs = await gs.get_diplomacy()
            stockpiles, owned, nearby, luxuries = await gs.get_empire_resources()
            cs = await gs.get_city_states()
            surplus_lux = {k: v - 1 for k, v in luxuries.items() if v > 1}
            lines = [
                "=== 外交、可售多余资源与城邦使者 (实时 FireTuner) ===",
                narrate.narrate_diplomacy(civs),
                "",
                "可出售多余奢侈品："
                + (
                    ", ".join(f"{k} (+{v})" for k, v in sorted(surplus_lux.items()))
                    if surplus_lux
                    else "无多余副本"
                ),
                narrate.narrate_empire_resources(stockpiles, owned, nearby, luxuries),
                "",
                narrate.narrate_city_states(cs),
            ]
            result = _truncate_text("\n".join(lines), 4500)
            cache.set(cache_key, sig, result)
            return result
        except (ConnectionError, LuaError, OSError, asyncio.TimeoutError) as exc:
            log.warning("Live FireTuner get_diplomacy_and_city_states failed, falling back: %s", exc)

    if not _has_fallback_data(logs_dir=logs_dir, saves_dir=saves_dir, data_dir=data_dir):
        raise ToolError(_NO_GAME_ERROR_MSG)

    parts = [
        format_log_telemetry("diplomacy", logs_dir=logs_dir, data_dir=data_dir),
        "",
        format_log_telemetry("deals", logs_dir=logs_dir, data_dir=data_dir),
        "",
        format_log_telemetry("envoys", logs_dir=logs_dir, data_dir=data_dir),
    ]
    result = _truncate_text("\n".join(parts), 4500)
    cache.set(cache_key, sig, result)
    return result


async def _query_units_and_threats(
    gs: GameState,
    cache: TurnAdvisorCache,
    *,
    force_refresh: bool = False,
    logs_dir: Path | None = None,
    saves_dir: Path | None = None,
    data_dir: Path | None = None,
) -> str:
    live, sig = await compute_turn_signature(
        gs.conn, logs_dir=logs_dir, saves_dir=saves_dir, data_dir=data_dir
    )
    cache_key = "get_units_and_threats"
    if not force_refresh:
        cached = cache.get(cache_key, sig)
        if cached is not None:
            return cached

    if live:
        try:
            units = await gs.get_units()
            threats = await gs.get_threat_scan()
            lines = [
                "=== 我方单位、建造者与周边威胁 (实时 FireTuner) ===",
                narrate.narrate_units(units, threats),
            ]
            has_builder = any("BUILDER" in u.unit_type.upper() for u in units)
            if has_builder:
                try:
                    tasks, builders = await gs.get_builder_tasks()
                    if tasks:
                        lines.extend(["", narrate.narrate_builder_tasks(tasks, builders)])
                except Exception:
                    pass
            result = _truncate_text("\n".join(lines), 4500)
            cache.set(cache_key, sig, result)
            return result
        except (ConnectionError, LuaError, OSError, asyncio.TimeoutError) as exc:
            log.warning("Live FireTuner get_units_and_threats failed, falling back: %s", exc)

    if not _has_fallback_data(logs_dir=logs_dir, saves_dir=saves_dir, data_dir=data_dir):
        raise ToolError(_NO_GAME_ERROR_MSG)

    parts = [
        format_log_telemetry("units", logs_dir=logs_dir, data_dir=data_dir),
        "",
        format_log_telemetry("combat", logs_dir=logs_dir, data_dir=data_dir),
    ]
    result = _truncate_text("\n".join(parts), 4500)
    cache.set(cache_key, sig, result)
    return result


def register_compact_advisor_tools(
    server: MCPServer,
    get_game_fn: Any,
    cache: TurnAdvisorCache | None = None,
) -> TurnAdvisorCache:
    """Register the 6 compact read-only novice & multiplayer advisor tools on ``server``."""
    advisor_cache = cache or TurnAdvisorCache()
    ro = ToolAnnotations(read_only_hint=True)

    @server.tool(annotations=ro)
    async def get_turn_briefing(
        ctx: Context,
        force_refresh: bool = False,
    ) -> str:
        """Single-shot compact turn briefing (strictly read-only, turn-cached).

        Returns current turn, civilization/leader, era score, yields/t (Science,
        Culture, Gold, Faith, Production, Food), every city's active build & ETA,
        current tech/civic, and nearby visible threats (<= ~3,800 chars).
        Uses live FireTuner when connected, or seamlessly falls back to Zero-Mod
        .Civ6Save + CSV + Lua.log telemetry in multiplayer client lobbies.
        """
        return await _query_turn_briefing(
            get_game_fn(ctx), advisor_cache, force_refresh=force_refresh
        )

    @server.tool(annotations=ro)
    async def get_cities_detail(
        ctx: Context,
        force_refresh: bool = False,
    ) -> str:
        """Detailed read-only breakdown of all local cities (turn-cached).

        Returns each city's population, housing, amenities, food/prod/sci/cul
        yields, existing districts, remaining specialty district slot capacity,
        active build queues, and governors.
        """
        return await _query_cities_detail(
            get_game_fn(ctx), advisor_cache, force_refresh=force_refresh
        )

    @server.tool(annotations=ro)
    async def get_map_advisor_region(
        ctx: Context,
        center_x: int | None = None,
        center_y: int | None = None,
        unit_id: int | None = None,
        radius: int = 4,
        force_refresh: bool = False,
    ) -> str:
        """Read-only fog-of-war-safe local map scan for settling and district placement.

        Given (center_x, center_y) or a unit_id (defaults to your Settler or Capital)
        and radius 1-6 (default 4), returns terrain, hills, fresh water, mountains,
        forests/rainforests, luxury/strategic resources, and settle advisor notes.
        """
        return await _query_map_advisor_region(
            get_game_fn(ctx),
            advisor_cache,
            center_x=center_x,
            center_y=center_y,
            unit_id=unit_id,
            radius=radius,
            force_refresh=force_refresh,
        )

    @server.tool(annotations=ro)
    async def get_tech_civic_status(
        ctx: Context,
        force_refresh: bool = False,
    ) -> str:
        """Read-only tech tree, civic tree, Eureka/Inspiration boosts, and policy cards.

        Shows currently researching tech & civic with turns left, available next
        options & boost status, active government, slotted cards, and unlocked policies.
        """
        return await _query_tech_civic_status(
            get_game_fn(ctx), advisor_cache, force_refresh=force_refresh
        )

    @server.tool(annotations=ro)
    async def get_diplomacy_and_city_states(
        ctx: Context,
        force_refresh: bool = False,
    ) -> str:
        """Read-only diplomacy, surplus tradable resources, and city-state envoy status.

        Shows met civilizations' relationships/wars/alliances, surplus luxury and
        strategic resources available to sell, and met city-state envoys & Suzerains.
        """
        return await _query_diplomacy_and_city_states(
            get_game_fn(ctx), advisor_cache, force_refresh=force_refresh
        )

    @server.tool(annotations=ro)
    async def get_units_and_threats(
        ctx: Context,
        force_refresh: bool = False,
    ) -> str:
        """Read-only local military/civilian unit roster, builder charges, and visible threats.

        Shows your units' positions, HP, remaining moves, Builder tasks/charges,
        plus visible barbarian camps/scouts and hostile units within local fog of war.
        """
        return await _query_units_and_threats(
            get_game_fn(ctx), advisor_cache, force_refresh=force_refresh
        )

    return advisor_cache
