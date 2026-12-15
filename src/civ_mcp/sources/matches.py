"""Match archive management, save campaign grouping, and hot-swappable turn context.

Civ 6 overwrites its live ``Logs/*.csv`` files each time the game restarts.
This module lets users:
1. Archive the current Civ 6 match (key turn CSVs, lobby config, and save header)
   into ``<data_dir>/matches/<match_id>/`` so past games remain browsable forever.
2. Switch the active advisor context between the live match (``"live"``) and any
   archived match, and switch the active inspection turn (``target_turn``) to any
   historical turn ``1..N`` — hot-reloaded by ``civ-mcp`` without restarting ``agy``.
3. Browse and group native ``.Civ6Save`` campaigns across ``Saves/Multi/auto``,
   ``Saves/Multi/auto/prev``, ``Saves/Single/auto``, and manual saves.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from civ_mcp.settings import LOGS_DIR_ENV, MATCH_ID_ENV, TARGET_TURN_ENV
from civ_mcp.sources.logs import read_log_telemetry
from civ_mcp.sources.paths import get_data_dir, get_logs_dir, get_saves_root_dir
from civ_mcp.sources.saves import SaveMetadata, list_save_metadata

# Compact set of Civ 6 log files needed for full turn-by-turn advisor analysis
# (deliberately skips 200MB net_message_debug.log / AI_Behavior_Trees.csv!)
ARCHIVE_LOG_FILES = (
    "Player_Stats.csv",
    "Player_Stats_2.csv",
    "Game_PlayerScores.csv",
    "City_BuildQueue.csv",
    "CombatLog.csv",
    "DiplomacySummary.csv",
    "DiplomacyDeals.log",
    "DiplomacyModifiers.csv",
    "Game_TradeManager.csv",
    "Game_Boosts.csv",
    "Game_GreatPeople.csv",
    "Governors.csv",
    "World_Congress.csv",
    "Game_Religion.csv",
    "Game_RandomEvents.csv",
    "Game_Influence.csv",
    "Player_WarWeariness.csv",
    "DynamicEmpires.csv",
    "GameCoreAppConfig.log",
    "Lua.log",
    "net_connection_debug.log",
)

ARCHIVE_FILTERED_HUMAN_LOGS = (
    "AI_Research.csv",
    "AI_GovtPolicies.csv",
    "UnitOperations.log",
)

_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_\-]+")


@dataclass
class ActiveAdvisorContext:
    """Hot-swappable active match and turn selection shared between GUI and MCP server."""

    match_id: str = "live"  # "live" or archived match_id
    target_turn: int | None = None  # None = latest turn, int = time-travel to turn <= target_turn
    selected_save: str | None = None  # optional selected .Civ6Save path or name
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ActiveAdvisorContext:
        mid = str(data.get("match_id", "live") or "live").strip() or "live"
        raw_turn = data.get("target_turn")
        turn: int | None = None
        if isinstance(raw_turn, int) and raw_turn >= 1:
            turn = raw_turn
        elif isinstance(raw_turn, str) and raw_turn.strip().isdigit():
            val = int(raw_turn.strip())
            turn = val if val >= 1 else None
        sel_save = str(data.get("selected_save", "") or "").strip() or None
        upd = str(data.get("updated_at", "") or "")
        return cls(match_id=mid, target_turn=turn, selected_save=sel_save, updated_at=upd)


@dataclass
class MatchArchiveMeta:
    """Metadata stored in ``<data_dir>/matches/<match_id>/match.json``."""

    match_id: str
    name: str
    created_at: str
    min_turn: int | None
    max_turn: int | None
    available_turns: list[int]
    role: str
    lobby_mode: str | None
    humans: list[str]
    game_setup: dict[str, str]
    save_name: str | None = None
    notes: str = ""
    size_bytes: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MatchArchiveMeta:
        return cls(
            match_id=str(data.get("match_id", "")),
            name=str(data.get("name", "")),
            created_at=str(data.get("created_at", "")),
            min_turn=data.get("min_turn"),
            max_turn=data.get("max_turn"),
            available_turns=[int(t) for t in (data.get("available_turns") or [])],
            role=str(data.get("role", "unknown")),
            lobby_mode=data.get("lobby_mode"),
            humans=[str(h) for h in (data.get("humans") or [])],
            game_setup=dict(data.get("game_setup") or {}),
            save_name=data.get("save_name"),
            notes=str(data.get("notes", "") or ""),
            size_bytes=int(data.get("size_bytes", 0) or 0),
        )


def _active_context_path(data_dir: Path | None = None) -> Path:
    return (data_dir or get_data_dir()) / "active_context.json"


def _matches_root(data_dir: Path | None = None) -> Path:
    return (data_dir or get_data_dir()) / "matches"


def _sanitize_match_id(raw: str) -> str:
    cleaned = _SAFE_ID_RE.sub("-", raw.strip()).strip("-")
    if not cleaned or cleaned in (".", "..", "live"):
        return f"match-{datetime.now():%Y%m%d-%H%M%S}"
    return cleaned[:64]


def _dir_size_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for p in path.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def load_active_context(
    data_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> ActiveAdvisorContext:
    """Load the active match & turn context (env vars override saved JSON if set)."""
    env = os.environ if environ is None else environ
    ctx = ActiveAdvisorContext()
    path = _active_context_path(data_dir)
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                ctx = ActiveAdvisorContext.from_dict(raw)
        except (OSError, ValueError):
            pass

    # Explicit environment variable overrides (used by CLI flags or tests)
    env_mid = env.get(MATCH_ID_ENV, "").strip()
    if env_mid:
        ctx.match_id = env_mid
    env_turn = env.get(TARGET_TURN_ENV, "").strip()
    if env_turn.isdigit() and int(env_turn) >= 1:
        ctx.target_turn = int(env_turn)

    return ctx


def save_active_context(
    ctx: ActiveAdvisorContext,
    data_dir: Path | None = None,
) -> ActiveAdvisorContext:
    """Atomically persist the active match & turn selection."""
    ctx.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    path = _active_context_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(ctx.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp, path)
    return ctx


def resolve_effective_context(
    *,
    logs_dir: Path | None = None,
    match_id: str | None = None,
    turn: int | None = None,
    data_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[Path, str, int | None]:
    """Resolve ``(effective_logs_dir, effective_match_id, effective_turn)``.

    Priority:
    1. Explicit ``logs_dir`` argument (always respected directly — keeps tests isolated).
    2. Explicit ``CIV_MCP_LOGS_DIR`` env var (unless an explicit ``match_id`` archive is requested).
    3. Explicit ``match_id`` arg -> archived match directory or ``"live"``.
    4. Persisted ``active_context.json`` (only when ``logs_dir`` is omitted).
    """
    env = os.environ if environ is None else environ
    if logs_dir is not None:
        return logs_dir, (match_id or "live"), turn

    env_logs = env.get(LOGS_DIR_ENV, "").strip()
    if env_logs and not match_id:
        eff_turn = turn
        if eff_turn is None:
            raw_t = env.get(TARGET_TURN_ENV, "").strip()
            if raw_t.isdigit() and int(raw_t) >= 1:
                eff_turn = int(raw_t)
        return Path(env_logs).expanduser(), "live", eff_turn

    saved = load_active_context(data_dir=data_dir, environ=env)
    eff_mid = (match_id if match_id is not None else saved.match_id) or "live"
    eff_turn = turn if turn is not None else saved.target_turn

    if eff_mid != "live":
        archived_logs = _matches_root(data_dir) / eff_mid / "logs"
        if archived_logs.exists() and archived_logs.is_dir():
            return archived_logs, eff_mid, eff_turn
        # Archived match was deleted — gracefully fall back to live
        eff_mid = "live"

    return get_logs_dir(env), eff_mid, eff_turn


def get_match_logs_dir(match_id: str, data_dir: Path | None = None) -> Path | None:
    if not match_id or match_id == "live":
        return get_logs_dir()
    p = _matches_root(data_dir) / match_id / "logs"
    return p if p.exists() and p.is_dir() else None


def archive_current_match(
    name: str | None = None,
    *,
    notes: str = "",
    logs_dir: Path | None = None,
    saves_dir: Path | None = None,
    data_dir: Path | None = None,
) -> tuple[bool, str, MatchArchiveMeta | None]:
    """Snapshot the current live Civ 6 Logs + latest save metadata into an archived match."""
    src_logs = logs_dir or get_logs_dir()
    if not src_logs.exists():
        return False, f"未找到 Civ 6 日志目录: {src_logs}", None

    snap = read_log_telemetry(logs_dir=src_logs)
    if not snap.available:
        return False, f"当前日志目录中没有可归档的回合数据 ({src_logs})", None

    saves = list_save_metadata(saves_root=saves_dir, mode="all", limit=1)
    latest_save = saves[0] if saves else None

    turns = sorted(snap.stats_by_turn.keys())
    min_t = turns[0] if turns else None
    max_t = turns[-1] if turns else snap.latest_turn
    ts = datetime.now()
    default_name = (
        f"{'联机' if snap.lobby.is_multiplayer else '单机'} T{max_t or '?'} "
        f"({', '.join(p.display_civ for p in snap.human_players[:2]) or 'Match'})"
    )
    display_name = (name or "").strip() or default_name
    ascii_tail = _SAFE_ID_RE.sub("-", display_name).strip("-")
    if not ascii_tail:
        civ_slug = "-".join(p.display_civ.lower() for p in snap.human_players[:2]) or "match"
        ascii_tail = f"t{max_t or 0}-{civ_slug}"
    slug = _sanitize_match_id(f"{ts:%Y%m%d-%H%M%S}-{ascii_tail}")

    mroot = _matches_root(data_dir)
    dest = mroot / slug
    dest_logs = dest / "logs"
    dest_logs.mkdir(parents=True, exist_ok=True)

    copied = 0
    for fname in ARCHIVE_LOG_FILES:
        src = src_logs / fname
        if src.exists() and src.is_file():
            try:
                shutil.copy2(src, dest_logs / fname)
                copied += 1
            except OSError:
                continue

    # Compactly archive human-player rows from large research/policy/unit logs (~50KB vs 5MB!)
    human_pids = {p.player_id for p in snap.human_players} or ({snap.local_player.player_id} if snap.local_player else {0})
    csv_tokens = tuple(f", {pid}," for pid in sorted(human_pids))
    uop_tokens = tuple(f", Adding, {pid}," for pid in sorted(human_pids))
    for fname in ARCHIVE_FILTERED_HUMAN_LOGS:
        src = src_logs / fname
        if not src.exists() or not src.is_file():
            continue
        markers = uop_tokens if fname.endswith(".log") else csv_tokens
        try:
            kept: list[str] = []
            with src.open("r", encoding="utf-8", errors="ignore") as f:
                first = f.readline()
                if first:
                    kept.append(first)
                for line in f:
                    if any(tok in line for tok in markers):
                        kept.append(line)
            if len(kept) > 1:
                (dest_logs / fname).write_text("".join(kept), encoding="utf-8")
                copied += 1
        except OSError:
            continue

    if copied == 0:
        shutil.rmtree(dest, ignore_errors=True)
        return False, "未能复制任何日志文件，归档已取消。", None

    game_setup: dict[str, str] = {}
    if latest_save is not None:
        for k, v in (
            ("era", latest_save.era),
            ("speed", latest_save.game_speed),
            ("map_size", latest_save.map_size),
            ("difficulty", latest_save.difficulty),
            ("ruleset", latest_save.ruleset),
        ):
            if v:
                game_setup[k] = v

    meta = MatchArchiveMeta(
        match_id=slug,
        name=display_name,
        created_at=ts.strftime("%Y-%m-%d %H:%M:%S"),
        min_turn=min_t,
        max_turn=max_t,
        available_turns=turns,
        role=snap.lobby.role,
        lobby_mode=snap.lobby.lobby_mode,
        humans=[p.label for p in snap.human_players],
        game_setup=game_setup,
        save_name=latest_save.name if latest_save else None,
        notes=notes.strip(),
        size_bytes=_dir_size_bytes(dest),
    )
    (dest / "match.json").write_text(
        json.dumps(meta.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return True, f"已归档对局「{display_name}」（T{min_t or '?'}–T{max_t or '?'}，{copied} 个日志文件）", meta


def list_archived_matches(data_dir: Path | None = None) -> list[MatchArchiveMeta]:
    """Return all archived matches sorted newest-first."""
    mroot = _matches_root(data_dir)
    if not mroot.exists():
        return []
    items: list[MatchArchiveMeta] = []
    for sub in mroot.iterdir():
        if not sub.is_dir():
            continue
        meta_file = sub / "match.json"
        if not meta_file.exists():
            continue
        try:
            raw = json.loads(meta_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                meta = MatchArchiveMeta.from_dict(raw)
                meta.size_bytes = _dir_size_bytes(sub)
                items.append(meta)
        except (OSError, ValueError):
            continue
    items.sort(key=lambda m: m.created_at, reverse=True)
    return items


def rename_archived_match(
    match_id: str,
    new_name: str,
    *,
    notes: str | None = None,
    data_dir: Path | None = None,
) -> tuple[bool, str]:
    """Rename or update notes on an archived match."""
    safe = Path(match_id).name
    if not safe or safe != match_id or safe in (".", "..", "live"):
        return False, f"非法 match_id: {match_id}"
    meta_file = _matches_root(data_dir) / safe / "match.json"
    if not meta_file.exists():
        return False, f"未找到归档对局: {match_id}"
    try:
        raw = json.loads(meta_file.read_text(encoding="utf-8"))
        meta = MatchArchiveMeta.from_dict(raw)
        if new_name.strip():
            meta.name = new_name.strip()
        if notes is not None:
            meta.notes = notes.strip()
        meta_file.write_text(
            json.dumps(meta.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return True, f"已更新对局「{meta.name}」"
    except (OSError, ValueError) as exc:
        return False, f"更新失败: {exc}"


def delete_archived_match(
    match_id: str,
    data_dir: Path | None = None,
) -> tuple[bool, str]:
    """Delete an archived match folder cleanly (resets active context to live if selected)."""
    safe = Path(match_id).name
    if not safe or safe != match_id or safe in (".", "..", "live"):
        return False, f"不能删除实时对局或非法 ID: {match_id}"
    target = _matches_root(data_dir) / safe
    if not target.exists() or not target.is_dir():
        return False, f"归档对局不存在: {match_id}"
    try:
        shutil.rmtree(target)
    except OSError as exc:
        return False, f"删除失败: {exc}"

    ctx = load_active_context(data_dir=data_dir)
    if ctx.match_id == safe:
        ctx.match_id = "live"
        ctx.target_turn = None
        save_active_context(ctx, data_dir=data_dir)
    return True, f"已删除归档对局 {safe}"


def group_saves_by_campaign(
    saves_root: Path | None = None,
    *,
    limit_per_group: int = 25,
) -> list[dict[str, Any]]:
    """Group native ``.Civ6Save`` files by folder/campaign for easy browsing."""
    all_saves = list_save_metadata(
        saves_root=saves_root, mode="all", include_prev=True, limit=120
    )
    groups: dict[str, list[SaveMetadata]] = {}
    for s in all_saves:
        groups.setdefault(s.category, []).append(s)

    labels = {
        "multi_auto": "联机自动存档 (Multi/auto)",
        "multi": "联机手动存档 (Multi)",
        "multi_prev": "上一局联机存档 (Multi/auto/prev)",
        "single_auto": "单机自动存档 (Single/auto)",
        "single": "单机手动存档 (Single)",
    }
    order = ["multi_auto", "multi", "multi_prev", "single_auto", "single"]
    keys = [k for k in order if k in groups] + [k for k in groups if k not in order]

    out: list[dict[str, Any]] = []
    for k in keys:
        sorted_group = sorted(
            groups[k],
            key=lambda s: (s.modified_at.timestamp(), s.turn if s.turn is not None else -1),
            reverse=True,
        )
        items = sorted_group[:limit_per_group]
        latest = items[0]
        out.append(
            {
                "category": k,
                "label": labels.get(k, k),
                "count": len(groups[k]),
                "folder": str(latest.path.parent),
                "latest_turn": latest.turn,
                "era": latest.era,
                "speed": latest.game_speed,
                "difficulty": latest.difficulty,
                "saves": [
                    {
                        "name": s.name,
                        "path": str(s.path),
                        "turn": s.turn,
                        "era": s.era,
                        "speed": s.game_speed,
                        "difficulty": s.difficulty,
                        "header_civ": s.header_civ,
                        "size_kb": s.size_bytes // 1024,
                        "modified": f"{s.modified_at:%Y-%m-%d %H:%M:%S}",
                    }
                    for s in items
                ],
            }
        )
    return out


def get_available_turns(
    *,
    match_id: str | None = None,
    logs_dir: Path | None = None,
    data_dir: Path | None = None,
) -> list[int]:
    """Return sorted list of turns available in the selected match's logs."""
    eff_logs, _, _ = resolve_effective_context(
        logs_dir=logs_dir, match_id=match_id, data_dir=data_dir
    )
    snap = read_log_telemetry(logs_dir=eff_logs)
    return sorted(snap.stats_by_turn.keys())


