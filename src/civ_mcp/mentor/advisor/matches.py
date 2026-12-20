"""What the agy advisor analyses: the live match or an archived one, at the latest
turn or an earlier one, and the state of the five data sources.

The choice is saved in ``active_context.json``, which the civ6-mcp server reads
on every tool call, so switching needs no restart of agy.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from civ_mcp.sources.logs import compute_turn_sync_status, read_log_telemetry
from civ_mcp.sources.matches import (
    archive_current_match,
    delete_archived_match,
    get_available_turns,
    group_saves_by_campaign,
    list_archived_matches,
    load_active_context,
    rename_archived_match,
    save_active_context,
)


def _turns(ctx_match: str, live_logs: Path) -> list[int]:
    if ctx_match == "live":
        return list(read_log_telemetry(logs_dir=live_logs).available_turns)
    return get_available_turns(match_id=ctx_match)


def matches_view(live_logs: Path, *, player_hint: str = "") -> dict[str, Any]:
    ctx = load_active_context()
    live = read_log_telemetry(logs_dir=live_logs, player_hint=player_hint or None)
    archived = list_archived_matches()
    turns = (
        list(live.available_turns)
        if ctx.match_id == "live"
        else get_available_turns(match_id=ctx.match_id)
    )
    return {
        "context": ctx.to_dict(),
        "turns": turns,
        "live": {
            "available": live.available,
            "latest_turn": live.latest_turn,
            "role": live.lobby.role,
            "lobby_mode": live.lobby.lobby_mode,
            "humans": [p.label for p in live.human_players],
            "updated": f"{live.last_updated:%Y-%m-%d %H:%M:%S}"
            if live.last_updated
            else None,
        },
        "archived": [m.to_dict() for m in archived],
        "save_groups": group_saves_by_campaign(),
    }


def set_context(
    live_logs: Path,
    *,
    match_id: str | None = None,
    target_turn: int | None = None,
    reset_turn: bool = False,
    selected_save: str | None = None,
) -> dict[str, Any]:
    ctx = load_active_context()
    if match_id is not None:
        mid = match_id.strip() or "live"
        if mid != "live" and mid not in {m.match_id for m in list_archived_matches()}:
            raise ValueError(f"没有这个归档对局：{mid}")
        if mid != ctx.match_id:
            ctx.match_id = mid
            if target_turn is None:
                ctx.target_turn = None
    if reset_turn:
        ctx.target_turn = None
    elif target_turn is not None:
        ctx.target_turn = target_turn if target_turn >= 1 else None
    if selected_save is not None:
        ctx.selected_save = selected_save.strip() or None
    save_active_context(ctx)
    return {"context": ctx.to_dict(), "turns": _turns(ctx.match_id, live_logs)}


def archive(live_logs: Path, name: str = "", notes: str = "") -> dict[str, Any]:
    ok, message, meta = archive_current_match(
        name.strip() or None, notes=notes, logs_dir=live_logs
    )
    if not ok:
        raise RuntimeError(message)
    return {"message": message, "match": meta.to_dict() if meta else None}


def rename(match_id: str, name: str, notes: str | None = None) -> str:
    if not name.strip():
        raise ValueError("名字不能为空")
    ok, message = rename_archived_match(match_id, name.strip(), notes=notes)
    if not ok:
        raise RuntimeError(message)
    return message


def delete(match_id: str) -> str:
    ctx = load_active_context()
    ok, message = delete_archived_match(match_id)
    if not ok:
        raise RuntimeError(message)
    if (
        ctx.match_id == match_id
    ):  # the advisor was looking at it: back to the live match
        ctx.match_id, ctx.target_turn = "live", None
        save_active_context(ctx)
    return message


def tuner_detail(tuner: Any) -> str:
    """The FireTuner probe's result in words (its own reasons are English, for the MCP tools)."""
    if tuner.reachable and tuner.in_game:
        return f"第 {tuner.turn} 回合（{tuner.civ_type}）" + (
            "，轮到你" if tuner.is_turn_active else "，等别人"
        )
    reason = tuner.reason or ""
    if reason.startswith("Skipped (historical"):
        return "看归档对局或以前的回合时不用它"
    if reason.startswith("Skipped"):
        return "这次没有检查"
    if tuner.reachable:
        return "连上了，但还没读到对局（主菜单、加载中，或联机时被限制）"
    return "没有连上：游戏没开、没启用 Tuner，或联机房间关掉了它（联机时这是正常的）"


def sources_status(live_logs: Path, *, player_hint: str = "") -> dict[str, Any]:
    """The five read-only sources the MCP server uses, as the advisor would see them now."""
    from civ_mcp.sources.advisor import probe_all_sources

    ctx = load_active_context()
    bundle = asyncio.run(
        probe_all_sources(
            player_hint=player_hint or None,
            logs_dir=live_logs if ctx.match_id == "live" else None,
            match_id=ctx.match_id,
            turn=ctx.target_turn,
        )
    )
    logs = bundle.logs
    sync = compute_turn_sync_status(logs)
    tuner = bundle.tuner
    observer = bundle.observer
    snapshot = observer.latest_snapshot
    native = observer.native_lua
    save = bundle.latest_save
    window = bundle.window

    if snapshot is not None:
        observer_detail = f"Mod 第 {snapshot.get('turn', '?')} 回合（{observer.snapshot_count} 条快照）"
    elif native.has_activity:
        observer_detail = (
            f"游戏自带日志里的实况（{len(native.active_trade_routes)} 条商路，"
            f"{len(native.selected_city_coords)} 个城市坐标）"
        )
    else:
        observer_detail = (
            "Mod 已安装，等它写入数据"
            if observer.mod_installed
            else "没有装旧版观察 Mod（可选）"
        )
    return {
        "context": ctx.to_dict(),
        "turns": list(logs.available_turns),
        "sources": {
            "logs": {
                "online": logs.available,
                "detail": (
                    f"第 {logs.latest_turn} 回合 · {logs.lobby.role}"
                    + (f"（{sync.summary}）" if sync.is_half_flushed else "")
                    if logs.available
                    else "没有找到联机日志"
                ),
            },
            "saves": {
                "online": save is not None,
                "detail": (
                    f"第 {save.turn if save.turn is not None else '?'} 回合 · {save.name}"
                    f"（{save.era or '?'} · {save.difficulty or '?'}）"
                    if save is not None
                    else "没有找到存档"
                ),
            },
            "observer": {
                "online": snapshot is not None or native.has_activity,
                "partial": observer.mod_installed,
                "detail": observer_detail,
            },
            "screen": {
                "online": bool(window.get("window_found")),
                "detail": (
                    f"找到游戏窗口（{window['window_size'][0]}×{window['window_size'][1]}）"
                    if window.get("window_found")
                    else (
                        "游戏在运行，窗口不可见"
                        if window.get("process_running")
                        else "游戏没在运行"
                    )
                ),
            },
            "tuner": {
                "online": bool(tuner.reachable and tuner.in_game),
                "partial": bool(tuner.reachable and not tuner.in_game),
                "detail": tuner_detail(tuner),
            },
        },
        "humans": [
            {"id": p.player_id, "label": p.label, "hint": p.nickname or p.display_civ}
            for p in logs.human_players
        ],
        "local_player": logs.local_player.label if logs.local_player else None,
    }
