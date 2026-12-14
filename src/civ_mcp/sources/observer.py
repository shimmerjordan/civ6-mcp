"""Reader for optional client-side UI Observer Mod snapshots in ``Lua.log``.

The optional UI-only mod (``mods/civ6_mcp_observer``) prints single-line JSON
events prefixed with ``CIV6_MCP_OBS|`` into Civ 6's standard ``Lua.log``.
This works purely in the client's ``InGame`` UI context with ``AffectsSavedGames=0``
and strictly respects ``Game.GetLocalPlayer()`` and local fog-of-war visibility,
requiring zero FireTuner connectivity.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from civ_mcp.sources.paths import get_logs_dir, get_mods_dir

OBSERVER_PREFIX = "CIV6_MCP_OBS|"
OBSERVER_MOD_FOLDER = "civ6_mcp_observer"


@dataclass
class ObserverState:
    """Latest structured telemetry parsed from ``CIV6_MCP_OBS|`` lines in ``Lua.log``."""

    mod_installed: bool
    lua_log_path: Path
    lua_log_mtime: datetime | None
    snapshot_count: int = 0
    latest_snapshot: dict[str, Any] | None = None
    latest_selection: dict[str, Any] | None = None
    recent_events: list[dict[str, Any]] = field(default_factory=list)


def is_observer_mod_installed(mods_dir: Path | None = None) -> bool:
    """True when ``civ6_mcp_observer`` is present in Civ 6's Mods directory."""
    root = mods_dir or get_mods_dir()
    return (root / OBSERVER_MOD_FOLDER / "civ6_mcp_observer.modinfo").exists()


def read_observer_state(
    logs_dir: Path | None = None,
    mods_dir: Path | None = None,
    *,
    max_recent: int = 10,
) -> ObserverState:
    """Scan ``Lua.log`` for ``CIV6_MCP_OBS|`` JSON records."""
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

    for line in text.splitlines():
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

    return ObserverState(
        mod_installed=installed,
        lua_log_path=lua_log,
        lua_log_mtime=mtime,
        snapshot_count=count,
        latest_snapshot=latest_snapshot,
        latest_selection=latest_selection,
        recent_events=recent[-max_recent:],
    )


def format_observer_snapshot(
    logs_dir: Path | None = None,
    mods_dir: Path | None = None,
) -> str:
    """Format the latest UI Observer Mod snapshot for an advisor agent."""
    state = read_observer_state(logs_dir=logs_dir, mods_dir=mods_dir)
    if state.latest_snapshot is None:
        install_hint = (
            "The optional UI-only mod is already in your Civ 6 Mods folder — enable 'Civ6 MCP Observer (Read-Only)' in Additional Content before entering a game."
            if state.mod_installed
            else f"Copy `mods/{OBSERVER_MOD_FOLDER}` into `{mods_dir or get_mods_dir()}` and enable it in Civ 6 Additional Content (UI-only, AffectsSavedGames=0)."
        )
        return (
            f"No CIV6_MCP_OBS snapshots found in {state.lua_log_path}.\n"
            f"Observer Mod Installed: {'Yes' if state.mod_installed else 'No'}\n"
            f"Setup: {install_hint}"
        )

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

    return "\n".join(lines)