def format_matches_and_turns(
    *,
    logs_dir: Path | None = None,
    saves_dir: Path | None = None,
    data_dir: Path | None = None,
) -> str:
    """Format an LLM-readable overview of active context, live match, archived matches, and saves."""
    ctx = load_active_context(data_dir=data_dir)
    live_dir = logs_dir or get_logs_dir()
    live_snap = read_log_telemetry(logs_dir=live_dir)
    live_turns = sorted(live_snap.stats_by_turn.keys())
    archived = list_archived_matches(data_dir=data_dir)
    save_groups = group_saves_by_campaign(saves_root=saves_dir, limit_per_group=5)

    turn_label = f"T{ctx.target_turn} (time-travel)" if ctx.target_turn is not None else "Latest"
    lines = [
        "=== Civ 6 Match & Turn Context ===",
        f"Active Match: {ctx.match_id} | Active Turn Filter: {turn_label}",
        "",
        "--- Live Current Match (match_id='live') ---",
    ]
    if live_snap.available and live_turns:
        humans = ", ".join(p.label for p in live_snap.human_players) or "none"
        lines.append(
            f"  Turns: T{live_turns[0]}..T{live_turns[-1]} ({len(live_turns)} turns) | "
            f"Role: {live_snap.lobby.role} | Humans: {humans}"
        )
    else:
        lines.append(f"  No live logs found at {live_dir}")

    lines.append("")
    lines.append(f"--- Archived Matches ({len(archived)}) ---")
    if not archived:
        lines.append("  (none yet — archive the current match in the GUI '对局' tab)")
    else:
        for m in archived:
            mark = " [ACTIVE]" if m.match_id == ctx.match_id else ""
            tr = f"T{m.min_turn}..T{m.max_turn}" if m.max_turn is not None else "T?"
            lines.append(
                f"  - {m.match_id}{mark}: {m.name} | {tr} | {m.role} | "
                f"{', '.join(m.humans) or 'AI'} | {m.created_at}"
            )

    if save_groups:
        lines.append("")
        lines.append("--- Native .Civ6Save Folders ---")
        for g in save_groups:
            lines.append(
                f"  - {g['label']}: {g['count']} saves (latest T{g['latest_turn'] or '?'}, "
                f"{g['era'] or '?'}, {g['difficulty'] or '?'})"
            )

    lines.append("")
    lines.append(
        "Tip: Call switch_advisor_context(match_id='live'|'<id>', turn=<N or 0 for latest>) "
        "or pass match_id/turn directly to get_mp_advisor_briefing / get_log_telemetry."
    )
    return "\n".join(lines)
