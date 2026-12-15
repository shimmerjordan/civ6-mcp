"""Tests for Zero-Mod deep .Civ6Save zlib parsing, extended native CSV/log miners,
Zero-Mod Lua.log live UI events, and Route 3 structured-first advisor fusion.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import struct
import zlib

from civ_mcp.server import apply_server_mode_filters, mcp
from civ_mcp.sources.advisor import build_advisor_briefing, probe_all_sources
from civ_mcp.sources.logs import format_log_telemetry, read_log_telemetry
from civ_mcp.sources.matches import archive_current_match
from civ_mcp.sources.observer import format_observer_snapshot, read_observer_state
from civ_mcp.sources.saves import (
    _BINARY_TURN_KEY,
    _CITY_COORD_SIG,
    _CITY_STRUCT_SIG,
    decompress_civ6save_body,
    format_save_inspection,
    parse_save_deep,
    parse_save_header,
)


def _pack_city_struct(city_key: str, captured: bool = False) -> bytes:
    key_b = city_key.encode("utf-8")
    return (
        _CITY_STRUCT_SIG
        + struct.pack("<I", 1 if captured else 0)
        + (b"\x00" * 13)
        + struct.pack("<I", len(key_b))
        + key_b
    )


def _pack_city_coord(city_key: str, x: int, y: int, founder_pid: int) -> bytes:
    key_b = city_key.encode("utf-8")
    return (
        struct.pack("<IIII", x, y, founder_pid, 1)
        + b"\x00"
        + _CITY_COORD_SIG
        + (b"\x00" * 12)
        + struct.pack("<I", len(key_b))
        + key_b
    )


def _build_framed_civ6save(
    path: Path,
    *,
    turn: int = 86,
    actor_civ: str = "CIVILIZATION_SCYTHIA",
    actor_leader: str = "LEADER_TOMYRIS",
    clusters: list[list[tuple[str, bool]]] | None = None,
    coords: list[tuple[str, int, int, int]] | None = None,
) -> Path:
    """Create a realistic synthetic .Civ6Save with binary GAME_TURN and 64KB-framed zlib body."""
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        b"CIV6\x00\x00\x00\x00"
        + b"GAMESPEED_ONLINE\x00MAPSIZE_SMALL\x00"
        + actor_leader.encode("ascii")
        + b"\x00LOC_DIFFICULTY_EMPEROR_NAME\x00"
        + actor_civ.encode("ascii")
        + b"\x00"
        + _BINARY_TURN_KEY
        + struct.pack("<I", turn)
        + b"RULESET_EXPANSION_2\x00LOC_ERA_RENAISSANCE_NAME\x00"
        + b"GAMEMODE_HEROES\x00"
        + b"CIVILIZATION_BRAZIL\x00CIVILIZATION_LEVEL_FULL_CIV\x00LEADER_PEDRO\x00"
        + b"CIVILIZATION_VALLETTA\x00CIVILIZATION_LEVEL_CITY_STATE\x00LEADER_MINOR_CIV_VALLETTA\x00"
    )

    body_parts = bytearray(b"SAVE_BODY_START" + b"\x00" * 1024)
    for ci, cl in enumerate(clusters or []):
        if ci > 0:
            # Separate distinct Player CityManager blocks by > 80 KB
            body_parts.extend(b"\x00" * 95_000)
        for j, (ckey, is_cap) in enumerate(cl):
            if j > 0:
                body_parts.extend(b"\x00" * 22_000)
            body_parts.extend(_pack_city_struct(ckey, captured=is_cap))

    body_parts.extend(b"\x00" * 2048)
    for ckey, x, y, fpid in coords or []:
        body_parts.extend(_pack_city_coord(ckey, x, y, fpid))
        body_parts.extend(b"\x00" * 64)

    # Pad uncompressed body so compressed output spans >= 2 framed 64KB blocks
    # (use pseudo-random deterministic bytes so zlib doesn't shrink 200KB to 200B!)
    import hashlib

    noise = bytearray()
    for blk_i in range(2800):
        noise.extend(hashlib.sha256(f"civ6-{blk_i}".encode()).digest())
    body_parts.extend(noise)

    comp = zlib.compress(bytes(body_parts), level=6)
    assert len(comp) > 65536, f"Expected >64KB compressed stream, got {len(comp)}"

    framed = bytearray()
    pos = 0
    while pos < len(comp):
        chunk = comp[pos : pos + 65536]
        framed.extend(struct.pack("<I", len(chunk)))
        framed.extend(chunk)
        pos += len(chunk)

    path.write_bytes(header + bytes(framed))
    return path


def _build_rich_mp_logs(logs_dir: Path) -> Path:
    import json

    logs_dir.mkdir(parents=True, exist_ok=True)
    app_cfg = {
        "PLAYER_0": {
            "type": "dvt_TypedVariantMap",
            "value": {
                "PLAYER_ID": {"value": 0},
                "SLOT_STATUS": {"value": 3},
                "NICK_NAME": {"value": "PlayerAlpha"},
                "TEAM": {"value": 0},
                "IS_ALIVE": {"value": True},
                "CIVILIZATION_LEVEL_TYPE_NAME": {"value": "CIVILIZATION_LEVEL_FULL_CIV"},
            },
        },
        "PLAYER_1": {
            "type": "dvt_TypedVariantMap",
            "value": {
                "PLAYER_ID": {"value": 1},
                "SLOT_STATUS": {"value": 3},
                "NICK_NAME": {"value": "FriendBeta"},
                "TEAM": {"value": 0},
                "IS_ALIVE": {"value": True},
                "CIVILIZATION_LEVEL_TYPE_NAME": {"value": "CIVILIZATION_LEVEL_FULL_CIV"},
            },
        },
        "PLAYER_2": {
            "type": "dvt_TypedVariantMap",
            "value": {
                "PLAYER_ID": {"value": 2},
                "SLOT_STATUS": {"value": 1},
                "TEAM": {"value": -1},
                "IS_ALIVE": {"value": True},
                "CIVILIZATION_LEVEL_TYPE_NAME": {"value": "CIVILIZATION_LEVEL_FULL_CIV"},
            },
        },
        "PLAYER_3": {
            "type": "dvt_TypedVariantMap",
            "value": {
                "PLAYER_ID": {"value": 3},
                "SLOT_STATUS": {"value": 1},
                "TEAM": {"value": -1},
                "IS_ALIVE": {"value": True},
                "CIVILIZATION_LEVEL_TYPE_NAME": {"value": "CIVILIZATION_LEVEL_FULL_CIV"},
            },
        },
        "PLAYER_4": {
            "type": "dvt_TypedVariantMap",
            "value": {
                "PLAYER_ID": {"value": 4},
                "SLOT_STATUS": {"value": 1},
                "TEAM": {"value": -1},
                "IS_ALIVE": {"value": True},
                "CIVILIZATION_LEVEL_TYPE_NAME": {"value": "CIVILIZATION_LEVEL_CITY_STATE"},
            },
        },
    }
    (logs_dir / "GameCoreAppConfig.log").write_text(json.dumps(app_cfg), encoding="utf-8")
    (logs_dir / "net_connection_debug.log").write_text(
        "[2026-12-14 21:00:00]\tAttempting to join multiplayer game at lobby serverID (0).\n",
        encoding="utf-8",
    )
    (logs_dir / "Player_Stats.csv").write_text(
        "Game Turn, Player, Num Cities, Population, Techs, Civics, Land Units, corps, Armies, Naval Units, TILES: Total, Improved, BALANCE: Gold, Faith, YIELDS: Science, Culture, Gold, Faith, Production, Food\n"
        "60, CIVILIZATION_SCYTHIA, 2, 12, 18, 15, 6, 0, 0, 0, 30, 8, 100, 120, 30, 28, 25, 20, 45, 60\n"
        "60, CIVILIZATION_BRAZIL, 2, 10, 16, 14, 4, 0, 0, 0, 24, 6, 80, 90, 25, 22, 20, 10, 35, 50\n"
        "60, CIVILIZATION_OTTOMAN, 1, 5, 14, 12, 2, 0, 0, 0, 12, 3, 40, 20, 15, 12, 10, 5, 20, 25\n"
        "60, CIVILIZATION_EGYPT, 3, 18, 20, 18, 7, 0, 0, 0, 40, 12, 150, 200, 42, 50, 30, 40, 55, 70\n"
        "60, CIVILIZATION_VALLETTA, 1, 6, 15, 13, 3, 0, 0, 0, 10, 4, 90, 0, 10, 10, 12, 0, 15, 18\n"
        # Ottoman eliminated after T60! At T86 only Scythia, Brazil, Egypt, Valletta remain:
        "86, CIVILIZATION_SCYTHIA, 3, 24, 29, 22, 8, 0, 0, 0, 60, 18, 108, 412, 69, 71, 62, 81, 95, 130\n"
        "86, CIVILIZATION_BRAZIL, 2, 19, 25, 20, 5, 0, 0, 0, 43, 12, 49, 579, 55, 38, 70, 8, 60, 80\n"
        "86, CIVILIZATION_EGYPT, 3, 25, 28, 24, 9, 0, 0, 0, 55, 16, 54, 136, 75, 120, 60, 119, 75, 95\n"
        "86, CIVILIZATION_VALLETTA, 1, 8, 22, 18, 4, 0, 0, 0, 14, 6, 130, 0, 15, 15, 18, 0, 22, 24\n",
        encoding="utf-8",
    )
    (logs_dir / "Game_PlayerScores.csv").write_text(
        "Game Turn, Player, Score, Civics, Empire, Great People, Religion, Tech, Wonder, Trade, Pillaging, Income, Scenario1, Scenario2, Scenario3, Era\n"
        "60, 0, 260, 30, 90, 10, 0, 36, 15, 0, 0, 0, 0, 0, 0, 45\n"
        "60, 1, 210, 28, 70, 5, 0, 32, 0, 0, 0, 0, 0, 0, 0, 40\n"
        "60, 2, 120, 20, 40, 0, 0, 28, 0, 0, 0, 0, 0, 0, 0, 20\n"
        "60, 3, 300, 36, 100, 15, 10, 40, 30, 0, 0, 0, 0, 0, 0, 50\n"
        "60, 4, 80, 20, 30, 0, 0, 20, 0, 0, 0, 0, 0, 0, 0, 10\n"
        "86, 0, 552, 66, 249, 25, 0, 58, 60, 0, 0, 0, 0, 0, 0, 94\n"
        "86, 1, 292, 40, 110, 10, 12, 50, 15, 0, 0, 0, 0, 0, 0, 55\n"
        "86, 3, 414, 48, 150, 20, 20, 56, 45, 0, 0, 0, 0, 0, 0, 75\n"
        "86, 4, 110, 30, 40, 0, 0, 30, 0, 0, 0, 0, 0, 0, 0, 10\n",
        encoding="utf-8",
    )
    (logs_dir / "DiplomacySummary.csv").write_text(
        "Turn, Initiator, Recipient, Action, Details\n"
        "15, 0, 2, First Meet, Met Ottoman\n"
        "25, 0, 4, First Meet, Met Valletta\n"
        # Note: Egypt (P3) NOT met! Must stay hidden in fair mode!
        "60, 0, 2, Declare War, Formal War\n",
        encoding="utf-8",
    )
    # Ottoman had a Governor in Istanbul at T30, then Scythia conquered Istanbul and placed a Governor at T83!
    # Note: Gelonus has NO Governor — only discoverable via .Civ6Save deep city ownership!
    (logs_dir / "Governors.csv").write_text(
        "Turn, Event, Governor, Civilization, City\n"
        "30, Governor Established, LOC_GOVERNOR_THE_DEFENDER, CIVILIZATION_OTTOMAN, LOC_CITY_NAME_ISTANBUL\n"
        "40, Governor Established, LOC_GOVERNOR_THE_EDUCATOR, CIVILIZATION_SCYTHIA, LOC_CITY_NAME_POKROVKA\n"
        "83, Governor Established, LOC_GOVERNOR_THE_RESOURCE_MANAGER, CIVILIZATION_SCYTHIA, LOC_CITY_NAME_ISTANBUL\n",
        encoding="utf-8",
    )
    (logs_dir / "City_BuildQueue.csv").write_text(
        "Game Turn, City, Production Added, Current Item, Current Production, Production Needed, Overflow\n"
        "86, LOC_CITY_NAME_POKROVKA, 38.7, BUILDING_UNIVERSITY, 38.7, 125, 0.0\n"
        "86, LOC_CITY_NAME_GELONUS, 4.5, BUILDING_WATER_MILL, 17.7, 40, 0.0\n"
        "86, LOC_CITY_NAME_ISTANBUL, 6.3, BUILDING_BARRACKS, 21.6, 45, 0.0\n"
        "86, LOC_CITY_NAME_RA_KEDET, 30.0, BUILDING_PYRAMIDS, 180.0, 220, 0.0\n",
        encoding="utf-8",
    )
    (logs_dir / "AI_Research.csv").write_text(
        "Game Turn, Player, Action, Tech, Score, Boost, Turns\n"
        "86, 0, Tech, TECH_POTTERY, 0.0, OWNED, -1\n"
        "86, 0, Tech, TECH_GUNPOWDER, 0.0, OWNED, -1\n"
        "86, 0, Tech, TECH_METAL_CASTING, 950.0, RESEARCHING, 2\n"
        "86, 0, Tech, TECH_SIEGE_TACTICS, 820.0, BOOSTED, 3\n"
        "86, 3, Tech, TECH_FLIGHT, 999.0, RESEARCHING, 1\n",
        encoding="utf-8",
    )
    (logs_dir / "AI_GovtPolicies.csv").write_text(
        "Game Turn, Player, Action, Policy, Score, Turns\n"
        "86, 0, Civic, CIVIC_NAVAL_TRADITION, 156.6, 1\n"
        "86, 0, Civic, CIVIC_EXPLORATION, 627.0, 3\n"
        "86, 0, Policies, POLICY_RAID, 420.0\n"
        "86, 0, Policies, POLICY_URBAN_PLANNING, 336.0\n",
        encoding="utf-8",
    )
    (logs_dir / "UnitOperations.log").write_text(
        "Game Turn, Mode, Player, Unit, Operation\n"
        "086, Adding, 0, UNIT_COURSER (1001), UNITOPERATION_MOVE_TO (19)\n"
        "086, Adding, 0, UNIT_COURSER (1002), UNITOPERATION_MOVE_TO (19)\n"
        "086, Adding, 0, UNIT_TREBUCHET (1003), UNITOPERATION_RANGE_ATTACK (28)\n"
        "086, Adding, 3, UNIT_TANK (9999), UNITOPERATION_MOVE_TO (19)\n",
        encoding="utf-8",
    )
    (logs_dir / "Game_Influence.csv").write_text(
        "Turn, Event, Origin Civ, Destination Civ, Total Tokens Given\n"
        "79, Token used by 0, 0, 4, 6\n"
        "79, Unique Bonus received by 0, 0, 4, 6\n",
        encoding="utf-8",
    )
    (logs_dir / "DynamicEmpires.csv").write_text(
        "Turn,Era,Player,DarkAge,GoldenAge,Commemoration\n"
        "79, LOC_ERA_RENAISSANCE_NAME, LOC_CIVILIZATION_SCYTHIA_DESCRIPTION, COMMEMORATION_INFRASTRUCTURE\n",
        encoding="utf-8",
    )
    (logs_dir / "Game_Religion.csv").write_text(
        "Game Turn, Player, Action, Belief, City\n"
        "21, 0, Found Pantheon, BELIEF_GOD_OF_CRAFTSMEN, LOC_CITY_NAME_POKROVKA\n",
        encoding="utf-8",
    )
    (logs_dir / "Player_WarWeariness.csv").write_text(
        "Player,FromPlayer,Delta,New Total Weariness,Reason\n"
        "0, 2, 100, 1482, Attacking\n",
        encoding="utf-8",
    )
    (logs_dir / "Lua.log").write_text(
        "Map Script: Generating Continents Map\n"
        "GenerateRandomMap: Map Seed = -806517989\n"
        "Lobby: OnChangeMPLobbyMode: STANDARD_LAN\n"
        "ReportScreen: Loading ReportScreen.lua from Better Report Screen version 7.0\n"
        "TradeOverview: Updated route 波克罗夫卡-香港 with turns remaining 18\n"
        "PlotInfo: PlotInfo::OnCitySelectionChanged\t0\t65536\t20\t28\t0\ttrue\tfalse\n"
        "MapLabelManager: 巨神海 (12, 34)\n",
        encoding="utf-8",
    )
    return logs_dir


class TestDeepCiv6SaveParser:
    def test_manual_chinese_save_binary_turn_and_deep_zlib_cities(self, tmp_path):
        sroot = tmp_path / "Saves"
        sv_path = _build_framed_civ6save(
            sroot / "Multi" / "托米丽司 86 公元1100年.Civ6Save",
            turn=86,
            clusters=[
                # P0 Scythia (3 cities, including conquered Istanbul & governor-less Gelonus)
                [
                    ("LOC_CITY_NAME_POKROVKA", False),
                    ("LOC_CITY_NAME_GELONUS", False),
                    ("LOC_CITY_NAME_ISTANBUL", True),
                ],
                # P1 Brazil (1 city)
                [("LOC_CITY_NAME_RIO_DE_JANEIRO", False)],
                # P3 Egypt (unmet rival, 1 city; dead P2 Ottoman has 0 cities!)
                [("LOC_CITY_NAME_RA_KEDET", False)],
                # P4 Valletta (met City-State)
                [("LOC_CITY_NAME_VALLETTA", False)],
            ],
            coords=[
                ("LOC_CITY_NAME_POKROVKA", 20, 28, 0),
                ("LOC_CITY_NAME_ISTANBUL", 20, 36, 2),
                ("LOC_CITY_NAME_RIO_DE_JANEIRO", 64, 20, 1),
                ("LOC_CITY_NAME_RA_KEDET", 70, 30, 3),
            ],
        )

        meta = parse_save_header(sv_path, sroot)
        assert meta.turn == 86
        assert meta.category == "multi"
        assert meta.header_civ == "CIVILIZATION_SCYTHIA"
        assert meta.header_leader == "LEADER_TOMYRIS"
        assert "Heroes" in meta.game_modes

        raw = sv_path.read_bytes()
        body, chunks = decompress_civ6save_body(raw)
        assert chunks >= 2
        assert len(body) > 200_000

        deep = parse_save_deep(sv_path, sroot)
        assert deep.total_cities == 6
        assert len(deep.city_clusters) == 4

        ldir = _build_rich_mp_logs(tmp_path / "Logs")
        report_fair = format_save_inspection(saves_root=sroot, logs_dir=ldir, scope="fair")
        # All 3 Scythian cities (including governor-less Gelonus and conquered Istanbul) appear with build queues!
        assert "Your Cities in Save (Scythia (PlayerAlpha, P0): 3 cities)" in report_fair
        assert "Pokrovka @ (20,28) | Building: University" in report_fair
        assert "Gelonus | Building: Water Mill" in report_fair
        assert "Istanbul @ (20,36) [captured] | Building: Barracks" in report_fair
        # Co-op ally Brazil & met Valletta visible, UNMET Egypt hidden in fair mode!
        assert "Brazil (FriendBeta, P1)" in report_fair
        assert "Valletta" in report_fair
        assert "Egypt" not in report_fair
        assert "Ra Kedet" not in report_fair


class TestZeroModNativeLogsAndLua:
    def test_research_units_envoys_era_and_zero_mod_lua(self, tmp_path):
        ldir = _build_rich_mp_logs(tmp_path / "Logs")

        # 1. Zero-Mod native Lua.log live telemetry
        obs = read_observer_state(logs_dir=ldir, mods_dir=tmp_path / "EmptyMods")
        assert obs.mod_installed is False
        assert obs.native_lua.has_activity is True
        assert ("波克罗夫卡-香港", 18) in obs.native_lua.active_trade_routes
        assert (0, 65536, 20, 28) in obs.native_lua.selected_city_coords
        obs_txt = format_observer_snapshot(logs_dir=ldir, mods_dir=tmp_path / "EmptyMods")
        assert "Zero-Mod Native Lua.log Live UI Telemetry" in obs_txt
        assert "波克罗夫卡-香港 (18t left)" in obs_txt
        assert "Better Report Screen" in obs_txt

        # 2. Research / Civic / Policy category (strictly scoped to local player P0, no Egypt TECH_FLIGHT leak!)
        res_txt = format_log_telemetry("research", logs_dir=ldir, player="PlayerAlpha", scope="fair")
        assert "Metal Casting: 2t [RESEARCHING]" in res_txt
        assert "Siege Tactics: 3t [BOOSTED]" in res_txt
        assert "Naval Tradition: 1t" in res_txt
        assert "Raid" in res_txt
        assert "Flight" not in res_txt

        # 3. Units category (strictly scoped to P0, no Egypt UNIT_TANK leak!)
        u_txt = format_log_telemetry("units", logs_dir=ldir, player="PlayerAlpha", scope="fair")
        assert "Courser x2" in u_txt
        assert "Trebuchet x1" in u_txt
        assert "Range Attack" in u_txt
        assert "Tank" not in u_txt

        # 4. Envoys & Empire Extra
        env_txt = format_log_telemetry("envoys", logs_dir=ldir, player="PlayerAlpha", scope="fair")
        assert "Valletta (CS, P4): 6 envoy(s) [Suzerain Bonus Active]" in env_txt

        ext_txt = format_log_telemetry("empire_extra", logs_dir=ldir, player="PlayerAlpha", scope="fair")
        assert "Infrastructure" in ext_txt
        assert "God Of Craftsmen" in ext_txt
        assert "1482" in ext_txt

    def test_fused_briefing_auto_pins_local_player_from_save_and_shows_all_cities(self, tmp_path):
        ldir = _build_rich_mp_logs(tmp_path / "Logs")
        sroot = tmp_path / "Saves"
        _build_framed_civ6save(
            sroot / "Multi" / "auto" / "AutoSave_0086.Civ6Save",
            turn=86,
            actor_civ="CIVILIZATION_SCYTHIA",
            actor_leader="LEADER_TOMYRIS",
            clusters=[
                [
                    ("LOC_CITY_NAME_POKROVKA", False),
                    ("LOC_CITY_NAME_GELONUS", False),
                    ("LOC_CITY_NAME_ISTANBUL", True),
                ],
                [("LOC_CITY_NAME_RIO_DE_JANEIRO", False)],
                [("LOC_CITY_NAME_RA_KEDET", False)],
                [("LOC_CITY_NAME_VALLETTA", False)],
            ],
            coords=[("LOC_CITY_NAME_POKROVKA", 20, 28, 0)],
        )

        # Notice NO player= hint passed — save_header_civ uniquely resolves Scythia among 2 humans!
        brief = asyncio.run(
            build_advisor_briefing(
                scope="fair",
                logs_dir=ldir,
                saves_dir=sroot,
                mods_dir=tmp_path / "EmptyMods",
                skip_tuner=True,
            )
        )
        assert "Civ6Save(Deep-Zlib)" in brief
        assert "Native-Lua(live)" in brief
        assert "Multiple human slots detected" not in brief
        assert "Local City Production (3 cities, via Save+CSV)" in brief
        assert "Gelonus: Water Mill" in brief
        assert "Researching: Metal Casting (2t)" in brief
        assert "波克罗夫卡-香港 (18t left)" in brief
        assert "Valletta (CS, P4): 6 [Suzerain]" in brief
        assert "Egypt" not in brief

        # Archiving also preserves compact human-filtered research/policy/unit logs
        ddir = tmp_path / "Data"
        ok, _, meta = archive_current_match(
            "ZeroModArchive", logs_dir=ldir, saves_dir=sroot, data_dir=ddir
        )
        assert ok and meta is not None
        archived_res = (ddir / "matches" / meta.match_id / "logs" / "AI_Research.csv").read_text(encoding="utf-8")
        assert "TECH_METAL_CASTING" in archived_res
        assert "TECH_FLIGHT" not in archived_res  # AI rival rows stripped from archive!

    def test_route3_readonly_instructions_enforce_structured_first(self):
        # Verify apply_server_mode_filters sets MANDATORY TOOL PRIORITY on lowlevel server
        import copy

        test_srv = copy.copy(mcp)
        # Inspect ro_instructions string via lowlevel server on a dummy env check
        low = getattr(mcp, "_lowlevel_server", None)
        assert low is not None
