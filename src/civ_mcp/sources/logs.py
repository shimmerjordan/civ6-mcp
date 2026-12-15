"""Native Civ 6 turn log & CSV telemetry reader with fair-play fog-of-war scoping.

Civ 6 continuously flushes structured CSV/log telemetry to its local ``Logs/``
directory on **both** single-player and multiplayer clients (even when FireTuner
TCP port 4318 is unavailable and zero mods are installed).

Because Civ 6 runs a deterministic lockstep simulation locally, raw CSV logs
contain rows for every civilization. To keep friends' multiplayer games fair,
all public-facing queries default to ``scope="fair"``:
- Full telemetry (yields, trends, boosts, governors, deals, combat, owned city
  builds) is shown ONLY for the local player.
- Public HUD-ribbon-equivalent metrics (score, yields, techs, civics, tourism,
  favor) are shown ONLY for civilizations the local player has met (plus same-
  team allies).
- Global public timelines (Great People, World Congress) are included.
- Unmet civilizations, third-party unseen combat, and opponents' private build
  queues are hidden unless ``scope="all"`` is explicitly requested (e.g. for
  post-game replay analysis).
"""

from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from civ_mcp.settings import VALID_LOG_SCOPES, default_log_scope, local_player_hint
from civ_mcp.sources.paths import get_logs_dir

BARBARIAN_PLAYER_ID = 63
FREE_CITIES_PLAYER_ID = 62


