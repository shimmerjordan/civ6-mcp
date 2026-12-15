"""Reader for ``Lua.log`` telemetry: both Zero-Mod native UI events and optional UI Observer Mod snapshots.

1. **Zero-Mod Native ``Lua.log`` Mining**: Even without any custom mod installed,
   Civ 6's built-in ``InGame`` UI scripts continuously flush live mid-turn events
   into ``Lua.log`` during multiplayer (active trade routes & turns remaining,
   selected city ``(x, y)`` hex coordinates, map script/seed, named geographic
   features, lobby mode, and active Steam Workshop UI helpers).
2. **Optional Client UI Observer Mod** (``mods/civ6_mcp_observer``): When enabled,
   prints single-line JSON events prefixed with ``CIV6_MCP_OBS|`` into ``Lua.log``
   with ``AffectsSavedGames=0`` and strict local fog-of-war visibility.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
from pathlib import Path
import re
from typing import Any

from civ_mcp.sources.paths import get_logs_dir, get_mods_dir

OBSERVER_PREFIX = "CIV6_MCP_OBS|"
OBSERVER_MOD_FOLDER = "civ6_mcp_observer"

_TRADE_ROUTE_RE = re.compile(
    r"TradeOverview:\s*Updated route\s+(.+?)\s+with turns remaining\s+(-?\d+)"
)
_PLOT_CITY_SEL_RE = re.compile(
    r"PlotInfo::OnCitySelectionChanged\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+\d+\s+(true|false)"
)
_MAP_SCRIPT_RE = re.compile(r"Map Script:\s*Generating\s+(.+)")
_MAP_SEED_RE = re.compile(r"GenerateRandomMap:\s*Map Seed\s*=\s*(-?\d+)")
_MAP_LABEL_RE = re.compile(r"MapLabelManager:\s*(.+?)\s*\((\d+),\s*(\d+)\)")
_LOBBY_MODE_RE = re.compile(r"Lobby:\s*OnChangeMPLobbyMode:\s*(\S+)")


@dataclass(frozen=True)
class NativeLuaTelemetry:
    """Live mid-turn UI state mined from standard ``Lua.log`` with ZERO custom mods."""

    has_activity: bool = False
    map_script: str | None = None
    map_seed: int | None = None
    lobby_mode: str | None = None
    active_trade_routes: tuple[tuple[str, int], ...] = ()  # (route_name, turns_remaining)
    selected_city_coords: tuple[tuple[int, int, int, int], ...] = ()  # (player_id, city_id, x, y)
    last_selected_city: tuple[int, int, int, int] | None = None
    named_places: tuple[tuple[str, int, int], ...] = ()  # (name, x, y)
    detected_ui_mods: tuple[str, ...] = ()


@dataclass
class ObserverState:
    """Structured telemetry parsed from ``Lua.log`` (both optional Observer Mod & native UI events)."""

    mod_installed: bool
    lua_log_path: Path
    lua_log_mtime: datetime | None
    snapshot_count: int = 0
    latest_snapshot: dict[str, Any] | None = None
    latest_selection: dict[str, Any] | None = None
    recent_events: list[dict[str, Any]] = field(default_factory=list)
    native_lua: NativeLuaTelemetry = field(default_factory=NativeLuaTelemetry)


def is_observer_mod_installed(mods_dir: Path | None = None) -> bool:
    """True when ``civ6_mcp_observer`` is present in Civ 6's Mods directory."""
    root = mods_dir or get_mods_dir()
    return (root / OBSERVER_MOD_FOLDER / "civ6_mcp_observer.modinfo").exists()


