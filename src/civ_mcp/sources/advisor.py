"""Unified multi-source aggregator & strategic briefing generator for MP Advisor mode."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from civ_mcp.connection import GameConnection
from civ_mcp.settings import default_log_scope, read_only_enabled
from civ_mcp.sources.logs import (
    LogTelemetrySnapshot,
    PlayerStatRow,
    _clean_civ,
    _player_label,
    compute_turn_sync_status,
    known_local_cities,
    latest_score_for_pid,
    latest_stat_for_civ,
    read_log_telemetry,
    resolve_save_owned_cities_for_local,
)
from civ_mcp.sources.matches import resolve_effective_context
from civ_mcp.sources.observer import ObserverState, format_native_lua_section, read_observer_state
from civ_mcp.sources.paths import get_logs_dir, get_mods_dir, get_saves_root_dir
from civ_mcp.sources.saves import SaveMetadata, list_save_metadata, parse_save_deep
from civ_mcp.sources.screen import get_window_status
from civ_mcp.sources.tuner_probe import TunerProbeResult, probe_tuner


@dataclass
class SourceProbeBundle:
    """Combined health and freshness status across all 5 read-only channels."""

    tuner: TunerProbeResult
    observer: ObserverState
    logs: LogTelemetrySnapshot
    latest_save: SaveMetadata | None
    window: dict[str, object]
    active_match_id: str = "live"
    target_turn: int | None = None


async def probe_all_sources(
    conn: GameConnection | None = None,
    *,
    logs_dir: Path | None = None,
    saves_dir: Path | None = None,
    mods_dir: Path | None = None,
    data_dir: Path | None = None,
    match_id: str | None = None,
    turn: int | None = None,
    player_hint: str | None = None,
    skip_tuner: bool = False,
) -> SourceProbeBundle:
    """Probe all 5 independent data acquisition channels safely."""
    eff_logs, eff_match, eff_turn = resolve_effective_context(
        logs_dir=logs_dir, match_id=match_id, turn=turn, data_dir=data_dir
    )
    is_historical = (eff_match != "live") or (eff_turn is not None)
    tuner = (
        TunerProbeResult(
            reachable=False,
            reason="Skipped (historical match/turn view)" if is_historical else "Skipped",
        )
        if (skip_tuner or is_historical)
        else await probe_tuner(conn)
    )
    observer = read_observer_state(logs_dir=eff_logs, mods_dir=mods_dir)
    saves = (
        []
        if eff_match != "live"
        else list_save_metadata(saves_root=saves_dir, mode="all", limit=3)
    )
    latest_save = saves[0] if saves else None

    obs_pid: int | None = None
    if observer.latest_snapshot and isinstance(observer.latest_snapshot.get("player_id"), int):
        obs_pid = observer.latest_snapshot["player_id"]

    logs = read_log_telemetry(
        logs_dir=eff_logs,
        player_hint=player_hint,
        observer_player_id=obs_pid,
        tuner_player_id=tuner.local_player_id,
        save_header_civ=latest_save.header_civ if latest_save else None,
        as_of_turn=eff_turn,
    )
    window = get_window_status()

    return SourceProbeBundle(
        tuner=tuner,
        observer=observer,
        logs=logs,
        latest_save=latest_save,
        window=window,
        active_match_id=eff_match,
        target_turn=eff_turn,
    )


def format_sources_status(bundle: SourceProbeBundle) -> str:
    """Format a concise diagnostic summary of all 5 data channels."""
    ro = "ON (Read-Only Advisor Mode)" if read_only_enabled() else "OFF (Full Toolset)"
    lines = [
        f"Civ 6 Multi-Source Data Acquisition Status | Mode: {ro} | Default Log Scope: {default_log_scope().upper()}",
        "",
    ]

    # 1. FireTuner
    t = bundle.tuner
    if t.reachable and t.in_game:
        role = (
            "MP Host"
            if (t.is_multiplayer and t.is_host)
            else ("MP Client" if t.is_multiplayer else "Single Player")
        )
        active = "YOUR TURN" if t.is_turn_active else "waiting"
        lines.append(
            f"1. [ONLINE]  FireTuner (TCP 4318): {role} | Turn {t.turn} | P{t.local_player_id} ({t.civ_type}) | {active}"
        )
    elif t.reachable:
        lines.append(f"1. [PARTIAL] FireTuner (TCP 4318): {t.reason}")
    else:
        lines.append(f"1. [OFFLINE] FireTuner (TCP 4318): {t.reason}")

    # 2. UI Observer Mod & Zero-Mod Native Lua.log
    obs = bundle.observer
    if obs.latest_snapshot is not None:
        lines.append(
            f"2. [ONLINE]  UI Observer Mod (Lua.log): {obs.snapshot_count} snapshots | "
            f"Latest T{obs.latest_snapshot.get('turn', '?')} ({obs.latest_snapshot.get('event', '?')})"
        )
    elif obs.native_lua.has_activity:
        nl = obs.native_lua
        lines.append(
            f"2. [READY]   Zero-Mod Native Lua.log: {len(nl.active_trade_routes)} live trade route(s), "
            f"{len(nl.selected_city_coords)} clicked city hex(es)"
            + (f", UI Mods: {', '.join(nl.detected_ui_mods)}" if nl.detected_ui_mods else "")
        )
    else:
        inst = "installed, no snapshots in current Lua.log" if obs.mod_installed else "not installed (optional)"
        lines.append(f"2. [IDLE]    UI Observer Mod (Lua.log): {inst}")

    # 3. Native Civ 6 Turn Logs
    lg = bundle.logs
    if lg.available:
        ts = f"{lg.last_updated:%Y-%m-%d %H:%M:%S}" if lg.last_updated else "?"
        lobby_s = f"{lg.lobby.role}" + (f" ({lg.lobby.lobby_mode})" if lg.lobby.lobby_mode else "")
        humans_s = ", ".join(p.label for p in lg.human_players) if lg.human_players else "none detected"
        sync = compute_turn_sync_status(lg)
        sync_s = f" | {sync.summary}" if sync.is_half_flushed else ""
        lines.append(
            f"3. [READY]   Native Turn Logs ({lg.logs_dir}): Turn {lg.latest_turn} | Updated {ts} | "
            f"Session: {lobby_s} | Humans: {humans_s}{sync_s}"
        )
    else:
        lines.append(f"3. [MISSING] Native Turn Logs ({lg.logs_dir}): no Player_Stats.csv / Game_PlayerScores.csv found")

    # 4. AutoSaves & Manual Saves (.Civ6Save Header + 64KB-Framed Zlib Body)
    sv = bundle.latest_save
    if sv is not None:
        lines.append(
            f"4. [READY]   Save Headers & Deep Parser ({get_saves_root_dir()}): {sv.name} [{sv.category}] | "
            f"T{sv.turn if sv.turn is not None else '?'} | {sv.era or '?'} | {sv.game_speed or '?'} | {sv.difficulty or '?'} | {sv.modified_at:%Y-%m-%d %H:%M:%S} (call inspect_save_file() for full city/setup unpack; press Ctrl+S in-game to refresh mid-turn)"
        )
    else:
        lines.append(f"4. [MISSING] Save Headers & Deep Parser ({get_saves_root_dir()}): no .Civ6Save files found")

    # 5. Live Window Visual Capture
    win = bundle.window
    if win.get("window_found"):
        ws = win.get("window_size")
        lines.append(
            f"5. [ONLINE]  Live Screen Capture: Civ 6 window detected ({ws[0]}x{ws[1]}) — call capture_game_screen() for live visual HUD/map inspection"
        )
    elif win.get("process_running"):
        lines.append(
            "5. [PARTIAL] Live Screen Capture: Civ 6 process running, window not visible (avoid minimized/exclusive fullscreen)"
        )
    else:
        lines.append("5. [OFFLINE] Live Screen Capture: Civ 6 is not currently running")

    lines.append("")
    # Recommended workflow
    if t.reachable and t.in_game:
        lines.append(
            "Recommended Strategy: FireTuner is live — you can combine standard read-only queries (get_game_overview, get_cities, get_units, get_map_area) with get_mp_advisor_briefing() and capture_game_screen()."
        )
    elif obs.latest_snapshot is not None:
        lines.append(
            "Recommended Strategy: UI Observer Mod + Native Logs active (no FireTuner needed!) — use get_mp_advisor_briefing(), get_observer_snapshot(), and capture_game_screen()."
        )
    elif lg.available:
        lines.append(
            "Recommended Strategy: FireTuner is offline, but Native Turn Logs + Saves are ready! Use get_mp_advisor_briefing() and get_log_telemetry() for turn-by-turn empire trends, and capture_game_screen() when Civ 6 is open for real-time map/tactical visuals."
        )
    else:
        lines.append(
            "Recommended Strategy: Launch Civ 6 and enter a match. Native Turn Logs will populate automatically on turn 1, and capture_game_screen() works immediately."
        )

    return "\n".join(lines)


def _compute_diagnostics(
    logs: LogTelemetrySnapshot,
    local_stat: PlayerStatRow,
    prev_stat: PlayerStatRow | None,
    scope: str,
) -> list[str]:
    """Generate concise, high-signal strategic alerts from telemetry trends."""
    alerts: list[str] = []
    turn = logs.latest_turn or local_stat.turn
    local = logs.local_player
    if local is None:
        return alerts

    # 1. Treasury stockpile alerts
    if local_stat.gold_balance >= 300:
        alerts.append(
            f"Unspent Gold ({local_stat.gold_balance}g, +{local_stat.gold_per_turn}/t): consider buying a Builder, Trader, key building, or upgrading units."
        )
    if local_stat.faith_balance >= 250 and local_stat.faith_per_turn >= 5:
        alerts.append(
            f"Faith Stockpile ({local_stat.faith_balance}f, +{local_stat.faith_per_turn}/t): check Monumentality civilian buys, Great People patronage, or religious units."
        )

    # 2. Improvement ratio alert
    if local_stat.population >= 10 and local_stat.tiles_improved < max(4, local_stat.population // 2):
        alerts.append(
            f"Low Tile Improvements ({local_stat.tiles_improved} improved tiles for {local_stat.population} pop across {local_stat.num_cities} cities): prioritize Builders to stop working unimproved tiles."
        )

    # 3. Growth / momentum delta vs N turns ago
    if prev_stat is not None and local_stat.turn > prev_stat.turn:
        dt = local_stat.turn - prev_stat.turn
        d_sci = local_stat.science_per_turn - prev_stat.science_per_turn
        d_cul = local_stat.culture_per_turn - prev_stat.culture_per_turn
        d_units = (local_stat.land_units + local_stat.naval_units) - (
            prev_stat.land_units + prev_stat.naval_units
        )
        if d_sci <= 0 and turn >= 20:
            alerts.append(
                f"Science/t Stagnant over last {dt} turns ({prev_stat.science_per_turn} -> {local_stat.science_per_turn}/t): check Campus placement, Libraries, or Pingala."
            )
        if d_cul <= 0 and turn >= 20:
            alerts.append(
                f"Culture/t Stagnant over last {dt} turns ({prev_stat.culture_per_turn} -> {local_stat.culture_per_turn}/t): check Monuments, Theater Squares, or Cultural city-states."
            )
        if d_units < 0:
            alerts.append(
                f"Military Losses: total units dropped by {-d_units} over the last {dt} turns ({prev_stat.land_units + prev_stat.naval_units} -> {local_stat.land_units + local_stat.naval_units})."
            )

    # 4. Met rival comparison (strictly within allowed scope!)
    rival_rows: list[tuple[str, PlayerStatRow]] = []
    for pid, ident in logs.players.items():
        if pid == local.player_id or ident.is_city_state or ident.is_free_cities:
            continue
        if pid in logs.team_ally_ids:
            continue
        if scope == "self":
            continue
        if scope == "fair" and pid not in logs.met_player_ids:
            continue
        rstat = latest_stat_for_civ(logs, ident.civ_type)
        if rstat:
            rival_rows.append((ident.label, rstat))

    if rival_rows:
        top_sci_lbl, top_sci = max(rival_rows, key=lambda x: x[1].science_per_turn)
        if top_sci.science_per_turn >= max(10, int(local_stat.science_per_turn * 1.4)):
            alerts.append(
                f"Science Gap vs Met Rival: {top_sci_lbl} leads at +{top_sci.science_per_turn} Sci/t vs your +{local_stat.science_per_turn}/t ({top_sci.techs} vs {local_stat.techs} techs)."
            )
        top_cul_lbl, top_cul = max(rival_rows, key=lambda x: x[1].culture_per_turn)
        if top_cul.culture_per_turn >= max(10, int(local_stat.culture_per_turn * 1.5)):
            alerts.append(
                f"Culture Gap vs Met Rival: {top_cul_lbl} leads at +{top_cul.culture_per_turn} Cul/t vs your +{local_stat.culture_per_turn}/t."
            )

    # 5. Recent combat involving local player or team ally
    recent_fights = [
        c
        for c in logs.combats
        if c.turn >= max(1, turn - 2)
        and (
            local.player_id in (c.attacker_pid, c.defender_pid)
            or c.attacker_pid in logs.team_ally_ids
            or c.defender_pid in logs.team_ally_ids
        )
    ]
    if recent_fights:
        alerts.append(
            f"Active Combat ({len(recent_fights)} engagements in T{max(1, turn - 2)}-T{turn}): inspect tactical map with capture_game_screen(region='center_map') or get_log_telemetry('combat')."
        )

    return alerts


async def build_advisor_briefing(
    conn: GameConnection | None = None,
    *,
    player: str | None = None,
    scope: str | None = None,
    recent_turns: int = 5,
    match_id: str | None = None,
    turn: int | None = None,
    logs_dir: Path | None = None,
    saves_dir: Path | None = None,
    mods_dir: Path | None = None,
    data_dir: Path | None = None,
    skip_tuner: bool = False,
) -> str:
    """Build a unified, multiplayer-safe strategic advisor briefing."""
    sc = (scope or default_log_scope()).strip().lower()
    if sc not in ("fair", "self", "all"):
        sc = "fair"

    bundle = await probe_all_sources(
        conn=conn,
        logs_dir=logs_dir,
        saves_dir=saves_dir,
        mods_dir=mods_dir,
        data_dir=data_dir,
        match_id=match_id,
        turn=turn,
        player_hint=player,
        skip_tuner=skip_tuner,
    )

    logs = bundle.logs
    obs = bundle.observer
    sv = bundle.latest_save
    tuner = bundle.tuner

    is_historical = (bundle.active_match_id != "live") or (bundle.target_turn is not None)

    active_sources: list[str] = []
    if tuner.reachable and tuner.in_game:
        active_sources.append("FireTuner(live)")
    if obs.latest_snapshot is not None and not is_historical:
        active_sources.append("UI-Observer(Lua.log)")
    elif obs.native_lua.has_activity and not is_historical:
        active_sources.append("Native-Lua(live)")
    if logs.available:
        active_sources.append("Native-Logs(CSV)")
    if sv is not None:
        try:
            deep_probe = parse_save_deep(sv.path, saves_dir)
            active_sources.append(
                "Civ6Save(Deep-Zlib)" if deep_probe.decompressed_bytes > 0 else "AutoSave-Header"
            )
        except OSError:
            active_sources.append("AutoSave-Header")
    if bundle.window.get("window_found"):
        active_sources.append("Screen-Capture(ready)")

    if not active_sources:
        return (
            "No Civ 6 data sources found yet.\n"
            + format_sources_status(bundle)
        )

    lines: list[str] = []
    # Session header
    session_role = logs.lobby.role
    if tuner.reachable and tuner.in_game and tuner.is_multiplayer is not None:
        session_role = (
            "mp_host"
            if (tuner.is_multiplayer and tuner.is_host)
            else ("mp_client" if tuner.is_multiplayer else "single_player")
        )
    is_historical = (bundle.active_match_id != "live") or (bundle.target_turn is not None)
    turn_val = (
        logs.latest_turn
        if is_historical and logs.latest_turn is not None
        else (
            tuner.turn
            if (tuner.reachable and tuner.in_game and tuner.turn is not None)
            else (
                obs.latest_snapshot.get("turn")
                if obs.latest_snapshot is not None
                else (logs.latest_turn if logs.latest_turn is not None else (sv.turn if sv else "?"))
            )
        )
    )

    lines.append(
        f"=== Civ 6 Multiplayer Advisor Briefing (Turn {turn_val} | Role: {session_role} | Scope: {sc.upper()}) ==="
    )
    if is_historical:
        range_s = (
            f"T{logs.available_turns[0]}..T{logs.available_turns[-1]}"
            if logs.available_turns
            else "?"
        )
        tt_s = f"Time-Travel T{bundle.target_turn}" if bundle.target_turn is not None else "Latest Turn"
        lines.append(
            f"Context: Match={bundle.active_match_id} | View={tt_s} (Available Turns: {range_s})"
        )
    lines.append("Active Sources: " + ", ".join(active_sources))
    if sv is not None:
        setup_bits = [
            x
            for x in (sv.game_speed, sv.map_size, sv.difficulty, sv.era, sv.ruleset)
            if x
        ]
        if setup_bits:
            lines.append("Game Setup (from save header): " + " | ".join(setup_bits))
    if logs.last_updated is not None:
        lines.append(f"Log Freshness: {logs.last_updated:%Y-%m-%d %H:%M:%S}")

    if logs.local_player_ambiguous and len(logs.human_players) > 1:
        humans_s = ", ".join(p.label for p in logs.human_players)
        lines.append(
            f"[!] Multiple human slots detected: {humans_s}. "
            f"Currently focusing on {logs.local_player.label if logs.local_player else '?'}. "
            "Pass player='<your nickname or civ>' or set CIV_MCP_LOCAL_PLAYER to switch perspective."
        )

    # Observer live section (only for live latest turn — never mix live mid-turn data into historical time-travel!)
    if obs.latest_snapshot is not None and not is_historical:
        snap = obs.latest_snapshot
        lines.append("")
        lines.append("--- Live UI Observer State (Real-Time Client Snapshot) ---")
        active_s = "YES" if snap.get("is_turn_active") else "NO (waiting)"
        lines.append(
            f"Turn {snap.get('turn', '?')} | Active Turn: {active_s} | "
            f"Tech: {snap.get('research', {}).get('tech', '?')} ({snap.get('research', {}).get('tech_turns', '?')}t) | "
            f"Civic: {snap.get('research', {}).get('civic', '?')} ({snap.get('research', {}).get('civic_turns', '?')}t)"
        )
        cities = snap.get("cities") or []
        if cities:
            lines.append(f"Your Cities ({len(cities)}):")
            for c in cities[:12]:
                lines.append(
                    f"  - {c.get('name', '?')} (pop {c.get('pop', '?')}): building {c.get('producing', 'None')} "
                    f"({c.get('prod_turns', '?')}t) | Food {c.get('food', 0)} Prod {c.get('prod', 0)} "
                    f"Sci {c.get('sci', 0)} Cul {c.get('cul', 0)} | Housing {c.get('housing', '?')} Amen {c.get('amenities', '?')}"
                )
        threats = snap.get("visible_threats") or []
        if threats:
            lines.append(f"Visible Foreign/Hostile Units ({len(threats)}):")
            for th in threats[:10]:
                lines.append(
                    f"  - {th.get('owner', '?')} {th.get('type', '?')} at ({th.get('x', '?')},{th.get('y', '?')}) HP {th.get('hp', '?')}"
                )

    # Native Turn Logs section
    if logs.available and logs.local_player and logs.latest_turn is not None:
        local = logs.local_player
        t_log = logs.latest_turn
        sync = compute_turn_sync_status(logs)
        lstat = latest_stat_for_civ(logs, local.civ_type)
        lscore = latest_score_for_pid(logs, local.player_id)
        local_turn = lstat.turn if lstat else t_log

        if sync.is_half_flushed or logs.lobby.is_multiplayer:
            lines.append(f"Turn Sync: {sync.summary}")

        # Find previous turn for trend delta (relative to local_turn, not half-flushed t_log)
        prev_turns = sorted(
            t for t in logs.stats_by_turn if t < local_turn and local.civ_type in logs.stats_by_turn[t]
        )
        prev_stat: PlayerStatRow | None = None
        if prev_turns:
            target_prev = max(1, local_turn - max(1, recent_turns))
            chosen = min(prev_turns, key=lambda t: abs(t - target_prev))
            prev_stat = logs.stats_by_turn[chosen][local.civ_type]

        if lstat:
            lines.append("")
            lag_note = f" (latest flushed T{lstat.turn}; log head T{t_log})" if lstat.turn != t_log else f", Turn {lstat.turn}"
            lines.append(f"--- Your Empire ({local.label}{lag_note}) ---")
            score_s = (
                f"Score {lscore.total} (Emp {lscore.empire} Tech {lscore.tech} Civ {lscore.civics} Era {lscore.era} GP {lscore.great_people} Wnd {lscore.wonder})"
                if lscore
                else "Score ?"
            )
            lines.append(score_s)
            lines.append(
                f"Cities: {lstat.num_cities} | Pop: {lstat.population} | Tiles: {lstat.tiles_owned} ({lstat.tiles_improved} improved) | "
                f"Techs: {lstat.techs} | Civics: {lstat.civics} | Units: {lstat.land_units} land, {lstat.naval_units} naval"
            )
            lines.append(
                f"Yields/t: Sci +{lstat.science_per_turn} | Cul +{lstat.culture_per_turn} | "
                f"Gold +{lstat.gold_per_turn} (bal {lstat.gold_balance}) | Faith +{lstat.faith_per_turn} (bal {lstat.faith_balance}) | "
                f"Prod +{lstat.production_per_turn} | Food +{lstat.food_per_turn}"
            )
            if lstat.tourism is not None:
                lines.append(
                    f"Yields by Source: Tiles {lstat.yields_from_tiles} | Buildings {lstat.yields_from_buildings} | "
                    f"Districts {lstat.yields_from_districts} | Pop {lstat.yields_from_population} | "
                    f"Trade {lstat.yields_from_trade_routes} || "
                    f"Tourism {lstat.tourism} | Diplo Favor {lstat.favor_balance} ({lstat.diplo_victory} DVP)"
                )
            if prev_stat is not None:
                dt = lstat.turn - prev_stat.turn
                lines.append(
                    f"Momentum (vs T{prev_stat.turn}, {dt}t): "
                    f"Cities {lstat.num_cities - prev_stat.num_cities:+d} | Pop {lstat.population - prev_stat.population:+d} | "
                    f"Sci {lstat.science_per_turn - prev_stat.science_per_turn:+d}/t | "
                    f"Cul {lstat.culture_per_turn - prev_stat.culture_per_turn:+d}/t | "
                    f"Prod {lstat.production_per_turn - prev_stat.production_per_turn:+d}/t | "
                    f"Units {(lstat.land_units + lstat.naval_units) - (prev_stat.land_units + prev_stat.naval_units):+d}"
                )

            # Team allies (co-op friends!)
            if logs.team_ally_ids and sc != "self":
                lines.append("")
                lines.append("--- Co-op Team Allies ---")
                for aid in sorted(logs.team_ally_ids):
                    aident = logs.players.get(aid)
                    astat = latest_stat_for_civ(logs, aident.civ_type) if aident else None
                    ascore = latest_score_for_pid(logs, aid)
                    if aident and astat:
                        atag = f" [T{astat.turn}]" if astat.turn != t_log else ""
                        lines.append(
                            f"  - {aident.label}{atag}: Score {ascore.total if ascore else '?'} | "
                            f"Cities {astat.num_cities} Pop {astat.population} | "
                            f"Sci +{astat.science_per_turn} Cul +{astat.culture_per_turn} Gold {astat.gold_balance}(+{astat.gold_per_turn}) "
                            f"Faith {astat.faith_balance}(+{astat.faith_per_turn}) | Units {astat.land_units}L/{astat.naval_units}N"
                        )

            # Met Civs HUD Ribbon comparison
            if sc != "self":
                met_major = [
                    (pid, ident)
                    for pid, ident in sorted(logs.players.items())
                    if pid != local.player_id
                    and pid not in logs.team_ally_ids
                    and not ident.is_city_state
                    and not ident.is_free_cities
                    and (sc == "all" or pid in logs.met_player_ids)
                ]
                if met_major:
                    lines.append("")
                    label_tag = "All Major Civs (UNFILTERED)" if sc == "all" else "Met Civilizations (HUD Ribbon)"
                    lines.append(f"--- {label_tag} ---")
                    for pid, ident in met_major:
                        rst = latest_stat_for_civ(logs, ident.civ_type)
                        rsc = latest_score_for_pid(logs, pid)
                        if not rst:
                            continue
                        rtag = f" [T{rst.turn}]" if rst.turn != t_log else ""
                        lines.append(
                            f"  - {ident.label}{rtag}: Score {rsc.total if rsc else '?'} | "
                            f"Techs {rst.techs} Civics {rst.civics} | "
                            f"Sci +{rst.science_per_turn} Cul +{rst.culture_per_turn} "
                            f"Gold {rst.gold_balance}(+{rst.gold_per_turn}) Faith {rst.faith_balance}(+{rst.faith_per_turn})"
                        )

            # Confirmed local city builds (fair-play filtered, fused with .Civ6Save deep city ownership!)
            obs_cities = {
                str(c.get("name", ""))
                for c in (obs.latest_snapshot.get("cities") or [])
                if isinstance(c, dict)
            } if obs.latest_snapshot else set()
            save_cities: set[str] = set()
            save_coords: dict[str, tuple[int, int]] = {}
            if bundle.active_match_id == "live":
                save_cities, save_coords = resolve_save_owned_cities_for_local(logs, saves_dir)
            owned_cities = known_local_cities(logs, obs_cities | save_cities)
            if owned_cities and (obs.latest_snapshot is None or is_historical):
                recent_builds: dict[str, Any] = {}
                for b in logs.city_builds:
                    if b.turn >= max(1, t_log - 2) and b.city_name.lower() in owned_cities:
                        recent_builds[b.city_key] = b
                if recent_builds:
                    src_note = "Save+CSV" if save_cities else "Governors+CSV"
                    lines.append("")
                    lines.append(
                        f"--- Local City Production ({len(recent_builds)} cities, via {src_note}) ---"
                    )
                    for b in sorted(recent_builds.values(), key=lambda x: x.city_name):
                        rem = max(0.0, b.production_needed - b.current_production)
                        eta = (
                            "done"
                            if rem <= 0
                            else (
                                f"~{max(1, int((rem + b.production_added - 0.01) // b.production_added))}t"
                                if b.production_added > 0
                                else "?"
                            )
                        )
                        xy = save_coords.get(b.city_name.lower())
                        xy_s = f" @({xy[0]},{xy[1]})" if xy else ""
                        lines.append(
                            f"  - [T{b.turn}] {b.city_name}{xy_s}: {b.current_item} "
                            f"({b.current_production:.1f}/{b.production_needed:.0f}, +{b.production_added:.1f}/t, ETA {eta})"
                        )

            # Research, Civics & Policies (from AI_Research.csv & AI_GovtPolicies.csv)
            if logs.local_research is not None:
                lr = logs.local_research
                lines.append("")
                lines.append("--- Tech, Civic & Policy State ---")
                if lr.available_techs:
                    active_t = [x for x in lr.available_techs if x[2] == "RESEARCHING"]
                    next_t = [x for x in lr.available_techs if x[2] != "RESEARCHING"][:5]
                    act_s = (
                        f"Researching: {active_t[0][0]} ({active_t[0][1]}t) | "
                        if active_t
                        else ""
                    )
                    nxt_s = ", ".join(
                        f"{n} ({tl}t{', BOOSTED' if bst == 'BOOSTED' else ''})"
                        for n, tl, bst, _ in next_t
                    )
                    lines.append(f"  Techs ({len(lr.owned_techs)} owned): {act_s}Next options: {nxt_s}")
                if lr.available_civics:
                    civ_s = ", ".join(f"{n} ({tl}t)" for n, tl, _ in lr.available_civics[:5])
                    lines.append(f"  Next Civics: {civ_s}")
                if lr.unlocked_policies:
                    pol_s = ", ".join(p for p, _ in lr.unlocked_policies[:10])
                    lines.append(
                        f"  Top Unlocked Policies ({len(lr.unlocked_policies)} total): {pol_s}"
                    )

            # Active Unit Roster (from UnitOperations.log) & Zero-Mod Live Lua.log UI State
            if logs.local_units is not None and logs.local_units.roster_counts:
                lu = logs.local_units
                roster_s = ", ".join(f"{u} x{cnt}" for u, cnt in lu.roster_counts[:12])
                lines.append(f"Active Units Seen (up to T{lu.latest_turn}): {roster_s}")

            if obs.native_lua.has_activity and not is_historical:
                nl_lines = format_native_lua_section(obs.native_lua, local_pid=local.player_id)
                for nline in nl_lines:
                    if nline.startswith("Live Trade Routes"):
                        lines.append(nline)

            # City-state envoys, Era Commemorations, Religion & War Weariness
            if logs.envoys:
                my_env: dict[int, tuple[int, bool]] = {}
                for ev in logs.envoys:
                    if ev.origin_pid == local.player_id:
                        prev = my_env.get(ev.dest_pid, (0, False))
                        my_env[ev.dest_pid] = (
                            max(prev[0], ev.total_tokens),
                            prev[1] or ("Unique Bonus" in ev.event),
                        )
                if my_env:
                    env_parts = [
                        f"{_player_label(logs, dpid)}: {cnt}{' [Suzerain]' if suz else ''}"
                        for dpid, (cnt, suz) in sorted(my_env.items(), key=lambda x: -x[1][0])
                    ]
                    lines.append("City-State Envoys: " + "; ".join(env_parts))

            my_commems = [
                e
                for e in logs.era_events
                if local.display_civ.lower() in e.civ_desc.lower()
                and "Commemoration" in e.detail
            ]
            if my_commems:
                last_c = my_commems[-1]
                lines.append(f"Era Dedication: {last_c.era} — {last_c.detail} (T{last_c.turn})")

            if logs.war_weariness:
                my_ww = [
                    f"vs {_player_label(logs, other)}: {val}"
                    for (pa, other), val in sorted(logs.war_weariness.items(), key=lambda x: -x[1])
                    if pa == local.player_id
                ]
                if my_ww:
                    lines.append("War Weariness: " + "; ".join(my_ww))

            # Recent boosts & governors
            recent_boosts = [
                b for b in logs.boosts if b.player_id == local.player_id and b.turn >= max(1, t_log - 5)
            ]
            if recent_boosts:
                lines.append("")
                lines.append(
                    "Recent Boosts: "
                    + ", ".join(f"T{b.turn} {b.boosted_item}({b.progress})" for b in recent_boosts[-8:])
                )

            my_govs = [g for g in logs.governors if g.owner_civ == local.civ_type]
            if my_govs:
                gov_city: dict[str, str] = {}
                gov_event: dict[str, str] = {}
                for g in my_govs:
                    if g.city_key != "NO CITY":
                        gov_city[g.governor_name] = g.city_name
                    gov_event[g.governor_name] = f"{g.event_type}, T{g.turn}"
                gov_parts = [
                    f"{name} @ {gov_city.get(name, 'Unassigned')} ({ev})"
                    for name, ev in gov_event.items()
                ]
                lines.append("Governors: " + "; ".join(gov_parts))

            # Recent wars / diplomacy / deals involving local player or ally
            important_diplo = [
                ev
                for ev in logs.diplomacy_events
                if ev.turn >= max(1, t_log - 10)
                and any(k in ev.action.lower() for k in ("war", "peace", "alliance", "denounce", "friend", "suzerain"))
                and (
                    sc == "all"
                    or str(local.player_id) in (ev.initiator, ev.recipient)
                    or ev.initiator in {str(a) for a in logs.team_ally_ids}
                    or ev.recipient in {str(a) for a in logs.team_ally_ids}
                )
            ]
            if important_diplo:
                lines.append("")
                lines.append("--- Recent Key Diplomacy (Last 10 Turns) ---")
                for ev in important_diplo[-8:]:
                    i_l = _player_label(logs, int(ev.initiator)) if ev.initiator.isdigit() else ev.initiator
                    r_l = _player_label(logs, int(ev.recipient)) if ev.recipient.isdigit() else ev.recipient
                    det = f" ({ev.details})" if ev.details else ""
                    lines.append(f"  - [T{ev.turn}] {i_l} -> {r_l}: {ev.action}{det}")

            # Strategic diagnostics
            alerts = _compute_diagnostics(logs, lstat, prev_stat, sc)
            if alerts:
                lines.append("")
                lines.append("--- Strategic Highlights & Warnings ---")
                for a in alerts:
                    lines.append(f"  * {a}")

    # Next-step hints for the advisor LLM
    lines.append("")
    lines.append(
        "Tip: Drill into structured data with get_log_telemetry(category='builds'|'research'|'units'|'envoys'|'empire_extra'|'trends'|'combat'|'diplomacy') "
        "or inspect_save_file() (press Ctrl+S in-game anytime to refresh .Civ6Save mid-turn); "
        "use capture_game_screen(region='full'|'hud_overview'|'center_map'|'unit_or_city_panel') selectively for visual hex terrain & tactical unit positioning."
    )

    return "\n".join(lines)
