"""Tests for multiplayer read-only advisor mode & multi-source data acquisition.

All fixtures live inside pytest's ``tmp_path``; nothing reads or writes the
user's real Civ 6 Logs, Saves, or running processes.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.types import ImageContent, TextContent, ToolAnnotations
from PIL import Image

from civ_mcp import game_launcher, server
from civ_mcp.settings import (
    ADVISOR_MODE_ENV,
    LOG_SCOPE_ENV,
    READ_ONLY_ENV,
    default_log_scope,
    read_only_enabled,
)
from civ_mcp.sources import logs, observer, saves, screen, tuner_probe
from civ_mcp.sources.advisor import build_advisor_briefing, format_sources_status, probe_all_sources


# ---------------------------------------------------------------------------
# Helpers & synthetic multiplayer fixtures
# ---------------------------------------------------------------------------


def _build_synthetic_mp_logs(logs_dir: Path) -> Path:
    logs_dir.mkdir(parents=True, exist_ok=True)

    # Lua.log: LAN multiplayer client session
    (logs_dir / "Lua.log").write_text(
        "\n".join(
            [
                "Lobby: OnChangeMPLobbyMode: STANDARD_LAN",
                "JoiningRoom: OnJoinGameComplete()",
                "StagingRoom: Building Game Setup",
            ]
        ),
        encoding="utf-8",
    )

    # net_connection_debug.log
    (logs_dir / "net_connection_debug.log").write_text(
        "[2026-12-13 21:59:23]\tAttempting to join multiplayer game at lobby serverID (0).\n",
        encoding="utf-8",
    )

    # GameCoreAppConfig.log: P0 Human Khmer (Team 0), P2 Human Scythia (Team 0),
    # P3 AI Mongolia (met), P4 AI Greece (unmet), P8 City-State Fez
    app_cfg = {
        "PLAYER_0": {
            "type": "dvt_TypedVariantMap",
            "value": {
                "PLAYER_ID": {"value": 0},
                "SLOT_STATUS": {"value": 3},
                "NICK_NAME": {"value": "HostFriend"},
                "TEAM": {"value": 0},
                "IS_ALIVE": {"value": True},
                "CIVILIZATION_LEVEL_TYPE_NAME": {"value": "CIVILIZATION_LEVEL_FULL_CIV"},
            },
        },
        "PLAYER_2": {
            "type": "dvt_TypedVariantMap",
            "value": {
                "PLAYER_ID": {"value": 2},
                "SLOT_STATUS": {"value": 3},
                "NICK_NAME": {"value": "ClientPlayer"},
                "TEAM": {"value": 0},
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
                "CIVILIZATION_LEVEL_TYPE_NAME": {"value": "CIVILIZATION_LEVEL_FULL_CIV"},
            },
        },
        "PLAYER_8": {
            "type": "dvt_TypedVariantMap",
            "value": {
                "PLAYER_ID": {"value": 8},
                "SLOT_STATUS": {"value": 1},
                "TEAM": {"value": -1},
                "IS_ALIVE": {"value": True},
            },
        },
    }
    (logs_dir / "GameCoreAppConfig.log").write_text(
        "Config start\n" + json.dumps(app_cfg) + "\n",
        encoding="utf-8",
    )

    # Player_Stats.csv (order matches Game_PlayerScores.csv minus Barbarians 63)
    (logs_dir / "Player_Stats.csv").write_text(
        "\n".join(
            [
                "Game Turn, Player, Num Cities, Population, Techs, Civics, Land Units, corps, Armies, Naval Units, TILES: Owned, Improved, BALANCE: Gold, Faith, YIELDS: Science, Culture, Gold, Faith, Production, Food",
                "10, CIVILIZATION_MONGOLIA, 3, 12, 6, 5, 6, 0, 0, 0, 30, 5, 50, 10, 18, 12, 15, 0, 25, 30",
                "10, CIVILIZATION_GREECE, 3, 14, 7, 7, 5, 0, 0, 0, 32, 6, 80, 20, 25, 22, 20, 2, 28, 34",
                "10, CIVILIZATION_FEZ, 1, 4, 5, 5, 2, 0, 0, 0, 8, 2, 40, 0, 4, 4, 8, 0, 3, 10",
                "10, CIVILIZATION_KHMER, 2, 10, 5, 5, 4, 0, 0, 0, 22, 4, 60, 40, 14, 10, 14, 8, 20, 28",
                "10, CIVILIZATION_SCYTHIA, 2, 8, 5, 4, 8, 0, 0, 0, 20, 3, 90, 20, 10, 8, 12, 2, 18, 22",
                "15, CIVILIZATION_MONGOLIA, 4, 16, 9, 8, 9, 0, 0, 0, 42, 8, 90, 20, 30, 18, 22, 2, 36, 40",
                "15, CIVILIZATION_GREECE, 4, 18, 11, 10, 7, 0, 0, 0, 44, 10, 150, 45, 42, 35, 30, 5, 40, 45",
                "15, CIVILIZATION_FEZ, 1, 5, 8, 7, 2, 0, 0, 0, 9, 3, 60, 0, 5, 4, 10, 0, 3, 12",
                "15, CIVILIZATION_KHMER, 3, 16, 8, 8, 4, 0, 0, 1, 35, 7, 120, 110, 24, 16, 22, 14, 30, 44",
                "15, CIVILIZATION_SCYTHIA, 3, 12, 7, 6, 5, 0, 0, 0, 33, 4, 360, 50, 12, 10, 20, 3, 28, 30",
            ]
        ),
        encoding="utf-8",
    )

    (logs_dir / "Player_Stats_2.csv").write_text(
        "\n".join(
            [
                "Game Turn, Player, BY TYPE: Tiles, Buildings, Districts, Population, Outgoing Trade Routes, TOURISM, Diplo Victory, BALANCE: Favor, LIFETIME: Favor, CO2 Per Turn",
                "15, CIVILIZATION_MONGOLIA, 40, 14, 2, 10, 4, 0, 0, 20, 20, 0",
                "15, CIVILIZATION_GREECE, 44, 20, 4, 12, 6, 6, 1, 30, 30, 0",
                "15, CIVILIZATION_FEZ, 9, 5, 0, 3, 0, 0, 0, 0, 0, 0",
                "15, CIVILIZATION_KHMER, 35, 16, 3, 10, 5, 2, 0, 25, 25, 0",
                "15, CIVILIZATION_SCYTHIA, 33, 12, 2, 8, 4, 0, 1, 18, 22, 0",
            ]
        ),
        encoding="utf-8",
    )

    (logs_dir / "Game_PlayerScores.csv").write_text(
        "\n".join(
            [
                "Game Turn, Player, Score, CATEGORY_CIVICS, CATEGORY_EMPIRE, CATEGORY_GREAT_PEOPLE, CATEGORY_RELIGION, CATEGORY_TECH, CATEGORY_WONDER, CATEGORY_TRADE, CATEGORY_PILLAGE, CATEGORY_INCOME, CATEGORY_SCENARIO1, CATEGORY_SCENARIO2, CATEGORY_SCENARIO3, CATEGORY_E",
                "15, 3, 210, 24, 55, 10, 0, 27, 15, 0, 0, 0, 0, 0, 0, 30",
                "15, 4, 260, 30, 60, 15, 10, 33, 30, 0, 0, 0, 0, 0, 0, 40",
                "15, 8, 80, 21, 15, 0, 0, 24, 0, 0, 0, 0, 0, 0, 0, 0",
                "15, 63, 45, 15, 0, 0, 0, 20, 0, 0, 0, 0, 0, 0, 0, 0",
                "15, 0, 180, 24, 48, 10, 15, 24, 15, 0, 0, 0, 0, 0, 0, 28",
                "15, 2, 145, 18, 40, 5, 0, 21, 0, 0, 0, 0, 0, 0, 0, 25",
            ]
        ),
        encoding="utf-8",
    )

    # DiplomacySummary: P2 has met P3 (Mongolia) and P8 (Fez), NOT P4 (Greece)!
    (logs_dir / "DiplomacySummary.csv").write_text(
        "\n".join(
            [
                "Game Turn, Initiator, Recipient, Action, Details, Mayhem, Visibility",
                "5, 2, 3, Met, , 0.0, 0",
                "6, 2, 8, Met, , 0.0, 0",
                "14, 3, 2, At War, Formal War, 120.0, 0",
                "14, 4, 8, Met, , 0.0, 0",
            ]
        ),
        encoding="utf-8",
    )

    (logs_dir / "DiplomacyDeals.log").write_text(
        "\n".join(
            [
                "Turn 12, Enacting Deal id 1001 for player 2 and 3",
                ", Enacting Deal Item ID 1, from player 2, to player 3, type RESOURCE_HORSES, amount 10",
                "Turn 13, Enacting Deal id 1002 for player 4 and 3",
                ", Enacting Deal Item ID 1, from player 4, to player 3, type Gold, amount 50",
            ]
        ),
        encoding="utf-8",
    )

    # Governors: Pingala assigned to Pokrovka on T10, promoted (NO CITY) on T14
    (logs_dir / "Governors.csv").write_text(
        "\n".join(
            [
                "Turn, EventType, GovernorName, Owner, City",
                "10, Governor Assigned, LOC_GOVERNOR_THE_EDUCATOR_NAME, CIVILIZATION_SCYTHIA, LOC_CITY_NAME_POKROVKA",
                "14, Governor Promoted, LOC_GOVERNOR_THE_EDUCATOR_NAME, CIVILIZATION_SCYTHIA, NO CITY",
                "12, Governor Assigned, LOC_GOVERNOR_THE_BUILDER_NAME, CIVILIZATION_GREECE, LOC_CITY_NAME_ATHENS",
            ]
        ),
        encoding="utf-8",
    )

    # City_BuildQueue: Pokrovka (Scythia) vs Athens (unmet Greece — must be hidden in fair mode!)
    (logs_dir / "City_BuildQueue.csv").write_text(
        "\n".join(
            [
                "Game Turn, City, Production Added, Current Item, Current Production, Production Needed, Overflow",
                "15, LOC_CITY_NAME_POKROVKA, 12.0, DISTRICT_CAMPUS, 36.0, 72, 0.0",
                "15, LOC_CITY_NAME_ATHENS, 20.0, BUILDING_ORACLE, 140.0, 180, 0.0",
            ]
        ),
        encoding="utf-8",
    )

    # CombatLog: P2 vs P3 (visible) and P4 vs P8 (unseen third party — hidden in fair mode!)
    (logs_dir / "CombatLog.csv").write_text(
        "\n".join(
            [
                "Game Turn, Attacking Civ, DefendingCiv, AttackerObjType, DefenderObjType, Attacker Type, Defender Type, AttackerID, DefenderID, AttackerStr, DefenderStr, AttackerStrMod, DefenderStrMod, AttackerDmg, DefenderDmg",
                "15, 2, 3, 1:1, 2:2, UNIT_HORSEMAN, UNIT_ARCHER, 36, 25, 4, 0, 10, 48",
                "15, 4, 8, 3:3, 4:4, UNIT_HOPLITE, UNIT_WARRIOR, 28, 20, 0, 0, 15, 35",
            ]
        ),
        encoding="utf-8",
    )

    (logs_dir / "Game_Boosts.csv").write_text(
        "\n".join(
            [
                "Game Turn, Player, Boosted System, Progress",
                "14, 2, TECH_HORSEBACK_RIDING, Completed",
                "14, 4, TECH_WRITING, Completed",
            ]
        ),
        encoding="utf-8",
    )

    (logs_dir / "Game_GreatPeople.csv").write_text(
        "\n".join(
            [
                "Turn, Event, GP Individual, GP Class, GP Era, GP Cost, Recipient Player, Timeline Index",
                "15, Added to Present Timeline, GREAT_PERSON_INDIVIDUAL_HYPATIA, GREAT_PERSON_CLASS_SCIENTIST, ERA_CLASSICAL, 60, -1, 0",
            ]
        ),
        encoding="utf-8",
    )

    return logs_dir


def _write_fake_save(path: Path, civ: str = "CIVILIZATION_KHMER", leader: str = "LEADER_JAYAVARMAN") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        b"CIV6\x01\x00\x00\x00"
        b"\x00\x00GAMESPEED_ONLINE\x00MAPSIZE_STANDARD\x00"
        b"LOC_DIFFICULTY_EMPEROR_NAME\x00LOC_ERA_MEDIEVAL_NAME\x00"
        b"RULESET_EXPANSION_2\x00"
        + civ.encode("ascii")
        + b"\x00"
        + leader.encode("ascii")
        + b"\x00\x78\x9cFAKE_COMPRESSED_PAYLOAD"
    )
    path.write_bytes(header)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestReadOnlySettingsAndFilters:
    def test_read_only_off_by_default(self):
        assert read_only_enabled({}) is False
        assert read_only_enabled({READ_ONLY_ENV: "0"}) is False
        assert read_only_enabled({ADVISOR_MODE_ENV: "false"}) is False

    def test_read_only_enables_via_either_env(self):
        assert read_only_enabled({READ_ONLY_ENV: "1"}) is True
        assert read_only_enabled({ADVISOR_MODE_ENV: "true"}) is True

    def test_default_log_scope(self):
        assert default_log_scope({}) == "fair"
        assert default_log_scope({LOG_SCOPE_ENV: "self"}) == "self"
        assert default_log_scope({LOG_SCOPE_ENV: "ALL"}) == "all"
        assert default_log_scope({LOG_SCOPE_ENV: "bogus"}) == "fair"

    def test_apply_server_mode_filters_strips_non_readonly_tools(self):
        probe = MCPServer("filter-probe")
        ro = ToolAnnotations(read_only_hint=True)
        dest = ToolAnnotations(destructive_hint=True)

        @probe.tool(annotations=ro)
        async def safe_read() -> str:
            return "ok"

        @probe.tool()
        async def mutating_action() -> str:
            return "mutated"

        @probe.tool(annotations=dest)
        async def wipe_game() -> str:
            return "wiped"

        @probe.tool()
        async def run_lua() -> str:
            return "lua"

        removed = server.apply_server_mode_filters(probe, {READ_ONLY_ENV: "1"})
        remaining = [t.name for t in probe._tool_manager.list_tools()]
        assert removed == ["mutating_action", "run_lua", "wipe_game"]
        assert remaining == ["safe_read"]
        assert "Read-only" in (probe.instructions or "")


class TestNativeLogsAndFairPlay:
    def test_reconstructs_mp_client_and_players(self, tmp_path):
        ldir = _build_synthetic_mp_logs(tmp_path / "Logs")
        snap = logs.read_log_telemetry(logs_dir=ldir, player_hint="ClientPlayer")
        assert snap.available is True
        assert snap.latest_turn == 15
        assert snap.lobby.role == "mp_client"
        assert snap.lobby.is_multiplayer is True
        assert snap.lobby.lobby_mode == "STANDARD_LAN"
        assert snap.local_player is not None
        assert snap.local_player.player_id == 2
        assert snap.local_player.civ_type == "CIVILIZATION_SCYTHIA"
        assert snap.local_player_ambiguous is False
        assert snap.team_ally_ids == {0}
        # Met: self (2), ally (0), Mongolia (3), Fez (8); NOT Greece (4)
        assert {0, 2, 3, 8}.issubset(snap.met_player_ids)
        assert 4 not in snap.met_player_ids

    def test_fair_scope_hides_unmet_civs_and_enemy_builds_and_third_party_combat(self, tmp_path):
        ldir = _build_synthetic_mp_logs(tmp_path / "Logs")

        stats_fair = logs.format_log_telemetry("stats", logs_dir=ldir, player="ClientPlayer", scope="fair")
        assert "Scythia" in stats_fair
        assert "Mongolia" in stats_fair
        assert "Khmer" in stats_fair
        assert "Greece" not in stats_fair  # unmet!

        builds_fair = logs.format_log_telemetry("builds", logs_dir=ldir, player="ClientPlayer", scope="fair")
        assert "Pokrovka" in builds_fair
        assert "Campus" in builds_fair
        assert "Athens" not in builds_fair  # enemy build hidden!
        assert "Oracle" not in builds_fair

        combat_fair = logs.format_log_telemetry("combat", logs_dir=ldir, player="ClientPlayer", scope="fair")
        assert "Horseman" in combat_fair
        assert "Hoplite" not in combat_fair  # unseen 3rd-party battle hidden!

        deals_fair = logs.format_log_telemetry("deals", logs_dir=ldir, player="ClientPlayer", scope="fair")
        assert "Deal #1001" in deals_fair
        assert "Deal #1002" not in deals_fair

        boosts_fair = logs.format_log_telemetry("boosts", logs_dir=ldir, player="ClientPlayer", scope="fair")
        assert "Horseback Riding" in boosts_fair
        assert "Writing" not in boosts_fair

    def test_all_scope_reveals_everything_for_post_game_analysis(self, tmp_path):
        ldir = _build_synthetic_mp_logs(tmp_path / "Logs")
        stats_all = logs.format_log_telemetry("stats", logs_dir=ldir, player="ClientPlayer", scope="all")
        assert "Greece" in stats_all
        builds_all = logs.format_log_telemetry("builds", logs_dir=ldir, player="ClientPlayer", scope="all")
        assert "Athens" in builds_all and "Oracle" in builds_all

    def test_duplicate_gold_faith_columns_parsed_positionally(self, tmp_path):
        ldir = _build_synthetic_mp_logs(tmp_path / "Logs")
        snap = logs.read_log_telemetry(logs_dir=ldir, player_hint="2")
        st = snap.stats_by_turn[15]["CIVILIZATION_SCYTHIA"]
        assert st.gold_balance == 360
        assert st.gold_per_turn == 20
        assert st.faith_balance == 50
        assert st.faith_per_turn == 3
        assert st.yields_from_buildings == 12
        assert st.favor_balance == 18


class TestSaveHeaders:
    def test_parses_multi_and_single_save_headers(self, tmp_path):
        sroot = tmp_path / "Saves"
        _write_fake_save(sroot / "Multi" / "auto" / "AutoSave_0015.Civ6Save")
        _write_fake_save(sroot / "Single" / "auto" / "AutoSave_0004.Civ6Save", "CIVILIZATION_ROME", "LEADER_TRAJAN")

        multi = saves.list_save_metadata(sroot, mode="multi")
        assert len(multi) == 1
        assert multi[0].turn == 15
        assert multi[0].category == "multi_auto"
        assert multi[0].game_speed == "Online"
        assert multi[0].map_size == "Standard"
        assert multi[0].difficulty == "Emperor"
        assert multi[0].era == "Medieval"
        assert multi[0].ruleset == "RULESET_EXPANSION_2"
        assert multi[0].header_civ == "CIVILIZATION_KHMER"

        report = saves.format_save_timeline(sroot, mode="all")
        assert "AutoSave_0015" in report
        assert "Emperor" in report


class TestObserverMod:
    def test_reads_observer_snapshots_and_selection(self, tmp_path):
        ldir = tmp_path / "Logs"
        ldir.mkdir()
        mdir = tmp_path / "Mods"
        (mdir / "civ6_mcp_observer").mkdir(parents=True)
        (mdir / "civ6_mcp_observer" / "civ6_mcp_observer.modinfo").write_text("<Mod/>")

        snap_obj = {
            "kind": "snapshot",
            "event": "LocalPlayerTurnBegin",
            "turn": 15,
            "player_id": 2,
            "civ": "CIVILIZATION_SCYTHIA",
            "leader": "LEADER_TOMYRIS",
            "is_multiplayer": True,
            "is_host": False,
            "is_turn_active": True,
            "yields": {"science": 12.5, "culture": 10.0, "gold_balance": 360, "gold_net": 20.0, "faith_balance": 50, "faith": 3.0, "favor": 18},
            "research": {"tech": "TECH_STIRRUPS", "tech_turns": 4, "civic": "CIVIC_FEUDALISM", "civic_turns": 5},
            "cities": [{"name": "Pokrovka", "pop": 6, "x": 10, "y": 12, "producing": "DISTRICT_CAMPUS", "prod_turns": 3, "food": 12, "prod": 14, "sci": 5, "cul": 3, "housing": 7, "amenities": 1}],
            "units": [{"type": "UNIT_HORSEMAN", "x": 11, "y": 12, "hp": 90, "moves": 4, "max_moves": 4}],
            "visible_threats": [{"owner": "CIVILIZATION_MONGOLIA", "type": "UNIT_ARCHER", "x": 14, "y": 13, "hp": 52}],
            "blockers": ["ENDTURN_BLOCKING_UNITS"],
        }
        sel_obj = {
            "kind": "selection",
            "selection_type": "unit",
            "summary": "UNIT_HORSEMAN at (11,12)",
        }
        (ldir / "Lua.log").write_text(
            "unrelated line\n"
            + f"CIV6_MCP_OBS|{json.dumps(snap_obj)}\n"
            + "CIV6_MCP_OBS|{not valid json}\n"
            + f"CIV6_MCP_OBS|{json.dumps(sel_obj)}\n",
            encoding="utf-8",
        )

        st = observer.read_observer_state(logs_dir=ldir, mods_dir=mdir)
        assert st.mod_installed is True
        assert st.snapshot_count == 2
        assert st.latest_snapshot["turn"] == 15
        assert st.latest_selection["selection_type"] == "unit"

        txt = observer.format_observer_snapshot(logs_dir=ldir, mods_dir=mdir)
        assert "MP Client" in txt
        assert "TECH_STIRRUPS" in txt
        assert "Pokrovka" in txt
        assert "UNIT_HORSEMAN at (11,12)" in txt

    def test_observer_lua_mod_compiles_cleanly(self):
        lupa = pytest.importorskip("lupa")
        lua_path = Path(__file__).resolve().parents[1] / "mods" / "civ6_mcp_observer" / "Civ6McpObserver.lua"
        assert lua_path.exists()
        lua = lupa.LuaRuntime()
        # Syntax-check via Lua's load() without executing Civ 6 runtime Events
        fn, err = lua.eval("function(src) local f, e = load(src); return f ~= nil, e end")(
            lua_path.read_text(encoding="utf-8")
        )
        assert fn is True, f"Lua syntax error in Civ6McpObserver.lua: {err}"


class TestScreenCapture:
    @pytest.mark.parametrize("region", screen.VALID_REGIONS)
    def test_all_hud_regions_crop_and_encode(self, monkeypatch, tmp_path, region):
        fake_img = Image.new("RGB", (1920, 1080), (40, 80, 120))
        fake_win = game_launcher.WindowInfo(window_id=123, x=0, y=0, w=1920, h=1080, pid=999)
        monkeypatch.setattr(screen, "find_verified_game_window", lambda: fake_win)
        monkeypatch.setattr(screen, "_grab_pil_image", lambda win: fake_img)

        res = screen.capture_game_screen_sync(
            region=region,
            max_width=800,
            include_ocr=False,
            captures_dir=tmp_path,
        )
        assert res.ok is True
        assert res.image_bytes is not None
        assert res.base64_data is not None
        assert res.width <= 800
        assert res.saved_path is not None and res.saved_path.exists()

    def test_mcp_capture_tool_returns_text_and_image_content(self, monkeypatch, tmp_path):
        fake_img = Image.new("RGB", (1280, 720), (10, 20, 30))
        fake_win = game_launcher.WindowInfo(window_id=123, x=0, y=0, w=1280, h=720, pid=999)
        monkeypatch.setattr(screen, "find_verified_game_window", lambda: fake_win)
        monkeypatch.setattr(screen, "_grab_pil_image", lambda win: fake_img)
        monkeypatch.setenv("CIV_MCP_CAPTURES_DIR", str(tmp_path))

        ctx = SimpleNamespace()
        items = asyncio.run(server.capture_game_screen(ctx, region="hud_overview", max_width=640))
        assert len(items) == 2
        assert isinstance(items[0], TextContent)
        assert isinstance(items[1], ImageContent)
        assert items[1].mime_type == "image/jpeg"
        assert len(items[1].data) > 20


class TestTunerProbe:
    def test_parse_mp_probe_lines(self):
        parsed = tuner_probe.parse_mp_probe_lines(
            ["MP_PROBE|2|62|true|true|false|false|true|CIVILIZATION_SCYTHIA|LEADER_TOMYRIS"]
        )
        assert parsed is not None
        assert parsed.local_player_id == 2
        assert parsed.turn == 62
        assert parsed.is_multiplayer is True
        assert parsed.is_lan is True
        assert parsed.is_host is False
        assert parsed.is_turn_active is True
        assert parsed.civ_type == "CIVILIZATION_SCYTHIA"


class TestUnifiedAdvisorBriefing:
    def test_briefing_combines_logs_saves_and_alerts_fairly(self, tmp_path):
        ldir = _build_synthetic_mp_logs(tmp_path / "Logs")
        sroot = tmp_path / "Saves"
        _write_fake_save(sroot / "Multi" / "auto" / "AutoSave_0015.Civ6Save")

        brief = asyncio.run(
            build_advisor_briefing(
                player="ClientPlayer",
                scope="fair",
                recent_turns=5,
                logs_dir=ldir,
                saves_dir=sroot,
                mods_dir=tmp_path / "Mods",
                skip_tuner=True,
            )
        )
        assert "Turn 15" in brief
        assert "mp_client" in brief
        assert "Scythia (ClientPlayer, P2)" in brief
        assert "Co-op Team Allies" in brief and "Khmer (HostFriend, P0)" in brief
        assert "Mongolia" in brief
        assert "Greece" not in brief  # fair-play hides unmet civ!
        # Governor city persisted despite later Promoted(NO CITY) event!
        assert "The Educator @ Pokrovka" in brief
        # Strategic alerts triggered on 360g stockpile, unit losses (-3), and Mongolia Sci gap
        assert "Unspent Gold" in brief
        assert "Military Losses" in brief
        assert "Science Gap vs Met Rival" in brief

    def test_sources_status_formats_cleanly(self, tmp_path):
        ldir = _build_synthetic_mp_logs(tmp_path / "Logs")
        sroot = tmp_path / "Saves"
        _write_fake_save(sroot / "Multi" / "auto" / "AutoSave_0015.Civ6Save")

        bundle = asyncio.run(
            probe_all_sources(
                logs_dir=ldir,
                saves_dir=sroot,
                mods_dir=tmp_path / "Mods",
                skip_tuner=True,
            )
        )
        txt = format_sources_status(bundle)
        assert "[READY]   Native Turn Logs" in txt
        assert "[READY]   Save Headers" in txt