def _parse_native_lua_lines(lines: list[str]) -> NativeLuaTelemetry:
    map_script: str | None = None
    map_seed: int | None = None
    lobby_mode: str | None = None
    trade_routes: dict[str, int] = {}
    city_coords: dict[tuple[int, int], tuple[int, int]] = {}
    last_sel: tuple[int, int, int, int] | None = None
    places: dict[str, tuple[int, int]] = {}
    ui_mods: list[str] = []

    def _add_mod(name: str) -> None:
        if name not in ui_mods:
            ui_mods.append(name)

    for line in lines:
        if "TradeOverview:" in line:
            _add_mod("Better Trade Screen")
            mt = _TRADE_ROUTE_RE.search(line)
            if mt:
                route_name = mt.group(1).strip()
                turns_rem = int(mt.group(2))
                trade_routes[route_name] = turns_rem
        elif "PlotInfo::OnCitySelectionChanged" in line:
            mp = _PLOT_CITY_SEL_RE.search(line)
            if mp:
                pid, cid, x, y = (
                    int(mp.group(1)),
                    int(mp.group(2)),
                    int(mp.group(3)),
                    int(mp.group(4)),
                )
                is_open = mp.group(5) == "true"
                if (x > 0 or y > 0) and is_open:
                    city_coords[(pid, cid)] = (x, y)
                    last_sel = (pid, cid, x, y)
        elif "Map Script:" in line:
            ms = _MAP_SCRIPT_RE.search(line)
            if ms:
                map_script = ms.group(1).strip()
        elif "GenerateRandomMap:" in line:
            mseed = _MAP_SEED_RE.search(line)
            if mseed:
                map_seed = int(mseed.group(1))
        elif "MapLabelManager:" in line:
            ml = _MAP_LABEL_RE.search(line)
            if ml:
                pname = ml.group(1).strip()
                px, py = int(ml.group(2)), int(ml.group(3))
                if pname and (px > 0 or py > 0):
                    places[pname] = (px, py)
        elif "Lobby:" in line:
            mlob = _LOBBY_MODE_RE.search(line)
            if mlob:
                lobby_mode = mlob.group(1).strip()
        elif "Better Report Screen" in line:
            _add_mod("Better Report Screen")
        elif "DMT_" in line or "MapTacks" in line:
            _add_mod("Detailed Map Tacks")

    routes_t = tuple(trade_routes.items())
    coords_t = tuple((pid, cid, xy[0], xy[1]) for (pid, cid), xy in city_coords.items())
    places_t = tuple((n, xy[0], xy[1]) for n, xy in list(places.items())[:25])
    has_act = bool(
        map_script or routes_t or coords_t or places_t or lobby_mode or ui_mods
    )
    return NativeLuaTelemetry(
        has_activity=has_act,
        map_script=map_script,
        map_seed=map_seed,
        lobby_mode=lobby_mode,
        active_trade_routes=routes_t,
        selected_city_coords=coords_t,
        last_selected_city=last_sel,
        named_places=places_t,
        detected_ui_mods=tuple(ui_mods),
    )


def read_observer_state(
    logs_dir: Path | None = None,
    mods_dir: Path | None = None,
    *,
    max_recent: int = 10,
) -> ObserverState:
    """Scan ``Lua.log`` for both ``CIV6_MCP_OBS|`` JSON records and Zero-Mod native UI events."""
    ldir = logs_dir or get_logs_dir()
    lua_log = ldir / "Lua.log"
    installed = is_observer_mod_installed(mods_dir)

    if not lua_log.exists():
        return ObserverState(
            mod_installed=installed,
            lua_log_path=lua_log,
            lua_log_mtime=None,
        )

    mtime = datetime.fromtimestamp(lua_log.stat().st_mtime)
    latest_snapshot: dict[str, Any] | None = None
    latest_selection: dict[str, Any] | None = None
    recent: list[dict[str, Any]] = []
    count = 0

    try:
        text = lua_log.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ObserverState(
            mod_installed=installed,
            lua_log_path=lua_log,
            lua_log_mtime=mtime,
        )

    raw_lines = text.splitlines()
    for line in raw_lines:
        idx = line.find(OBSERVER_PREFIX)
        if idx == -1:
            continue
        payload_str = line[idx + len(OBSERVER_PREFIX) :].strip()
        if not payload_str:
            continue
        try:
            obj = json.loads(payload_str)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        count += 1
        kind = obj.get("kind", "snapshot")
        if kind == "selection":
            latest_selection = obj
        else:
            latest_snapshot = obj
        recent.append(obj)

    native_lua = _parse_native_lua_lines(raw_lines)

    return ObserverState(
        mod_installed=installed,
        lua_log_path=lua_log,
        lua_log_mtime=mtime,
        snapshot_count=count,
        latest_snapshot=latest_snapshot,
        latest_selection=latest_selection,
        recent_events=recent[-max_recent:],
        native_lua=native_lua,
    )


