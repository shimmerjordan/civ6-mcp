"""Comprehensive tests for multiplayer turn-sync, waiting-on-humans, and lobby safety.

Covers both:
1. Read-only native log half-flushed MP turns (falling back per-player without
   dropping local/ally/met civs and reporting which humans are still acting).
2. Active/write-layer MP protections in end_turn.py, game_lifecycle.py, and
   server.py (IsTurnActive, waiting on real players without false HANG, skipping
   Network.SaveGame, and blocking Network.LeaveGame / kill / restart_and_load).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from civ_mcp import end_turn as et
from civ_mcp import game_launcher, game_lifecycle, server
from civ_mcp import lua as lq
from civ_mcp.game_state import GameState
from civ_mcp.settings import AUTO_RECOVER_ENV
from civ_mcp.sources import logs
from civ_mcp.sources.advisor import build_advisor_briefing
from test_multiplayer_advisor import _build_synthetic_mp_logs, _write_fake_save


# ---------------------------------------------------------------------------
# Part 1: Read-only half-flushed MP turns & waiting-on-human detection
# ---------------------------------------------------------------------------


class TestHalfFlushedMpLogs:
    def test_mid_turn_when_ai_and_friend_flushed_but_local_still_acting(self, tmp_path):
        """AI + HostFriend (P0) already ended T16; ClientPlayer (P2, Scythia) is still acting on T16."""
        ldir = _build_synthetic_mp_logs(tmp_path / "Logs")
        sroot = tmp_path / "Saves"
        _write_fake_save(sroot / "Multi" / "auto" / "AutoSave_0016.Civ6Save")

        # Append partial Turn 16 rows: Mongolia (AI) + Khmer (HostFriend) finished T16, Scythia NOT YET!
        with (ldir / "Player_Stats.csv").open("a", encoding="utf-8") as f:
            f.write(
                "\n16, CIVILIZATION_MONGOLIA, 4, 17, 9, 8, 9, 0, 0, 0, 42, 8, 112, 22, 31, 18, 22, 2, 36, 40"
                "\n16, CIVILIZATION_KHMER, 3, 17, 8, 8, 4, 0, 0, 1, 35, 7, 142, 124, 25, 16, 22, 14, 30, 44"
            )
        with (ldir / "Game_PlayerScores.csv").open("a", encoding="utf-8") as f:
            f.write(
                "\n16, 3, 215, 24, 56, 10, 0, 27, 15, 0, 0, 0, 0, 0, 0, 30"
                "\n16, 0, 185, 24, 49, 10, 15, 24, 15, 0, 0, 0, 0, 0, 0, 28"
            )

        snap = logs.read_log_telemetry(logs_dir=ldir, player_hint="ClientPlayer")
        assert snap.latest_turn == 16
        sync = logs.compute_turn_sync_status(snap)
        assert sync.is_half_flushed is True
        assert sync.local_still_acting is True
        assert sync.local_latest_turn == 15
        assert sync.local_waiting_on_humans == ()
        assert "Mid-turn T16" in sync.summary
        assert "HostFriend" in sync.summary

        # Briefing MUST NOT drop Scythia's empire section during half-flushed T16!
        brief = asyncio.run(
            build_advisor_briefing(
                player="ClientPlayer",
                scope="fair",
                logs_dir=ldir,
                saves_dir=sroot,
                mods_dir=tmp_path / "Mods",
                skip_tuner=True,
            )
        )
        assert "Your Empire (Scythia (ClientPlayer, P2) (latest flushed T15; log head T16))" in brief
        assert "Turn Sync: Mid-turn T16" in brief
        assert "Khmer (HostFriend, P0)" in brief
        assert "Mongolia" in brief

        # Stats & scores telemetry keep Scythia tagged [T15]
        stats_txt = logs.format_log_telemetry("stats", logs_dir=ldir, player="ClientPlayer", scope="fair")
        assert "Scythia (ClientPlayer, P2) [T15]" in stats_txt
        assert "[Turn Sync]" in stats_txt

        scores_txt = logs.format_log_telemetry("scores", logs_dir=ldir, player="ClientPlayer", scope="fair")
        assert "Scythia (ClientPlayer, P2) [T15]" in scores_txt

    def test_waiting_on_other_human_after_local_ends_turn(self, tmp_path):
        """ClientPlayer (P2, Scythia) finished T16, now waiting on HostFriend (P0, Khmer)."""
        ldir = _build_synthetic_mp_logs(tmp_path / "Logs")
        sroot = tmp_path / "Saves"
        _write_fake_save(sroot / "Multi" / "auto" / "AutoSave_0016.Civ6Save")

        with (ldir / "Player_Stats.csv").open("a", encoding="utf-8") as f:
            f.write(
                "\n16, CIVILIZATION_MONGOLIA, 4, 17, 9, 8, 9, 0, 0, 0, 42, 8, 112, 22, 31, 18, 22, 2, 36, 40"
                "\n16, CIVILIZATION_SCYTHIA, 3, 13, 7, 6, 5, 0, 0, 0, 33, 4, 380, 53, 13, 10, 20, 3, 29, 31"
            )
        with (ldir / "Game_PlayerScores.csv").open("a", encoding="utf-8") as f:
            f.write(
                "\n16, 3, 215, 24, 56, 10, 0, 27, 15, 0, 0, 0, 0, 0, 0, 30"
                "\n16, 2, 150, 18, 41, 5, 0, 21, 0, 0, 0, 0, 0, 0, 0, 25"
            )

        snap = logs.read_log_telemetry(logs_dir=ldir, player_hint="ClientPlayer")
        sync = logs.compute_turn_sync_status(snap)
        assert sync.is_half_flushed is True
        assert sync.local_still_acting is False
        assert len(sync.local_waiting_on_humans) == 1
        assert sync.local_waiting_on_humans[0].player_id == 0
        assert "waiting on human player(s) to end T16" in sync.summary
        assert "Khmer (HostFriend, P0)" in sync.summary

        brief = asyncio.run(
            build_advisor_briefing(
                player="ClientPlayer",
                scope="fair",
                logs_dir=ldir,
                saves_dir=sroot,
                mods_dir=tmp_path / "Mods",
                skip_tuner=True,
            )
        )
        assert "waiting on human player(s) to end T16: Khmer (HostFriend, P0)" in brief
        # Ally Khmer is still shown from T15 instead of disappearing!
        assert "Khmer (HostFriend, P0) [T15]" in brief


# ---------------------------------------------------------------------------
# Part 2: Live Multiplayer end_turn & Lua MP Turn-State Probe
# ---------------------------------------------------------------------------


class TestMpTurnStateLua:
    def test_mp_turn_state_lua_compiles_with_lupa(self):
        lupa = pytest.importorskip("lupa")
        lua = lupa.LuaRuntime()
        ok, err = lua.eval("function(src) local f, e = load(src); return f ~= nil, e end")(
            lq.build_mp_turn_state_query()
        )
        assert ok is True, f"Lua syntax error: {err}"

    def test_parse_mp_turn_state(self):
        st = lq.parse_mp_turn_state(
            ["MP_TURN|true|false|62|2|false|ruichenzhao(P0),FriendB(P1)"]
        )
        assert st is not None
        assert st.is_multiplayer is True
        assert st.is_host is False
        assert st.turn == 62
        assert st.local_player_id == 2
        assert st.is_local_turn_active is False
        assert st.waiting_humans == ("ruichenzhao(P0)", "FriendB(P1)")


class _ScriptedMpConn:
    """Fake FireTuner connection scripting MP_TURN responses and recording writes."""

    def __init__(self, mp_turn_replies: list[str]):
        self.gamecore_index = 1
        self.ingame_index = 2
        self._replies = list(mp_turn_replies)
        self.writes: list[str] = []
        self.reads: list[str] = []

    async def execute_read(self, lua_code: str, timeout: float = 5.0) -> list[str]:
        self.reads.append(lua_code)
        if "MP_TURN|" in lua_code:
            if len(self._replies) > 1:
                return [self._replies.pop(0)]
            return [self._replies[0]]
        if "GetCurrentGameTurn" in lua_code:
            cur = self._replies[0].split("|")[3]
            return [f"TURN|{cur}"]
        return []

    async def execute_write(self, lua_code: str, timeout: float = 5.0) -> list[str]:
        self.writes.append(lua_code)
        if "ACTION_ENDTURN" in lua_code:
            return ["OK:TURN_ENDED"]
        if "Network.SaveGame" in lua_code:
            return ["SKIPPED|MULTIPLAYER"]
        return ["NONE"]


def _make_mp_gamestate(conn: _ScriptedMpConn) -> GameState:
    gs = GameState(conn)
    gs.check_game_over = AsyncMock(return_value=None)
    gs.get_diplomacy_sessions = AsyncMock(return_value=[])
    gs.get_pending_deals = AsyncMock(return_value=[])
    gs.dismiss_popup = AsyncMock(return_value="No popups")
    gs.get_world_congress = AsyncMock(
        return_value=SimpleNamespace(turns_until_next=10, is_in_session=False, resolutions=[])
    )
    gs._take_snapshot = AsyncMock(
        return_value=SimpleNamespace(
            turn=62,
            cities={},
            units={},
            stockpiles=None,
            gold=100,
            science=14,
            culture=15,
            faith=3,
        )
    )
    gs._diff_snapshots = MagicMock(return_value=[])
    gs._build_turn_report = MagicMock(
        side_effect=lambda tb, ta, *a, **k: f"Turn {tb} -> {ta}"
    )
    return gs


class TestMultiplayerEndTurn:
    @pytest.fixture(autouse=True)
    def _fast_sleep(self, monkeypatch):
        async def no_sleep(_):
            return None

        monkeypatch.setattr(asyncio, "sleep", no_sleep)

    def test_simultaneous_mp_waiting_on_human_returns_mp_waiting_not_hang(self):
        # Entry: T62 myActive=true; after ACTION_ENDTURN: T62 myActive=false, waiting on ruichenzhao(P0)
        conn = _ScriptedMpConn(
            [
                "MP_TURN|true|false|62|2|true|ruichenzhao(P0)",
                "MP_TURN|true|false|62|2|false|ruichenzhao(P0)",
            ]
        )
        gs = _make_mp_gamestate(conn)
        result = asyncio.run(et.execute_end_turn(gs))

        assert result.startswith("MP_WAITING:")
        assert "ruichenzhao(P0)" in result
        assert "HANG:" not in result
        assert gs._is_multiplayer is True
        assert gs._pending_end_turn is True
        assert gs._pending_end_turn_from == 62
        assert sum("ACTION_ENDTURN" in w for w in conn.writes) == 1
        assert not any("Network.SaveGame" in w for w in conn.writes)

        # Follow-up call while still waiting MUST NOT send duplicate ACTION_ENDTURN!
        result2 = asyncio.run(et.execute_end_turn(gs))
        assert result2.startswith("MP_WAITING:")
        assert sum("ACTION_ENDTURN" in w for w in conn.writes) == 1

    def test_sequential_mp_not_your_turn_sends_zero_end_turn_actions(self):
        conn = _ScriptedMpConn(["MP_TURN|true|false|62|2|false|ruichenzhao(P0)"])
        gs = _make_mp_gamestate(conn)
        result = asyncio.run(et.execute_end_turn(gs))

        assert result.startswith("MP_WAITING:")
        assert "ruichenzhao(P0)" in result
        assert not any("ACTION_ENDTURN" in w for w in conn.writes)

    def test_mp_turn_advance_skips_singleplayer_network_savegame(self, monkeypatch):
        conn = _ScriptedMpConn(
            [
                "MP_TURN|true|false|62|2|true|",
                "MP_TURN|true|false|63|2|true|",
            ]
        )
        gs = _make_mp_gamestate(conn)
        save_calls: list[str] = []

        async def record_save(_conn, name):
            save_calls.append(name)
            return f"Saved: {name}"

        monkeypatch.setattr(et, "save_game", record_save)
        result = asyncio.run(et.execute_end_turn(gs))

        assert result == "Turn 62 -> 63"
        assert gs._pending_end_turn is False
        assert save_calls == []  # Single-player 0_MCP_0063 save MUST be skipped in MP!


# ---------------------------------------------------------------------------
# Part 2: Multiplayer Lifecycle & Auto-Recover Protections
# ---------------------------------------------------------------------------


class TestMultiplayerLifecycleGuards:
    def test_save_game_skips_in_multiplayer(self):
        class MpConn:
            async def execute_write(self, lua, timeout=5.0):
                assert "IsAnyMultiplayer" in lua
                return ["SKIPPED|MULTIPLAYER"]

        res = asyncio.run(game_lifecycle.save_game(MpConn(), "0_MCP_0062"))
        assert res.startswith("Skipped:") and "multiplayer" in res.lower()

    def test_load_save_blocks_leave_game_in_multiplayer(self):
        class MpConn:
            async def execute_write(self, lua, timeout=5.0):
                assert "IsAnyMultiplayer" in lua
                return ["ERR:MULTIPLAYER_BLOCKED"]

        res = asyncio.run(game_lifecycle.load_save(MpConn(), 1))
        assert res.startswith("Error:") and "multiplayer" in res.lower()

    def test_load_game_save_aborts_immediately_in_multiplayer_without_restart(
        self, monkeypatch, tmp_path
    ):
        calls: list[str] = []

        async def bad_restart(*a):
            calls.append("restart_and_load")
            return "restarted"

        monkeypatch.setattr(game_launcher, "restart_and_load", bad_restart)
        monkeypatch.setattr(game_launcher, "SINGLE_SAVE_DIR", str(tmp_path))
        monkeypatch.setattr(game_launcher, "SAVE_DIR", str(tmp_path))
        (tmp_path / "AutoSave_0062.Civ6Save").touch()

        class MpConn:
            gamecore_index = 1

            async def execute_write(self, lua, timeout=5.0):
                assert "IsAnyMultiplayer" in lua
                return ["ERR:MULTIPLAYER_BLOCKED"]

        res = asyncio.run(game_lifecycle.load_game_save(MpConn(), "AutoSave_0062"))
        assert res.startswith("Error:") and "multiplayer" in res.lower()
        assert calls == []

    def test_destructive_server_tools_and_auto_recover_blocked_in_mp(self, monkeypatch):
        monkeypatch.setenv(AUTO_RECOVER_ENV, "1")
        monkeypatch.setattr(server.heartbeat, "write", lambda *a, **k: None)
        monkeypatch.setattr(server._logged, "_conn_errors", 0, raising=False)

        launcher_calls: list[str] = []

        async def _rec(name):
            launcher_calls.append(name)
            return name

        monkeypatch.setattr(game_launcher, "kill_game", lambda: _rec("kill"))
        monkeypatch.setattr(
            game_launcher, "load_save_from_menu", lambda s=None: _rec("menu")
        )
        monkeypatch.setattr(
            game_launcher, "restart_and_load", lambda s=None: _rec("restart")
        )

        gs = MagicMock()
        gs._is_multiplayer = True
        gs._hang_retry_active = False
        gs._end_turn_blocked = False
        gs._game_identity = None
        gs.conn = SimpleNamespace(gamecore_index=1)
        logger = MagicMock(_turn=62, log_error=AsyncMock(), log_tool_call=AsyncMock())
        app = SimpleNamespace(
            game=gs,
            logger=logger,
            spatial=MagicMock(record=AsyncMock()),
            camera=MagicMock(),
            watchdog=MagicMock(),
            map_capture=MagicMock(),
        )
        ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=app))

        assert "multiplayer" in asyncio.run(server.kill_game(ctx)).lower()
        assert "multiplayer" in asyncio.run(server.load_save_from_menu(ctx, "AutoSave_0062")).lower()
        assert "multiplayer" in asyncio.run(server.restart_and_load(ctx, "AutoSave_0062")).lower()

        # 6 consecutive connection errors in MP MUST NOT trigger auto-recover restart!
        async def fail_conn():
            raise ConnectionError("lost")

        for _ in range(6):
            asyncio.run(server._logged(ctx, "get_units", {}, fail_conn))

        assert launcher_calls == []