@dataclass(frozen=True)
class LobbyContext:
    """Multiplayer / single-player session context inferred from local logs."""

    role: str  # "mp_client", "mp_host", "single_player", "unknown"
    is_multiplayer: bool
    lobby_mode: str | None = None
    last_net_event: str | None = None
    has_net_log: bool = False
    lua_log_mtime: datetime | None = None
    players_config: dict[int, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class PlayerIdentity:
    """Reconstructed identity of a Civ 6 player slot."""

    player_id: int
    civ_type: str  # e.g. "CIVILIZATION_SCYTHIA"
    display_civ: str  # e.g. "Scythia"
    is_human: bool = False
    is_city_state: bool = False
    is_free_cities: bool = False
    is_alive: bool = True
    nickname: str | None = None
    team: int | None = None

    @property
    def label(self) -> str:
        if self.nickname:
            return f"{self.display_civ} ({self.nickname}, P{self.player_id})"
        tag = "Human" if self.is_human else ("CS" if self.is_city_state else "AI")
        return f"{self.display_civ} ({tag}, P{self.player_id})"


@dataclass(frozen=True)
class PlayerStatRow:
    """Merged per-turn stats from ``Player_Stats.csv`` + ``Player_Stats_2.csv``."""

    turn: int
    civ_type: str
    num_cities: int
    population: int
    techs: int
    civics: int
    land_units: int
    corps: int
    armies: int
    naval_units: int
    tiles_owned: int
    tiles_improved: int
    gold_balance: int
    faith_balance: int
    science_per_turn: int
    culture_per_turn: int
    gold_per_turn: int
    faith_per_turn: int
    production_per_turn: int
    food_per_turn: int
    # From Player_Stats_2.csv (total yields by source + tourism/favor/CO2)
    yields_from_tiles: int | None = None
    yields_from_buildings: int | None = None
    yields_from_districts: int | None = None
    yields_from_population: int | None = None
    yields_from_trade_routes: int | None = None
    tourism: int | None = None
    diplo_victory: int | None = None
    favor_balance: int | None = None
    favor_lifetime: int | None = None
    co2_per_turn: int | None = None


@dataclass(frozen=True)
class PlayerScoreRow:
    """Per-turn score breakdown from ``Game_PlayerScores.csv``."""

    turn: int
    player_id: int
    total: int
    civics: int
    empire: int
    great_people: int
    religion: int
    tech: int
    wonder: int
    trade: int
    era: int


@dataclass(frozen=True)
class DiplomacyEvent:
    turn: int
    initiator: str
    recipient: str
    action: str
    details: str


@dataclass(frozen=True)
class DealEvent:
    turn: int
    deal_id: int
    action: str  # "Enacting" | "Removing"
    player_a: int
    player_b: int
    items: tuple[str, ...]


@dataclass(frozen=True)
class CombatEvent:
    turn: int
    attacker_pid: int
    defender_pid: int
    attacker_unit: str
    defender_unit: str
    attacker_str: int
    defender_str: int
    attacker_dmg: int
    defender_dmg: int


@dataclass(frozen=True)
class CityBuildRow:
    turn: int
    city_key: str
    city_name: str
    production_added: float
    current_item: str
    current_production: float
    production_needed: float
    overflow: float


@dataclass(frozen=True)
class TradeRouteEvent:
    turn: int
    event: str
    origin_city: str
    dest_city: str
    origin_yields: tuple[float, ...]
    dest_yields: tuple[float, ...]


@dataclass(frozen=True)
class BoostEvent:
    turn: int
    player_id: int
    boosted_item: str
    progress: str


@dataclass(frozen=True)
class GreatPersonEvent:
    turn: int
    event: str
    individual: str
    gp_class: str
    era: str
    cost_or_extra: str
    recipient_pid: int | None


@dataclass(frozen=True)
class GovernorEvent:
    turn: int
    event_type: str
    governor_name: str
    owner_civ: str
    city_key: str
    city_name: str


@dataclass(frozen=True)
class WorldCongressEvent:
    turn: int
    event_type: str
    action: str
    player_id: int | None
    target: str


@dataclass(frozen=True)
class EnvoyEvent:
    """Envoy placement & suzerain bonus event from ``Game_Influence.csv``."""

    turn: int
    event: str
    origin_pid: int
    dest_pid: int
    total_tokens: int


@dataclass(frozen=True)
class ReligionEvent:
    """Pantheon & religion belief / city adoption from ``Game_Religion.csv``."""

    turn: int
    player_id: int
    action: str
    belief: str
    city_key: str
    city_name: str


@dataclass(frozen=True)
class EraCommemorationRow:
    """Era dedication / commemoration or historic moment from ``DynamicEmpires.csv``."""

    turn: int
    era: str
    civ_desc: str
    detail: str
    extra: str = ""


@dataclass(frozen=True)
class LocalResearchState:
    """Local player's owned & researchable techs, civics, and unlocked policies."""

    tech_turn: int | None = None
    owned_techs: tuple[str, ...] = ()
    available_techs: tuple[tuple[str, int, str, float], ...] = ()  # (name, turns, boost, score)
    civic_turn: int | None = None
    available_civics: tuple[tuple[str, int, float], ...] = ()  # (name, turns, score)
    unlocked_policies: tuple[tuple[str, float], ...] = ()  # (name, score)


@dataclass(frozen=True)
class LocalUnitOpsState:
    """Local player's active unit instances & live mid-turn operations from ``UnitOperations.log``."""

    latest_turn: int | None = None
    roster_counts: tuple[tuple[str, int], ...] = ()  # (unit_name, distinct_instance_count)
    recent_ops: tuple[tuple[int, str, int, str], ...] = ()  # (turn, unit_name, unit_id, op_name)


@dataclass
class LogTelemetrySnapshot:
    """Aggregated read-only snapshot from native Civ 6 logs."""

    logs_dir: Path
    available: bool
    latest_turn: int | None
    last_updated: datetime | None
    lobby: LobbyContext
    players: dict[int, PlayerIdentity]
    civ_to_pid: dict[str, int]
    local_player: PlayerIdentity | None
    local_player_ambiguous: bool
    human_players: list[PlayerIdentity]
    met_player_ids: set[int]
    team_ally_ids: set[int]
    stats_by_turn: dict[int, dict[str, PlayerStatRow]]
    scores_by_turn: dict[int, dict[int, PlayerScoreRow]]
    diplomacy_events: list[DiplomacyEvent]
    deals: list[DealEvent]
    combats: list[CombatEvent]
    city_builds: list[CityBuildRow]
    trade_routes: list[TradeRouteEvent]
    boosts: list[BoostEvent]
    great_people: list[GreatPersonEvent]
    governors: list[GovernorEvent]
    world_congress: list[WorldCongressEvent]
    available_turns: tuple[int, ...] = ()
    as_of_turn: int | None = None
    envoys: list[EnvoyEvent] = field(default_factory=list)
    religion_events: list[ReligionEvent] = field(default_factory=list)
    era_events: list[EraCommemorationRow] = field(default_factory=list)
    war_weariness: dict[tuple[int, int], int] = field(default_factory=dict)
    local_research: LocalResearchState | None = None
    local_units: LocalUnitOpsState | None = None


def _safe_int(val: str, default: int = 0) -> int:
    try:
        return int(float(val.strip()))
    except (ValueError, AttributeError):
        return default


def _safe_float(val: str, default: float = 0.0) -> float:
    try:
        return float(val.strip())
    except (ValueError, AttributeError):
        return default


def _clean_civ(civ_type: str) -> str:
    s = civ_type.strip()
    if s.startswith("CIVILIZATION_"):
        s = s[len("CIVILIZATION_") :]
    return s.replace("_", " ").title()


def _clean_city(city_key: str) -> str:
    s = city_key.strip()
    if s.startswith("LOC_CITY_NAME_"):
        s = s[len("LOC_CITY_NAME_") :]
    return s.replace("_", " ").title()


def _clean_item(raw: str) -> str:
    s = raw.strip()
    for prefix in (
        "UNIT_",
        "BUILDING_",
        "DISTRICT_",
        "PROJECT_",
        "TECH_",
        "CIVIC_",
        "POLICY_",
        "COMMEMORATION_",
        "BELIEF_",
        "LOC_MOMENT_",
        "GREAT_PERSON_INDIVIDUAL_",
        "GREAT_PERSON_CLASS_",
        "LOC_GOVERNOR_",
        "WC_RES_",
        "WC_EMERGENCY_",
        "ERA_",
    ):
        if s.startswith(prefix):
            s = s[len(prefix) :]
            break
    if s.endswith("_NAME"):
        s = s[: -len("_NAME")]
    return s.replace("_", " ").title()


def _read_csv_rows(path: Path) -> list[list[str]]:
    if not path.exists():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    rows: list[list[str]] = []
    for row in csv.reader(text.splitlines()):
        if row:
            rows.append([c.strip() for c in row])
    return rows


def parse_lobby_context(logs_dir: Path) -> LobbyContext:
    """Infer multiplayer/singleplayer role and player slot configs from native logs."""
    lua_log = logs_dir / "Lua.log"
    net_log = logs_dir / "net_connection_debug.log"
    cfg_log = logs_dir / "GameCoreAppConfig.log"

    lobby_mode: str | None = None
    saw_joining = False
    saw_host_setup = False
    lua_mtime: datetime | None = None

    if lua_log.exists():
        try:
            lua_mtime = datetime.fromtimestamp(lua_log.stat().st_mtime)
            for line in lua_log.read_text(encoding="utf-8", errors="ignore").splitlines():
                if "OnChangeMPLobbyMode:" in line:
                    lobby_mode = line.split("OnChangeMPLobbyMode:", 1)[1].strip()
                elif "JoiningRoom:" in line:
                    saw_joining = True
                elif "HostGame: Building Game Setup" in line:
                    saw_host_setup = True
        except OSError:
            pass

    has_net_log = False
    last_net_event: str | None = None
    net_saw_join_attempt = False
    if net_log.exists():
        try:
            st = net_log.stat()
            has_net_log = st.st_size > 0
            lines = net_log.read_text(encoding="utf-8", errors="ignore").splitlines()
            for line in lines:
                if "Attempting to join multiplayer game" in line:
                    net_saw_join_attempt = True
            if lines:
                last_net_event = lines[-1].strip()
        except OSError:
            pass

    players_cfg: dict[int, dict[str, Any]] = {}
    if cfg_log.exists():
        try:
            json_lines = [
                ln
                for ln in cfg_log.read_text(encoding="utf-8", errors="ignore").splitlines()
                if ln.startswith("{")
            ]
            if json_lines:
                blob = json.loads(json_lines[-1])
                for k, v in blob.items():
                    if not k.startswith("PLAYER_") or not isinstance(v, dict):
                        continue
                    val = v.get("value", {})
                    if not isinstance(val, dict):
                        continue
                    pid_obj = val.get("PLAYER_ID")
                    if not isinstance(pid_obj, dict) or not isinstance(pid_obj.get("value"), int):
                        continue
                    pid = pid_obj["value"]
                    entry: dict[str, Any] = {"player_id": pid}
                    for field_key, out_key in (
                        ("SLOT_STATUS", "slot_status"),
                        ("NICK_NAME", "nickname"),
                        ("NETWORK_NAME", "network_name"),
                        ("TEAM", "team"),
                        ("IS_ALIVE", "is_alive"),
                        ("CIVILIZATION_LEVEL_TYPE_NAME", "civ_level"),
                        ("LEADER_TYPE_NAME", "leader_type"),
                    ):
                        fobj = val.get(field_key)
                        if isinstance(fobj, dict) and "value" in fobj:
                            entry[out_key] = fobj["value"]
                    players_cfg[pid] = entry
        except (OSError, json.JSONDecodeError):
            pass

    human_count = sum(1 for p in players_cfg.values() if p.get("slot_status") == 3)
    is_mp = bool(lobby_mode or saw_joining or net_saw_join_attempt or human_count >= 2)
    if is_mp:
        if saw_joining or net_saw_join_attempt:
            role = "mp_client"
        elif saw_host_setup:
            role = "mp_host"
        else:
            role = "mp_client"
    elif players_cfg:
        role = "single_player"
    else:
        role = "unknown"

    return LobbyContext(
        role=role,
        is_multiplayer=is_mp,
        lobby_mode=lobby_mode,
        last_net_event=last_net_event,
        has_net_log=has_net_log,
        lua_log_mtime=lua_mtime,
        players_config=players_cfg,
    )


def read_player_stats(logs_dir: Path) -> tuple[dict[int, dict[str, PlayerStatRow]], dict[int, list[str]]]:
    """Parse ``Player_Stats.csv`` + ``Player_Stats_2.csv`` preserving per-turn row order."""
    p1 = logs_dir / "Player_Stats.csv"
    p2 = logs_dir / "Player_Stats_2.csv"

    # Parse Player_Stats_2 first keyed by (turn, civ)
    extras: dict[tuple[int, str], tuple[int, ...]] = {}
    rows2 = _read_csv_rows(p2)
    for row in rows2[1:]:
        if len(row) < 12 or not row[0].isdigit():
            continue
        turn = _safe_int(row[0], -1)
        civ = row[1]
        if turn < 0 or not civ:
            continue
        # Turn, Player, BY TYPE: Tiles, Buildings, Districts, Population, Outgoing Trade Routes,
        # TOURISM, Diplo Victory, BALANCE: Favor, LIFETIME: Favor, CO2 Per Turn
        extras[(turn, civ)] = (
            _safe_int(row[2]),
            _safe_int(row[3]),
            _safe_int(row[4]),
            _safe_int(row[5]),
            _safe_int(row[6]),
            _safe_int(row[7]),
            _safe_int(row[8]),
            _safe_int(row[9]),
            _safe_int(row[10]),
            _safe_int(row[11]),
        )

    by_turn: dict[int, dict[str, PlayerStatRow]] = {}
    order_by_turn: dict[int, list[str]] = {}
    rows1 = _read_csv_rows(p1)
    for row in rows1[1:]:
        if len(row) < 20 or not row[0].isdigit():
            continue
        turn = _safe_int(row[0], -1)
        civ = row[1]
        if turn < 0 or not civ:
            continue
        ext = extras.get((turn, civ))
        stat = PlayerStatRow(
            turn=turn,
            civ_type=civ,
            num_cities=_safe_int(row[2]),
            population=_safe_int(row[3]),
            techs=_safe_int(row[4]),
            civics=_safe_int(row[5]),
            land_units=_safe_int(row[6]),
            corps=_safe_int(row[7]),
            armies=_safe_int(row[8]),
            naval_units=_safe_int(row[9]),
            tiles_owned=_safe_int(row[10]),
            tiles_improved=_safe_int(row[11]),
            gold_balance=_safe_int(row[12]),
            faith_balance=_safe_int(row[13]),
            science_per_turn=_safe_int(row[14]),
            culture_per_turn=_safe_int(row[15]),
            gold_per_turn=_safe_int(row[16]),
            faith_per_turn=_safe_int(row[17]),
            production_per_turn=_safe_int(row[18]),
            food_per_turn=_safe_int(row[19]),
            yields_from_tiles=ext[0] if ext else None,
            yields_from_buildings=ext[1] if ext else None,
            yields_from_districts=ext[2] if ext else None,
            yields_from_population=ext[3] if ext else None,
            yields_from_trade_routes=ext[4] if ext else None,
            tourism=ext[5] if ext else None,
            diplo_victory=ext[6] if ext else None,
            favor_balance=ext[7] if ext else None,
            favor_lifetime=ext[8] if ext else None,
            co2_per_turn=ext[9] if ext else None,
        )
        by_turn.setdefault(turn, {})[civ] = stat
        order_by_turn.setdefault(turn, []).append(civ)

    return by_turn, order_by_turn


def read_player_scores(logs_dir: Path) -> tuple[dict[int, dict[int, PlayerScoreRow]], dict[int, list[int]]]:
    """Parse ``Game_PlayerScores.csv`` preserving per-turn player ID order."""
    rows = _read_csv_rows(logs_dir / "Game_PlayerScores.csv")
    by_turn: dict[int, dict[int, PlayerScoreRow]] = {}
    order_by_turn: dict[int, list[int]] = {}
    for row in rows[1:]:
        if len(row) < 16 or not row[0].isdigit():
            continue
        turn = _safe_int(row[0], -1)
        pid = _safe_int(row[1], -1)
        if turn < 0 or pid < 0:
            continue
        sc = PlayerScoreRow(
            turn=turn,
            player_id=pid,
            total=_safe_int(row[2]),
            civics=_safe_int(row[3]),
            empire=_safe_int(row[4]),
            great_people=_safe_int(row[5]),
            religion=_safe_int(row[6]),
            tech=_safe_int(row[7]),
            wonder=_safe_int(row[8]),
            trade=_safe_int(row[9]),
            era=_safe_int(row[15]),
        )
        by_turn.setdefault(turn, {})[pid] = sc
        order_by_turn.setdefault(turn, []).append(pid)
    return by_turn, order_by_turn


def reconstruct_players(
    lobby: LobbyContext,
    stats_order: dict[int, list[str]],
    scores_order: dict[int, list[int]],
) -> tuple[dict[int, PlayerIdentity], dict[str, int]]:
    """Reconstruct ``player_id <-> civ_type`` mapping by aligning Stats & Scores rows.

    Civ 6 flushes ``Player_Stats.csv`` and ``Game_PlayerScores.csv`` in lockstep
    at the end of each player's turn (with Barbarians ID 63 present only in Scores).
    """
    pid_to_civ: dict[int, str] = {}
    # Merge across matching turns (newest first) so a half-flushed current MP turn
    # never drops players who are still taking their turn and only exist in T-1!
    common_turns = sorted(set(stats_order) & set(scores_order), reverse=True)
    for t in common_turns:
        civs = stats_order[t]
        pids = [p for p in scores_order[t] if p != BARBARIAN_PLAYER_ID]
        if len(civs) == len(pids) and len(civs) > 0:
            for pid, civ in zip(pids, civs):
                pid_to_civ.setdefault(pid, civ)

    # Fallback: if no turn had exact count parity, align earliest common turns
    if not pid_to_civ:
        for t in sorted(set(stats_order) & set(scores_order)):
            civs = stats_order[t]
            pids = [p for p in scores_order[t] if p != BARBARIAN_PLAYER_ID]
            for pid, civ in zip(pids, civs):
                pid_to_civ.setdefault(pid, civ)

    players: dict[int, PlayerIdentity] = {}
    civ_to_pid: dict[str, int] = {}

    for pid, civ in sorted(pid_to_civ.items()):
        cfg = lobby.players_config.get(pid, {})
        slot_status = cfg.get("slot_status")
        civ_level = cfg.get("civ_level")
        is_free = pid == FREE_CITIES_PLAYER_ID or civ == "CIVILIZATION_FREE_CITIES"
        is_human = slot_status == 3
        is_full = civ_level == "CIVILIZATION_LEVEL_FULL_CIV"
        # City-states typically lack CIVILIZATION_LEVEL_FULL_CIV in AppConfig
        is_cs = (not is_free) and (not is_human) and (not is_full) and bool(lobby.players_config)
        nickname = cfg.get("nickname") or None
        team_val = cfg.get("team")
        team = team_val if isinstance(team_val, int) and team_val >= 0 else None
        is_alive = bool(cfg.get("is_alive", True))

        ident = PlayerIdentity(
            player_id=pid,
            civ_type=civ,
            display_civ=_clean_civ(civ),
            is_human=is_human,
            is_city_state=is_cs,
            is_free_cities=is_free,
            is_alive=is_alive,
            nickname=nickname,
            team=team,
        )
        players[pid] = ident
        civ_to_pid[civ] = pid

    return players, civ_to_pid


def read_diplomacy_summary(logs_dir: Path) -> list[DiplomacyEvent]:
    rows = _read_csv_rows(logs_dir / "DiplomacySummary.csv")
    events: list[DiplomacyEvent] = []
    for row in rows[1:]:
        if len(row) < 4 or not row[0].isdigit():
            continue
        events.append(
            DiplomacyEvent(
                turn=_safe_int(row[0]),
                initiator=row[1],
                recipient=row[2],
                action=row[3],
                details=row[4] if len(row) > 4 else "",
            )
        )
    return events


def compute_met_players(
    events: list[DiplomacyEvent],
    local_pid: int | None,
    team_allies: set[int],
) -> set[int]:
    """Infer all player IDs met by ``local_pid`` from ``DiplomacySummary.csv``."""
    met: set[int] = set(team_allies)
    if local_pid is None:
        return met
    met.add(local_pid)
    me_s = str(local_pid)
    for ev in events:
        if ev.initiator == me_s and ev.recipient.isdigit():
            met.add(int(ev.recipient))
        elif ev.recipient == me_s and ev.initiator.isdigit():
            met.add(int(ev.initiator))
    met.discard(BARBARIAN_PLAYER_ID)
    return met


_DEAL_HEADER_RE = re.compile(
    r"Turn\s+(\d+),\s+(Enacting|Removing expired)\s+Deal\s+(?:Items from\s+)?id\s+(\d+)\s+for player\s+(\d+)\s+and\s+(\d+)"
)


def read_diplomacy_deals(logs_dir: Path) -> list[DealEvent]:
    path = logs_dir / "DiplomacyDeals.log"
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []

    deals: list[DealEvent] = []
    cur_header: tuple[int, int, str, int, int] | None = None
    cur_items: list[str] = []

    def _flush() -> None:
        nonlocal cur_header, cur_items
        if cur_header is not None:
            turn, deal_id, action, pa, pb = cur_header
            deals.append(DealEvent(turn, deal_id, action, pa, pb, tuple(cur_items)))
            cur_header = None
            cur_items = []

    for line in lines:
        m = _DEAL_HEADER_RE.search(line)
        if m:
            _flush()
            action = "Enacting" if m.group(2).startswith("Enacting") else "Expired"
            cur_header = (
                int(m.group(1)),
                int(m.group(3)),
                action,
                int(m.group(4)),
                int(m.group(5)),
            )
        elif cur_header is not None and "Deal Item" in line:
            cur_items.append(line.lstrip(", ").strip())
    _flush()
    return deals


def read_combat_log(logs_dir: Path) -> list[CombatEvent]:
    rows = _read_csv_rows(logs_dir / "CombatLog.csv")
    events: list[CombatEvent] = []
    for row in rows[1:]:
        if len(row) < 13 or not row[0].isdigit():
            continue
        events.append(
            CombatEvent(
                turn=_safe_int(row[0]),
                attacker_pid=_safe_int(row[1], -1),
                defender_pid=_safe_int(row[2], -1),
                attacker_unit=_clean_item(row[5]),
                defender_unit=_clean_item(row[6]),
                attacker_str=_safe_int(row[7]),
                defender_str=_safe_int(row[8]),
                attacker_dmg=_safe_int(row[11]),
                defender_dmg=_safe_int(row[12]),
            )
        )
    return events


def read_city_builds(logs_dir: Path) -> list[CityBuildRow]:
    rows = _read_csv_rows(logs_dir / "City_BuildQueue.csv")
    builds: list[CityBuildRow] = []
    for row in rows[1:]:
        if len(row) < 7 or not row[0].isdigit():
            continue
        builds.append(
            CityBuildRow(
                turn=_safe_int(row[0]),
                city_key=row[1],
                city_name=_clean_city(row[1]),
                production_added=_safe_float(row[2]),
                current_item=_clean_item(row[3]),
                current_production=_safe_float(row[4]),
                production_needed=_safe_float(row[5]),
                overflow=_safe_float(row[6]),
            )
        )
    return builds


def read_trade_routes(logs_dir: Path) -> list[TradeRouteEvent]:
    rows = _read_csv_rows(logs_dir / "Game_TradeManager.csv")
    routes: list[TradeRouteEvent] = []
    for row in rows[1:]:
        if len(row) < 6 or not row[0].isdigit():
            continue
        origin_y: list[float] = []
        dest_y: list[float] = []
        if "Origin Yields" in row:
            oi = row.index("Origin Yields")
            origin_y = [_safe_float(x) for x in row[oi + 1 : oi + 7]]
        if "Destination Yields" in row:
            di = row.index("Destination Yields")
            dest_y = [_safe_float(x) for x in row[di + 1 : di + 7]]
        routes.append(
            TradeRouteEvent(
                turn=_safe_int(row[0]),
                event=row[1],
                origin_city=_clean_city(row[2]),
                dest_city=_clean_city(row[3]),
                origin_yields=tuple(origin_y),
                dest_yields=tuple(dest_y),
            )
        )
    return routes


def read_boosts(logs_dir: Path) -> list[BoostEvent]:
    rows = _read_csv_rows(logs_dir / "Game_Boosts.csv")
    boosts: list[BoostEvent] = []
    for row in rows[1:]:
        if len(row) < 4 or not row[0].isdigit():
            continue
        boosts.append(
            BoostEvent(
                turn=_safe_int(row[0]),
                player_id=_safe_int(row[1], -1),
                boosted_item=_clean_item(row[2]),
                progress=row[3],
            )
        )
    return boosts


def read_great_people(logs_dir: Path) -> list[GreatPersonEvent]:
    rows = _read_csv_rows(logs_dir / "Game_GreatPeople.csv")
    events: list[GreatPersonEvent] = []
    for row in rows[1:]:
        if len(row) < 6 or not row[0].isdigit():
            continue
        rec_pid = _safe_int(row[6], -1) if len(row) > 6 else -1
        events.append(
            GreatPersonEvent(
                turn=_safe_int(row[0]),
                event=row[1],
                individual=_clean_item(row[2]),
                gp_class=_clean_item(row[3]),
                era=_clean_item(row[4]),
                cost_or_extra=row[5],
                recipient_pid=rec_pid if rec_pid >= 0 else None,
            )
        )
    return events


def read_governors(logs_dir: Path) -> list[GovernorEvent]:
    rows = _read_csv_rows(logs_dir / "Governors.csv")
    events: list[GovernorEvent] = []
    for row in rows[1:]:
        if len(row) < 5 or not row[0].isdigit():
            continue
        events.append(
            GovernorEvent(
                turn=_safe_int(row[0]),
                event_type=row[1],
                governor_name=_clean_item(row[2]),
                owner_civ=row[3],
                city_key=row[4],
                city_name=_clean_city(row[4]) if row[4] != "NO CITY" else "Unassigned",
            )
        )
    return events


def read_world_congress(logs_dir: Path) -> list[WorldCongressEvent]:
    rows = _read_csv_rows(logs_dir / "World_Congress.csv")
    events: list[WorldCongressEvent] = []
    for row in rows[1:]:
        if len(row) < 3 or not row[0].isdigit():
            continue
        pid = _safe_int(row[3], -1) if len(row) > 3 and row[3].isdigit() else None
        events.append(
            WorldCongressEvent(
                turn=_safe_int(row[0]),
                event_type=row[1],
                action=_clean_item(row[2]),
                player_id=pid,
                target=row[4] if len(row) > 4 else "",
            )
        )
    return events


def read_envoys(logs_dir: Path) -> list[EnvoyEvent]:
    rows = _read_csv_rows(logs_dir / "Game_Influence.csv")
    events: list[EnvoyEvent] = []
    for row in rows[1:]:
        if len(row) < 5 or not row[0].isdigit():
            continue
        events.append(
            EnvoyEvent(
                turn=_safe_int(row[0]),
                event=row[1].strip(),
                origin_pid=_safe_int(row[2], -1),
                dest_pid=_safe_int(row[3], -1),
                total_tokens=_safe_int(row[4], 0),
            )
        )
    return events


def read_religion_events(logs_dir: Path) -> list[ReligionEvent]:
    rows = _read_csv_rows(logs_dir / "Game_Religion.csv")
    events: list[ReligionEvent] = []
    for row in rows[1:]:
        if len(row) < 5 or not row[0].isdigit():
            continue
        ckey = row[4].strip()
        events.append(
            ReligionEvent(
                turn=_safe_int(row[0]),
                player_id=_safe_int(row[1], -1),
                action=row[2].strip(),
                belief=_clean_item(row[3]) if row[3].strip() not in ("N/A", "") else "",
                city_key=ckey,
                city_name=_clean_city(ckey) if ckey not in ("N/A", "") else "",
            )
        )
    return events


def read_dynamic_empires(logs_dir: Path) -> list[EraCommemorationRow]:
    rows = _read_csv_rows(logs_dir / "DynamicEmpires.csv")
    events: list[EraCommemorationRow] = []
    for row in rows[1:]:
        if len(row) < 4 or not row[0].isdigit():
            continue
        era_s = _clean_item(row[1].replace("LOC_ERA_", "").replace("_NAME", ""))
        civ_s = row[2].replace("LOC_CIVILIZATION_", "").replace("_DESCRIPTION", "").replace("_", " ").title()
        det_s = _clean_item(row[3])
        ext_s = row[4].strip() if len(row) > 4 else ""
        events.append(
            EraCommemorationRow(
                turn=_safe_int(row[0]),
                era=era_s,
                civ_desc=civ_s,
                detail=det_s,
                extra=ext_s,
            )
        )
    return events


def read_war_weariness(logs_dir: Path) -> dict[tuple[int, int], int]:
    rows = _read_csv_rows(logs_dir / "Player_WarWeariness.csv")
    totals: dict[tuple[int, int], int] = {}
    for row in rows[1:]:
        if len(row) < 4 or not row[0].lstrip("-").isdigit():
            continue
        pa = _safe_int(row[0], -1)
        pb = _safe_int(row[1], -1)
        val = _safe_int(row[3], 0)
        if pa >= 0 and pb >= 0:
            if val <= 0:
                totals.pop((pa, pb), None)
            else:
                totals[(pa, pb)] = val
    return totals


def read_local_research_state(
    logs_dir: Path,
    local_pid: int | None,
    cutoff_turn: int | None = None,
) -> LocalResearchState | None:
    """Fast player-filtered reader for ``AI_Research.csv`` and ``AI_GovtPolicies.csv``."""
    if local_pid is None or local_pid < 0:
        return None
    pid_token = f", {local_pid},"

    # 1. AI_Research.csv (owned techs & researchable next techs with exact turns & boost)
    tech_turn: int | None = None
    tech_rows_by_turn: dict[int, list[tuple[str, str, int, float]]] = {}
    r_path = logs_dir / "AI_Research.csv"
    if r_path.exists():
        try:
            with r_path.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if pid_token not in line:
                        continue
                    parts = [p.strip() for p in line.split(",")]
                    if len(parts) < 7 or not parts[0].isdigit() or _safe_int(parts[1], -1) != local_pid:
                        continue
                    t = int(parts[0])
                    if cutoff_turn is not None and t > cutoff_turn:
                        continue
                    tech_name = _clean_item(parts[3])
                    score = _safe_float(parts[4])
                    boost = parts[5]
                    turns_left = _safe_int(parts[6], -1)
                    tech_rows_by_turn.setdefault(t, []).append((tech_name, boost, turns_left, score))
        except OSError:
            pass

    owned_techs: list[str] = []
    avail_techs: list[tuple[str, int, str, float]] = []
    if tech_rows_by_turn:
        tech_turn = max(tech_rows_by_turn)
        seen_owned: set[str] = set()
        seen_avail: dict[str, tuple[str, int, str, float]] = {}
        for t_name, boost, t_left, sc in tech_rows_by_turn[tech_turn]:
            if boost == "OWNED" or t_left < 0:
                if t_name not in seen_owned:
                    seen_owned.add(t_name)
                    owned_techs.append(t_name)
            elif t_left >= 1:
                seen_avail[t_name] = (t_name, t_left, boost, sc)
        avail_techs = sorted(seen_avail.values(), key=lambda x: (x[1], -x[3]))

    # 2. AI_GovtPolicies.csv (available civics with turns & unlocked policy cards)
    civic_turn: int | None = None
    civic_by_turn: dict[int, list[tuple[str, int, float]]] = {}
    policy_by_turn: dict[int, list[tuple[str, float]]] = {}
    g_path = logs_dir / "AI_GovtPolicies.csv"
    if g_path.exists():
        try:
            with g_path.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if pid_token not in line:
                        continue
                    parts = [p.strip() for p in line.split(",")]
                    if len(parts) < 5 or not parts[0].isdigit() or _safe_int(parts[1], -1) != local_pid:
                        continue
                    t = int(parts[0])
                    if cutoff_turn is not None and t > cutoff_turn:
                        continue
                    act = parts[2]
                    item_name = _clean_item(parts[3])
                    score = _safe_float(parts[4])
                    if act == "Civic" and len(parts) >= 6:
                        t_left = _safe_int(parts[5], -1)
                        if t_left >= 1:
                            civic_by_turn.setdefault(t, []).append((item_name, t_left, score))
                    elif act == "Policies":
                        policy_by_turn.setdefault(t, []).append((item_name, score))
        except OSError:
            pass

    avail_civics: list[tuple[str, int, float]] = []
    unlocked_policies: list[tuple[str, float]] = []
    all_c_turns = set(civic_by_turn) | set(policy_by_turn)
    if all_c_turns:
        civic_turn = max(all_c_turns)
        c_dedup = {c[0]: c for c in civic_by_turn.get(civic_turn, [])}
        avail_civics = sorted(c_dedup.values(), key=lambda x: (x[1], -x[2]))
        p_dedup = {p[0]: p for p in policy_by_turn.get(civic_turn, [])}
        unlocked_policies = sorted(p_dedup.values(), key=lambda x: -x[1])

    if not (owned_techs or avail_techs or avail_civics or unlocked_policies):
        return None
    return LocalResearchState(
        tech_turn=tech_turn,
        owned_techs=tuple(owned_techs),
        available_techs=tuple(avail_techs),
        civic_turn=civic_turn,
        available_civics=tuple(avail_civics),
        unlocked_policies=tuple(unlocked_policies),
    )


_UNIT_OP_RE = re.compile(
    r"^\s*(\d+),\s*Adding,\s*(\d+),\s*([A-Z0-9_]+)\s*\((\d+)\),\s*([A-Z0-9_]+)"
)


def read_local_unit_operations(
    logs_dir: Path,
    local_pid: int | None,
    cutoff_turn: int | None = None,
    recent_window: int = 5,
) -> LocalUnitOpsState | None:
    """Extract active unit roster & live mid-turn unit commands from ``UnitOperations.log``."""
    if local_pid is None or local_pid < 0:
        return None
    u_path = logs_dir / "UnitOperations.log"
    if not u_path.exists():
        return None

    pid_marker = f", Adding, {local_pid},"
    ops: list[tuple[int, str, int, str]] = []
    try:
        with u_path.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if pid_marker not in line:
                    continue
                m = _UNIT_OP_RE.match(line)
                if not m:
                    continue
                t = int(m.group(1))
                pid = int(m.group(2))
                if pid != local_pid:
                    continue
                if cutoff_turn is not None and t > cutoff_turn:
                    continue
                utype = _clean_item(m.group(3))
                uid = int(m.group(4))
                op_name = m.group(5).replace("UNITOPERATION_", "").replace("_", " ").title()
                ops.append((t, utype, uid, op_name))
    except OSError:
        return None

    if not ops:
        return None

    max_t = max(o[0] for o in ops)
    min_roster_t = max(1, max_t - max(1, recent_window))
    # Active distinct unit instances seen in [min_roster_t..max_t]
    unit_id_to_type: dict[int, str] = {}
    for t, utype, uid, _ in ops:
        if t >= min_roster_t:
            unit_id_to_type[uid] = utype

    counts: dict[str, int] = {}
    for utype in unit_id_to_type.values():
        counts[utype] = counts.get(utype, 0) + 1
    roster = tuple(sorted(counts.items(), key=lambda x: (-x[1], x[0])))

    latest_ops = tuple(o for o in ops if o[0] >= max(1, max_t - 1))[-30:]
    return LocalUnitOpsState(
        latest_turn=max_t,
        roster_counts=roster,
        recent_ops=latest_ops,
    )


def resolve_local_player(
    players: dict[int, PlayerIdentity],
    *,
    player_hint: str | None = None,
    observer_player_id: int | None = None,
    tuner_player_id: int | None = None,
    save_header_civ: str | None = None,
) -> tuple[PlayerIdentity | None, bool]:
    """Identify which player slot represents the local user.

    Returns ``(identity, is_ambiguous)``. ``is_ambiguous`` is True when there
    are multiple human players and no explicit hint/tuner/observer ID broke the
    tie, so the advisor can remind the user to pass ``player="..."`` or set
    ``CIV_MCP_LOCAL_PLAYER``.
    """
    if not players:
        return None, False

    hint = (player_hint or local_player_hint() or "").strip()
    if hint:
        if hint.isdigit() and int(hint) in players:
            return players[int(hint)], False
        low = hint.lower()
        for ident in players.values():
            if ident.nickname and low in ident.nickname.lower():
                return ident, False
        for ident in players.values():
            if low in ident.civ_type.lower() or low in ident.display_civ.lower():
                return ident, False

    if tuner_player_id is not None and tuner_player_id in players:
        return players[tuner_player_id], False

    if observer_player_id is not None and observer_player_id in players:
        return players[observer_player_id], False

    humans = [p for p in players.values() if p.is_human]
    if len(humans) == 1:
        return humans[0], False

    if len(humans) > 1:
        if save_header_civ:
            matching_humans = [h for h in humans if h.civ_type == save_header_civ]
            if len(matching_humans) == 1:
                # Save actor header uniquely identifies the local saving player!
                return matching_humans[0], False
            if matching_humans:
                return matching_humans[0], True
        return humans[0], True

    # Fallback: Player 0
    if 0 in players:
        return players[0], False
    return next(iter(players.values())), False


def read_log_telemetry(
    logs_dir: Path | None = None,
    *,
    player_hint: str | None = None,
    observer_player_id: int | None = None,
    tuner_player_id: int | None = None,
    save_header_civ: str | None = None,
    as_of_turn: int | None = None,
) -> LogTelemetrySnapshot:
    """Read and correlate all native Civ 6 turn logs into a single snapshot.

    When ``as_of_turn`` is provided (e.g. ``as_of_turn=35``), every table—
    including fair-play met-civilization discovery—is filtered to ``turn <= as_of_turn``
    for spoiler-free turn time-travel.
    """
    ldir = logs_dir or get_logs_dir()
    if not ldir.exists():
        return LogTelemetrySnapshot(
            logs_dir=ldir,
            available=False,
            latest_turn=None,
            last_updated=None,
            lobby=LobbyContext(role="unknown", is_multiplayer=False),
            players={},
            civ_to_pid={},
            local_player=None,
            local_player_ambiguous=False,
            human_players=[],
            met_player_ids=set(),
            team_ally_ids=set(),
            stats_by_turn={},
            scores_by_turn={},
            diplomacy_events=[],
            deals=[],
            combats=[],
            city_builds=[],
            trade_routes=[],
            boosts=[],
            great_people=[],
            governors=[],
            world_congress=[],
            available_turns=(),
            as_of_turn=as_of_turn,
        )

    lobby = parse_lobby_context(ldir)
    stats_by_turn, stats_order = read_player_stats(ldir)
    scores_by_turn, scores_order = read_player_scores(ldir)
    players, civ_to_pid = reconstruct_players(lobby, stats_order, scores_order)
    all_turns = tuple(sorted(set(stats_by_turn) | set(scores_by_turn)))

    # Time-travel cutoff: filter every turn-stamped table to turn <= as_of_turn
    cutoff = as_of_turn if (as_of_turn is not None and as_of_turn >= 1) else None
    if cutoff is not None:
        stats_by_turn = {t: v for t, v in stats_by_turn.items() if t <= cutoff}
        scores_by_turn = {t: v for t, v in scores_by_turn.items() if t <= cutoff}

    local_player, ambiguous = resolve_local_player(
        players,
        player_hint=player_hint,
        observer_player_id=observer_player_id,
        tuner_player_id=tuner_player_id,
        save_header_civ=save_header_civ,
    )
    humans = [p for p in players.values() if p.is_human]

    team_allies: set[int] = set()
    if local_player and local_player.team is not None:
        for pid, ident in players.items():
            if pid != local_player.player_id and ident.team == local_player.team:
                team_allies.add(pid)

    diplomacy_events = read_diplomacy_summary(ldir)
    deals = read_diplomacy_deals(ldir)
    combats = read_combat_log(ldir)
    city_builds = read_city_builds(ldir)
    trade_routes = read_trade_routes(ldir)
    boosts = read_boosts(ldir)
    great_people = read_great_people(ldir)
    governors = read_governors(ldir)
    world_congress = read_world_congress(ldir)
    envoys = read_envoys(ldir)
    religion_events = read_religion_events(ldir)
    era_events = read_dynamic_empires(ldir)
    war_weariness = {} if cutoff is not None else read_war_weariness(ldir)

    if cutoff is not None:
        diplomacy_events = [e for e in diplomacy_events if e.turn <= cutoff]
        deals = [d for d in deals if d.turn <= cutoff]
        combats = [c for c in combats if c.turn <= cutoff]
        city_builds = [b for b in city_builds if b.turn <= cutoff]
        trade_routes = [r for r in trade_routes if r.turn <= cutoff]
        boosts = [b for b in boosts if b.turn <= cutoff]
        great_people = [g for g in great_people if g.turn <= cutoff]
        governors = [g for g in governors if g.turn <= cutoff]
        world_congress = [w for w in world_congress if w.turn <= cutoff]
        envoys = [e for e in envoys if e.turn <= cutoff]
        religion_events = [r for r in religion_events if r.turn <= cutoff]
        era_events = [e for e in era_events if e.turn <= cutoff]

    local_pid = local_player.player_id if local_player else None
    local_research = read_local_research_state(ldir, local_pid, cutoff)
    local_units = read_local_unit_operations(ldir, local_pid, cutoff)

    met_ids = compute_met_players(
        diplomacy_events,
        local_player.player_id if local_player else None,
        team_allies,
    )

    latest_turn: int | None = None
    if stats_by_turn:
        latest_turn = max(stats_by_turn)
    elif scores_by_turn:
        latest_turn = max(scores_by_turn)

    last_updated: datetime | None = None
    for candidate in ("Player_Stats.csv", "Game_PlayerScores.csv", "Lua.log"):
        p = ldir / candidate
        if p.exists():
            mt = datetime.fromtimestamp(p.stat().st_mtime)
            if last_updated is None or mt > last_updated:
                last_updated = mt

    return LogTelemetrySnapshot(
        logs_dir=ldir,
        available=bool(stats_by_turn or scores_by_turn),
        latest_turn=latest_turn,
        last_updated=last_updated,
        lobby=lobby,
        players=players,
        civ_to_pid=civ_to_pid,
        local_player=local_player,
        local_player_ambiguous=ambiguous,
        human_players=humans,
        met_player_ids=met_ids,
        team_ally_ids=team_allies,
        stats_by_turn=stats_by_turn,
        scores_by_turn=scores_by_turn,
        diplomacy_events=diplomacy_events,
        deals=deals,
        combats=combats,
        city_builds=city_builds,
        trade_routes=trade_routes,
        boosts=boosts,
        great_people=great_people,
        governors=governors,
        world_congress=world_congress,
        available_turns=all_turns,
        as_of_turn=cutoff,
        envoys=envoys,
        religion_events=religion_events,
        era_events=era_events,
        war_weariness=war_weariness,
        local_research=local_research,
        local_units=local_units,
    )


@dataclass(frozen=True)
class TurnSyncStatus:
    """Multiplayer turn-flush synchronization state inferred from ``Player_Stats.csv``."""

    latest_logged_turn: int | None
    local_latest_turn: int | None
    is_half_flushed: bool
    humans_finished_latest: tuple[PlayerIdentity, ...]
    humans_waiting_latest: tuple[PlayerIdentity, ...]
    local_waiting_on_humans: tuple[PlayerIdentity, ...]
    local_still_acting: bool
    summary: str


def latest_stat_for_civ(
    snap: LogTelemetrySnapshot, civ_type: str
) -> PlayerStatRow | None:
    """Return the most recent flushed ``PlayerStatRow`` for ``civ_type`` across turns.

    In simultaneous multiplayer, Civ 6 writes a player's row for Turn T only
    when that player finishes Turn T; falling back to T-1 prevents dropping
    players whose turn is still in progress.
    """
    for t in sorted(snap.stats_by_turn, reverse=True):
        row = snap.stats_by_turn[t].get(civ_type)
        if row is not None:
            return row
    return None


def latest_score_for_pid(
    snap: LogTelemetrySnapshot, pid: int
) -> PlayerScoreRow | None:
    """Return the most recent flushed ``PlayerScoreRow`` for ``pid`` across turns."""
    for t in sorted(snap.scores_by_turn, reverse=True):
        row = snap.scores_by_turn[t].get(pid)
        if row is not None:
            return row
    return None


def compute_turn_sync_status(snap: LogTelemetrySnapshot) -> TurnSyncStatus:
    """Detect half-flushed multiplayer turns and which human players are still acting."""
    latest = snap.latest_turn
    local = snap.local_player
    if not snap.available or latest is None:
        return TurnSyncStatus(
            latest_logged_turn=None,
            local_latest_turn=None,
            is_half_flushed=False,
            humans_finished_latest=(),
            humans_waiting_latest=(),
            local_waiting_on_humans=(),
            local_still_acting=False,
            summary="No turn logs yet.",
        )

    latest_stats = snap.stats_by_turn.get(latest, {})
    alive_humans = [p for p in snap.human_players if p.is_alive]
    finished = tuple(p for p in alive_humans if p.civ_type in latest_stats)
    waiting = tuple(p for p in alive_humans if p.civ_type not in latest_stats)

    local_row = latest_stat_for_civ(snap, local.civ_type) if local else None
    local_turn = local_row.turn if local_row else None

    alive_majors = [
        p
        for p in snap.players.values()
        if p.is_alive and not p.is_city_state and not p.is_free_cities
    ]
    missing_majors = [p for p in alive_majors if p.civ_type not in latest_stats]
    is_half_flushed = bool(missing_majors and latest_stats)

    local_still_acting = bool(
        local is not None and local_turn is not None and local_turn < latest
    )
    waiting_others = tuple(
        p
        for p in waiting
        if local is None or p.player_id != local.player_id
    )
    local_waiting_on = (
        waiting_others
        if (local is not None and local_turn == latest and waiting_others)
        else ()
    )

    if local_waiting_on:
        names = ", ".join(p.label for p in local_waiting_on)
        summary = (
            f"You finished T{latest}; waiting on human player(s) to end T{latest}: {names}"
        )
    elif local_still_acting:
        done_names = ", ".join(p.label for p in finished) if finished else "AI civs"
        summary = (
            f"Mid-turn T{latest} in progress (your latest flushed stats are from T{local_turn}; "
            f"already ended T{latest}: {done_names})"
        )
    elif is_half_flushed and waiting:
        names = ", ".join(p.label for p in waiting)
        summary = f"Half-flushed T{latest}; still acting: {names}"
    else:
        summary = f"Synced at T{latest}"

    return TurnSyncStatus(
        latest_logged_turn=latest,
        local_latest_turn=local_turn,
        is_half_flushed=is_half_flushed,
        humans_finished_latest=finished,
        humans_waiting_latest=waiting,
        local_waiting_on_humans=local_waiting_on,
        local_still_acting=local_still_acting,
        summary=summary,
    )


def _normalize_scope(scope: str | None) -> str:
    if scope is None:
        return default_log_scope()
    s = scope.strip().lower()
    return s if s in VALID_LOG_SCOPES else default_log_scope()


def _player_label(snap: LogTelemetrySnapshot, pid: int) -> str:
    if pid == BARBARIAN_PLAYER_ID:
        return "Barbarians"
    if pid in snap.players:
        return snap.players[pid].label
    return f"Player {pid}"


def known_local_cities(
    snap: LogTelemetrySnapshot,
    extra_city_names: set[str] | None = None,
) -> set[str]:
    """Collect city names confirmed to belong to the local player (for fair-play build filtering)."""
    owned: set[str] = set()
    if extra_city_names:
        owned.update(c.lower() for c in extra_city_names if c)
    if snap.local_player:
        for gv in snap.governors:
            if gv.owner_civ == snap.local_player.civ_type and gv.city_key != "NO CITY":
                owned.add(gv.city_name.lower())
        # Religion adoption events triggered on Player's own founding cities (e.g. Adopt Pantheon)
        for rv in snap.religion_events:
            if (
                rv.player_id == snap.local_player.player_id
                and rv.city_name
                and rv.action in ("Adopt Pantheon", "Found Religion")
            ):
                owned.add(rv.city_name.lower())
    return owned


def resolve_save_owned_cities_for_local(
    snap: LogTelemetrySnapshot,
    saves_dir: Path | None = None,
) -> tuple[set[str], dict[str, tuple[int, int]]]:
    """Cross-reference the latest matching ``.Civ6Save`` to unlock ALL local city names & coordinates."""
    from civ_mcp.sources.saves import (
        list_save_metadata,
        map_save_clusters_to_pids,
        parse_save_deep,
    )

    if not snap.available or snap.local_player is None:
        return set(), {}
    saves = list_save_metadata(saves_root=saves_dir, mode="all", limit=5)
    if not saves:
        return set(), {}

    # Pick a save whose turn aligns with our active log window (avoid mismatched older games)
    target_t = snap.latest_turn
    chosen = None
    for sv in saves:
        if sv.turn is not None and target_t is not None and abs(sv.turn - target_t) <= 3:
            chosen = sv
            break
    if chosen is None:
        return set(), {}

    try:
        deep = parse_save_deep(chosen.path, saves_dir)
    except OSError:
        return set(), {}

    anchors: dict[int, set[str]] = {}
    city_latest_owner: dict[str, int] = {}
    for gv in snap.governors:
        pid = snap.civ_to_pid.get(gv.owner_civ)
        if pid is not None and gv.city_key != "NO CITY":
            city_latest_owner[gv.city_name] = pid
    for cname, pid in city_latest_owner.items():
        anchors.setdefault(pid, set()).add(cname)
    for rv in snap.religion_events:
        if rv.city_name and rv.action in ("Adopt Pantheon", "Found Religion"):
            anchors.setdefault(rv.player_id, set()).add(rv.city_name)

    counts: dict[int, int] = {}
    cs_names: dict[int, str] = {}
    max_log_t = snap.latest_turn or 0
    for pid, p in snap.players.items():
        if p.is_city_state:
            cs_names[pid] = p.display_civ
        st = latest_stat_for_civ(snap, p.civ_type)
        if st is not None:
            counts[pid] = st.num_cities if st.turn >= max_log_t - 1 else 0

    ordered_pids = sorted(pid for pid, p in snap.players.items() if not p.is_free_cities)
    by_pid = map_save_clusters_to_pids(
        deep,
        anchor_cities_by_pid=anchors,
        expected_counts_by_pid=counts,
        known_pids_ordered=ordered_pids,
        civ_names_by_pid=cs_names,
    )
    my_records = by_pid.get(snap.local_player.player_id, ())
    names = {c.city_name.lower() for c in my_records}
    coords = {
        c.city_name.lower(): (c.x, c.y)
        for c in my_records
        if c.x is not None and c.y is not None
    }
    return names, coords


def format_log_telemetry(
    category: str = "stats",
    *,
    logs_dir: Path | None = None,
    match_id: str | None = None,
    turn: int | None = None,
    data_dir: Path | None = None,
    player: str | None = None,
    scope: str | None = None,
    recent_turns: int = 5,
    observer_player_id: int | None = None,
    tuner_player_id: int | None = None,
    save_header_civ: str | None = None,
    known_cities: set[str] | None = None,
) -> str:
    """Format a specific category of native Civ 6 log telemetry with fair-play scoping."""
    from civ_mcp.sources.matches import resolve_effective_context

    eff_logs, eff_match, eff_turn = resolve_effective_context(
        logs_dir=logs_dir, match_id=match_id, turn=turn, data_dir=data_dir
    )
    sc = _normalize_scope(scope)
    snap = read_log_telemetry(
        logs_dir=eff_logs,
        player_hint=player,
        observer_player_id=observer_player_id,
        tuner_player_id=tuner_player_id,
        save_header_civ=save_header_civ,
        as_of_turn=eff_turn,
    )
    if not snap.available or snap.latest_turn is None:
        return f"No Civ 6 turn logs available at {snap.logs_dir}."

    cat = category.strip().lower()
    cur_turn = snap.latest_turn
    local = snap.local_player
    local_pid = local.player_id if local else None
    match_tag = f" | Match: {eff_match}" if eff_match != "live" else ""
    tt_tag = (
        f" (as of T{eff_turn}; available T{snap.available_turns[0]}..T{snap.available_turns[-1]})"
        if (eff_turn is not None and snap.available_turns)
        else ""
    )
    header = (
        f"Civ 6 Native Log Telemetry | Category: {cat} | Turn {cur_turn}{tt_tag}{match_tag} | "
        f"Scope: {sc.upper()} | Focus: {local.label if local else 'Unknown'}"
    )
    turn = cur_turn
    if snap.local_player_ambiguous and len(snap.human_players) > 1:
        human_opts = ", ".join(p.label for p in snap.human_players)
        header += (
            f"\n[Note: Multiple human players detected ({human_opts}). "
            "Pass player='<nickname or civ>' or set CIV_MCP_LOCAL_PLAYER to pin your slot.]"
        )

    lines = [header, ""]
    sync = compute_turn_sync_status(snap)
    if sync.is_half_flushed:
        lines.append(f"[Turn Sync] {sync.summary}")
        lines.append("")

    if cat == "players":
        for pid, ident in sorted(snap.players.items()):
            if ident.is_free_cities:
                continue
            if sc == "self" and pid != local_pid:
                continue
            if sc == "fair" and pid not in snap.met_player_ids:
                continue
            role = "HUMAN" if ident.is_human else ("City-State" if ident.is_city_state else "AI")
            team_s = f" Team {ident.team}" if ident.team is not None else ""
            met_s = " [YOU]" if pid == local_pid else (" [ALLY]" if pid in snap.team_ally_ids else "")
            lines.append(f"  - P{pid}: {ident.display_civ} ({role}{team_s}){f' nick={ident.nickname}' if ident.nickname else ''}{met_s}")
        if sc == "fair":
            unmet_major = sum(
                1
                for pid, p in snap.players.items()
                if not p.is_city_state and not p.is_free_cities and pid not in snap.met_player_ids
            )
            if unmet_major:
                lines.append(f"  ({unmet_major} unmet major civ(s) hidden in fair-play mode)")
        return "\n".join(lines)

    if cat == "stats":
        for pid, ident in sorted(snap.players.items()):
            if ident.is_city_state or ident.is_free_cities:
                continue
            if sc == "self" and pid != local_pid:
                continue
            if sc == "fair" and pid not in snap.met_player_ids:
                continue
            st = latest_stat_for_civ(snap, ident.civ_type)
            if not st:
                continue
            score = latest_score_for_pid(snap, pid)
            score_s = f"Score {score.total}" if score else "Score ?"
            turn_tag = f" [T{st.turn}]" if st.turn != turn else ""
            if pid == local_pid or sc == "all":
                ext_s = ""
                if st.tourism is not None:
                    ext_s = (
                        f" | Tour {st.tourism} Favor {st.favor_balance} "
                        f"DVP {st.diplo_victory} TradeYield {st.yields_from_trade_routes}"
                    )
                lines.append(
                    f"  - {ident.label}{turn_tag}: {score_s} | Cities {st.num_cities} Pop {st.population} | "
                    f"Techs {st.techs} Civics {st.civics} | Units {st.land_units}L/{st.naval_units}N | "
                    f"Sci +{st.science_per_turn} Cul +{st.culture_per_turn} Gold {st.gold_balance} (+{st.gold_per_turn}/t) "
                    f"Faith {st.faith_balance} (+{st.faith_per_turn}/t) Prod +{st.production_per_turn} Food +{st.food_per_turn}{ext_s}"
                )
            else:
                # Fair-play HUD ribbon equivalent for met civs
                favor_s = f" Favor {st.favor_balance}" if st.favor_balance is not None else ""
                tour_s = f" Tour {st.tourism}" if st.tourism is not None else ""
                lines.append(
                    f"  - {ident.label}{turn_tag} [HUD Ribbon]: {score_s} | Techs {st.techs} Civics {st.civics} | "
                    f"Sci +{st.science_per_turn} Cul +{st.culture_per_turn} Gold {st.gold_balance} (+{st.gold_per_turn}/t) "
                    f"Faith {st.faith_balance} (+{st.faith_per_turn}/t){tour_s}{favor_s}"
                )
        return "\n".join(lines)

    if cat == "trends":
        if not local:
            return "\n".join(lines + ["Local player unknown."])
        turns = sorted(t for t in snap.stats_by_turn if local.civ_type in snap.stats_by_turn[t])
        window = turns[-max(2, recent_turns) :]
        for t in window:
            st = snap.stats_by_turn[t][local.civ_type]
            sc_row = snap.scores_by_turn.get(t, {}).get(local.player_id)
            score_s = f"Score {sc_row.total}" if sc_row else ""
            lines.append(
                f"  T{t:03d}: {score_s} | Cities {st.num_cities} Pop {st.population} | "
                f"Sci +{st.science_per_turn} Cul +{st.culture_per_turn} Gold {st.gold_balance}(+{st.gold_per_turn}) "
                f"Faith {st.faith_balance}(+{st.faith_per_turn}) Prod +{st.production_per_turn} Food +{st.food_per_turn} | "
                f"Units {st.land_units}L/{st.naval_units}N"
            )
        return "\n".join(lines)

    if cat == "scores":
        latest_scores = []
        for pid, ident in snap.players.items():
            if ident.is_city_state or ident.is_free_cities:
                continue
            if sc == "self" and pid != local_pid:
                continue
            if sc == "fair" and pid not in snap.met_player_ids:
                continue
            row = latest_score_for_pid(snap, pid)
            if row is not None:
                latest_scores.append((ident, row))
        latest_scores.sort(key=lambda pair: pair[1].total, reverse=True)
        for ident, r in latest_scores:
            turn_tag = f" [T{r.turn}]" if r.turn != turn else ""
            lines.append(
                f"  - {ident.label}{turn_tag}: Total {r.total} (Empire {r.empire}, Tech {r.tech}, Civics {r.civics}, "
                f"Era {r.era}, GP {r.great_people}, Wonder {r.wonder}, Rel {r.religion})"
            )
        return "\n".join(lines)

    if cat == "builds":
        min_turn = max(1, turn - max(1, recent_turns) + 1)
        save_cities: set[str] = set()
        save_coords: dict[str, tuple[int, int]] = {}
        if eff_match == "live" and logs_dir is None:
            save_cities, save_coords = resolve_save_owned_cities_for_local(snap)
        merged_known = set(known_cities or set()) | save_cities
        owned_cities = known_local_cities(snap, merged_known)
        latest_per_city: dict[str, CityBuildRow] = {}
        for b in snap.city_builds:
            if b.turn < min_turn:
                continue
            if sc != "all" and b.city_name.lower() not in owned_cities:
                continue
            latest_per_city[b.city_key] = b
        if not latest_per_city:
            if sc != "all":
                lines.append(
                    "No confirmed local-player cities matched in City_BuildQueue.csv under fair-play scope. "
                    "Press Ctrl+S / Quick Save in-game so inspect_save_file() can map all your cities from .Civ6Save, "
                    "or use capture_game_screen(region='unit_or_city_panel')."
                )
            else:
                lines.append("No recent build queue entries found.")
        else:
            for b in sorted(latest_per_city.values(), key=lambda x: x.city_name):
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
        return "\n".join(lines)

    if cat == "combat":
        min_turn = max(1, turn - max(1, recent_turns) + 1)
        matched = []
        for c in snap.combats:
            if c.turn < min_turn:
                continue
            if sc != "all" and local_pid is not None and local_pid not in (c.attacker_pid, c.defender_pid):
                if not (c.attacker_pid in snap.team_ally_ids or c.defender_pid in snap.team_ally_ids):
                    continue
            matched.append(c)
        if not matched:
            lines.append(f"No matching combat events in turns {min_turn}-{turn}.")
        else:
            for c in matched[-25:]:
                lines.append(
                    f"  - [T{c.turn}] {_player_label(snap, c.attacker_pid)} {c.attacker_unit} (CS {c.attacker_str}, took {c.attacker_dmg} dmg) "
                    f"-> {_player_label(snap, c.defender_pid)} {c.defender_unit} (CS {c.defender_str}, took {c.defender_dmg} dmg)"
                )
        return "\n".join(lines)

    if cat == "diplomacy":
        min_turn = max(1, turn - max(3, recent_turns * 2) + 1)
        matched = []
        for ev in snap.diplomacy_events:
            if ev.turn < min_turn:
                continue
            if sc != "all" and local_pid is not None:
                me_s = str(local_pid)
                ally_s = {str(a) for a in snap.team_ally_ids}
                if ev.initiator != me_s and ev.recipient != me_s and ev.initiator not in ally_s and ev.recipient not in ally_s:
                    continue
            matched.append(ev)
        if not matched:
            lines.append(f"No matching diplomacy events in turns {min_turn}-{turn}.")
        else:
            for ev in matched[-25:]:
                init_l = _player_label(snap, int(ev.initiator)) if ev.initiator.isdigit() else ev.initiator
                rec_l = _player_label(snap, int(ev.recipient)) if ev.recipient.isdigit() else ev.recipient
                det = f" ({ev.details})" if ev.details else ""
                lines.append(f"  - [T{ev.turn}] {init_l} -> {rec_l}: {ev.action}{det}")
        return "\n".join(lines)

    if cat == "deals":
        matched = []
        for d in snap.deals:
            if sc != "all" and local_pid is not None and local_pid not in (d.player_a, d.player_b):
                continue
            matched.append(d)
        if not matched:
            lines.append("No matching diplomacy deals found in DiplomacyDeals.log.")
        else:
            for d in matched[-15:]:
                lines.append(
                    f"  - [T{d.turn}] {d.action} Deal #{d.deal_id} ({_player_label(snap, d.player_a)} <-> {_player_label(snap, d.player_b)}):"
                )
                for item in d.items[:6]:
                    lines.append(f"      * {item}")
        return "\n".join(lines)

    if cat == "trade":
        min_turn = max(1, turn - max(5, recent_turns * 3) + 1)
        owned_cities = known_local_cities(snap, known_cities)
        matched = [
            r
            for r in snap.trade_routes
            if r.turn >= min_turn
            and (sc == "all" or not owned_cities or r.origin_city.lower() in owned_cities or r.dest_city.lower() in owned_cities)
        ]
        if not matched:
            lines.append("No recent trade route events matched.")
        else:
            for r in matched[-20:]:
                oy = f" yields={list(r.origin_yields)}" if r.origin_yields else ""
                lines.append(f"  - [T{r.turn}] {r.event}: {r.origin_city} -> {r.dest_city}{oy}")
        return "\n".join(lines)

    if cat == "boosts":
        min_turn = max(1, turn - max(5, recent_turns * 2) + 1)
        matched = [
            b
            for b in snap.boosts
            if b.turn >= min_turn and (sc == "all" or b.player_id == local_pid)
        ]
        if not matched:
            lines.append("No recent boosts matched.")
        else:
            for b in matched[-20:]:
                who = f"{_player_label(snap, b.player_id)}: " if sc == "all" else ""
                lines.append(f"  - [T{b.turn}] {who}{b.boosted_item} ({b.progress})")
        return "\n".join(lines)

    if cat == "great_people":
        for gp in snap.great_people[-20:]:
            rec = f" -> {_player_label(snap, gp.recipient_pid)}" if gp.recipient_pid is not None else ""
            lines.append(f"  - [T{gp.turn}] {gp.event}: {gp.individual} ({gp.gp_class}, {gp.era}){rec}")
        if len(lines) == 2:
            lines.append("No Great People events found.")
        return "\n".join(lines)

    if cat == "governors":
        matched = [
            g
            for g in snap.governors
            if sc == "all" or (local and g.owner_civ == local.civ_type)
        ]
        if not matched:
            lines.append("No governor events matched.")
        else:
            for g in matched[-20:]:
                who = f"[{_clean_civ(g.owner_civ)}] " if sc == "all" else ""
                lines.append(f"  - [T{g.turn}] {who}{g.event_type}: {g.governor_name} -> {g.city_name}")
        return "\n".join(lines)

    if cat == "world_congress":
        for wc in snap.world_congress[-20:]:
            who = f" by {_player_label(snap, wc.player_id)}" if wc.player_id is not None else ""
            tgt = f" target={wc.target}" if wc.target else ""
            lines.append(f"  - [T{wc.turn}] {wc.event_type}: {wc.action}{who}{tgt}")
        if len(lines) == 2:
            lines.append("No World Congress events recorded yet.")
        return "\n".join(lines)

    if cat in ("research", "techs", "civics", "policies"):
        lr = snap.local_research
        if lr is None:
            lines.append("No local research/civic/policy rows found in AI_Research.csv / AI_GovtPolicies.csv.")
            return "\n".join(lines)
        if lr.owned_techs:
            lines.append(f"Owned Technologies ({len(lr.owned_techs)}, as of T{lr.tech_turn}): {', '.join(lr.owned_techs)}")
        if lr.available_techs:
            lines.append(f"\nResearchable Next Technologies (as of T{lr.tech_turn}):")
            for t_name, t_left, boost, _ in lr.available_techs[:14]:
                b_tag = f" [{boost}]" if boost and boost != "UNBOOSTED" else ""
                lines.append(f"  - {t_name}: {t_left}t{b_tag}")
        if lr.available_civics:
            lines.append(f"\nAvailable Next Civics (as of T{lr.civic_turn}):")
            for c_name, t_left, _ in lr.available_civics[:12]:
                lines.append(f"  - {c_name}: {t_left}t")
        if lr.unlocked_policies:
            top_p = ", ".join(p_name for p_name, _ in lr.unlocked_policies[:24])
            lines.append(f"\nUnlocked Policy Cards ({len(lr.unlocked_policies)} total, top-ranked): {top_p}")
        return "\n".join(lines)

    if cat == "units":
        lu = snap.local_units
        if lu is None:
            lines.append("No local unit operations recorded in UnitOperations.log yet.")
            return "\n".join(lines)
        roster_s = ", ".join(f"{u} x{cnt}" for u, cnt in lu.roster_counts)
        lines.append(f"Active Local Units Seen Recently (up to T{lu.latest_turn}): {roster_s}")
        if lu.recent_ops:
            lines.append("\nRecent / Live Mid-Turn Unit Commands:")
            for t_op, utype, uid, op_name in lu.recent_ops[-20:]:
                lines.append(f"  - [T{t_op}] {utype} (#{uid}): {op_name}")
        return "\n".join(lines)

    if cat in ("envoys", "city_states"):
        # Compute latest envoy totals per (origin_pid, dest_pid)
        latest_envoys: dict[tuple[int, int], tuple[int, int, bool]] = {}
        for ev in snap.envoys:
            is_suzerain_bonus = "Unique Bonus" in ev.event
            prev = latest_envoys.get((ev.origin_pid, ev.dest_pid))
            had_bonus = prev[2] if prev else False
            latest_envoys[(ev.origin_pid, ev.dest_pid)] = (
                ev.turn,
                max(ev.total_tokens, prev[1] if prev else 0),
                had_bonus or is_suzerain_bonus,
            )
        shown = 0
        for (opid, dpid), (t_ev, toks, bonus) in sorted(
            latest_envoys.items(), key=lambda x: (-x[1][1], x[0][1])
        ):
            if sc != "all" and opid != local_pid:
                continue
            cs_lbl = _player_label(snap, dpid)
            who_s = f"{_player_label(snap, opid)} -> " if sc == "all" else ""
            suz_s = " [Suzerain Bonus Active]" if bonus else ""
            lines.append(f"  - [T{t_ev}] {who_s}{cs_lbl}: {toks} envoy(s){suz_s}")
            shown += 1
        if shown == 0:
            lines.append("No matching city-state envoy records found in Game_Influence.csv.")
        return "\n".join(lines)

    if cat in ("empire_extra", "religion", "era"):
        # Era commemorations / moments
        if local:
            my_eras = [
                e
                for e in snap.era_events
                if local.display_civ.lower() in e.civ_desc.lower() or sc == "all"
            ]
            if my_eras:
                lines.append("Era Commemorations & Historic Moments:")
                for e in my_eras[-12:]:
                    who = f"[{e.civ_desc}] " if sc == "all" else ""
                    ext = f" (+{e.extra} Era Score)" if e.extra.isdigit() else (f" ({e.extra})" if e.extra else "")
                    lines.append(f"  - [T{e.turn}, {e.era}] {who}{e.detail}{ext}")
        # Religion beliefs
        my_rel = [
            r
            for r in snap.religion_events
            if (sc == "all" or r.player_id == local_pid) and (r.belief or "Found" in r.action)
        ]
        if my_rel:
            lines.append("\nPantheon & Religion Beliefs:")
            for r in my_rel[-12:]:
                who = f"{_player_label(snap, r.player_id)}: " if sc == "all" else ""
                city_s = f" @ {r.city_name}" if r.city_name else ""
                bel_s = f" — {r.belief}" if r.belief else ""
                lines.append(f"  - [T{r.turn}] {who}{r.action}{bel_s}{city_s}")
        # War weariness
        if snap.war_weariness and local_pid is not None:
            my_ww = [
                (other, val)
                for (pa, other), val in snap.war_weariness.items()
                if pa == local_pid
            ]
            if my_ww:
                lines.append("\nActive War Weariness:")
                for other, val in sorted(my_ww, key=lambda x: -x[1]):
                    lines.append(f"  - vs {_player_label(snap, other)}: {val}")
        if len(lines) == 2:
            lines.append("No era commemoration, religion belief, or war weariness entries found.")
        return "\n".join(lines)

    return (
        f"Unknown category '{category}'. Choose one of: "
        "stats, trends, scores, players, builds, research, units, envoys, empire_extra, "
        "combat, diplomacy, deals, trade, boosts, great_people, governors, world_congress."
    )