def format_native_lua_section(native: NativeLuaTelemetry, local_pid: int | None = None) -> list[str]:
    """Format Zero-Mod live ``Lua.log`` UI discoveries into concise lines."""
    out: list[str] = []
    meta_bits: list[str] = []
    if native.map_script:
        meta_bits.append(f"Map: {native.map_script}")
    if native.lobby_mode:
        meta_bits.append(f"Lobby: {native.lobby_mode}")
    if native.detected_ui_mods:
        meta_bits.append("Active UI Mods: " + ", ".join(native.detected_ui_mods))
    if meta_bits:
        out.append(" | ".join(meta_bits))

    if native.active_trade_routes:
        routes_s = ", ".join(
            f"{name} ({rem}t left)" for name, rem in native.active_trade_routes[:10]
        )
        out.append(f"Live Trade Routes (Lua.log): {routes_s}")

    my_coords = [
        (cid, x, y)
        for (pid, cid, x, y) in native.selected_city_coords
        if local_pid is None or pid == local_pid
    ]
    if my_coords:
        coords_s = ", ".join(f"({x},{y})" for _, x, y in my_coords[-8:])
        last_s = ""
        if native.last_selected_city and (
            local_pid is None or native.last_selected_city[0] == local_pid
        ):
            _, _, lx, ly = native.last_selected_city
            last_s = f" (last inspected city at ({lx},{ly}))"
        out.append(f"Inspected City Hexes{last_s}: {coords_s}")

    if native.named_places:
        places_s = ", ".join(f"{n}@({x},{y})" for n, x, y in native.named_places[:8])
        out.append(f"Named Map Landmarks: {places_s}")

    return out


def format_observer_snapshot(
    logs_dir: Path | None = None,
    mods_dir: Path | None = None,
) -> str:
    """Format the latest UI Observer Mod snapshot AND Zero-Mod native ``Lua.log`` UI telemetry."""
    state = read_observer_state(logs_dir=logs_dir, mods_dir=mods_dir)
    if state.latest_snapshot is None:
        install_hint = (
            "The optional UI-only mod is already in your Civ 6 Mods folder — enable 'Civ6 MCP Observer (Read-Only)' in Additional Content before entering a game."
            if state.mod_installed
            else f"Copy `mods/{OBSERVER_MOD_FOLDER}` into `{mods_dir or get_mods_dir()}` and enable it in Civ 6 Additional Content (UI-only, AffectsSavedGames=0)."
        )
        lines = [
            f"No CIV6_MCP_OBS snapshots found in {state.lua_log_path}.",
            f"Observer Mod Installed: {'Yes' if state.mod_installed else 'No'}",
        ]
        if state.native_lua.has_activity:
            ts = f" (Updated {state.lua_log_mtime:%Y-%m-%d %H:%M:%S})" if state.lua_log_mtime else ""
            lines.append("")
            lines.append(f"--- Zero-Mod Native Lua.log Live UI Telemetry{ts} ---")
            lines.extend(format_native_lua_section(state.native_lua))
        lines.append("")
        lines.append(f"Optional Mod Setup: {install_hint}")
        return "\n".join(lines)

    snap = state.latest_snapshot
    turn = snap.get("turn", "?")
    mp = snap.get("is_multiplayer", False)
    role = "MP Host" if (mp and snap.get("is_host")) else ("MP Client" if mp else "Single Player")
    active = snap.get("is_turn_active")
    active_s = "YES (your turn)" if active is True else ("NO (waiting on others)" if active is False else "unknown")

    lines = [
        f"UI Observer Snapshot (Turn {turn} | {role} | Turn Active: {active_s})",
        f"Player: P{snap.get('player_id', '?')} — {snap.get('civ', '?')} ({snap.get('leader', '?')}) | Event: {snap.get('event', '?')}",
    ]

    yields = snap.get("yields")
    if isinstance(yields, dict):
        lines.append(
            f"Yields: Sci {yields.get('science', 0):+.1f}/t | Cul {yields.get('culture', 0):+.1f}/t | "
            f"Gold {yields.get('gold_balance', 0)} ({yields.get('gold_net', 0):+.1f}/t) | "
            f"Faith {yields.get('faith_balance', 0)} ({yields.get('faith', 0):+.1f}/t) | "
            f"Favor {yields.get('favor', 0)}"
        )

    research = snap.get("research")
    if isinstance(research, dict):
        lines.append(
            f"Research: Tech={research.get('tech', 'None')} ({research.get('tech_turns', '?')}t) | "
            f"Civic={research.get('civic', 'None')} ({research.get('civic_turns', '?')}t)"
        )

    cities = snap.get("cities")
    if isinstance(cities, list) and cities:
        lines.append(f"\nCities ({len(cities)}):")
        for c in cities:
            lines.append(
                f"  - {c.get('name', '?')} (pop {c.get('pop', '?')}, ({c.get('x', '?')},{c.get('y', '?')})) | "
                f"Prod: {c.get('producing', 'None')} ({c.get('prod_turns', '?')}t) | "
                f"Food {c.get('food', 0)} / Prod {c.get('prod', 0)} / Sci {c.get('sci', 0)} / Cul {c.get('cul', 0)} | "
                f"Housing {c.get('housing', '?')} | Amenities {c.get('amenities', '?')}"
            )

    units = snap.get("units")
    if isinstance(units, list) and units:
        lines.append(f"\nUnits ({len(units)}):")
        for u in units[:30]:
            charges = f" charges={u['charges']}" if u.get("charges") else ""
            lines.append(
                f"  - {u.get('type', '?')} at ({u.get('x', '?')},{u.get('y', '?')}) "
                f"HP {u.get('hp', '?')}/100 moves {u.get('moves', '?')}/{u.get('max_moves', '?')}{charges}"
            )
        if len(units) > 30:
            lines.append(f"  ... (+{len(units) - 30} more units)")

    threats = snap.get("visible_threats")
    if isinstance(threats, list) and threats:
        lines.append(f"\nVisible Nearby Hostile/Foreign Units ({len(threats)}):")
        for t in threats[:20]:
            lines.append(
                f"  - {t.get('owner', '?')} {t.get('type', '?')} at ({t.get('x', '?')},{t.get('y', '?')}) HP {t.get('hp', '?')}/100"
            )

    blockers = snap.get("blockers")
    if isinstance(blockers, list) and blockers:
        lines.append("\nEnd-Turn Blockers: " + ", ".join(str(b) for b in blockers))

    if state.latest_selection:
        sel = state.latest_selection
        lines.append(
            f"\nCurrent UI Selection: {sel.get('selection_type', '?')} — {sel.get('summary', json.dumps(sel, ensure_ascii=False))}"
        )

    if state.native_lua.has_activity:
        lines.append("\n--- Native Lua.log Extras ---")
        lines.extend(
            format_native_lua_section(
                state.native_lua,
                local_pid=snap.get("player_id") if isinstance(snap.get("player_id"), int) else None,
            )
        )

    return "\n".join(lines)
