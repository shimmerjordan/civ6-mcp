"""Tests for local southbound FireTuner lock serialization, compact 6-tool pure
read-only advisor profile, turn-level caching, and the civ6_novice_advisor prompt.
"""

from __future__ import annotations

import asyncio

from mcp.server.mcpserver.exceptions import ToolError
import pytest

from civ_mcp.advisor_tools import (
    TurnAdvisorCache,
    _query_cities_detail,
    _query_diplomacy_and_city_states,
    _query_tech_civic_status,
    _query_turn_briefing,
    _query_units_and_threats,
)
from civ_mcp.connection import GameConnection
from civ_mcp.game_state import GameState
from civ_mcp.prompts import build_novice_advisor_prompt
from test_zero_mod_deep_sources import _build_framed_civ6save, _build_rich_mp_logs


class TestSouthboundLockAndTimeout:
    def test_concurrent_execute_read_serializes_connect_and_commands(self):
        conn = GameConnection(host="127.0.0.1", port=4318)
        connect_calls = 0
        active_execs = 0
        max_concurrent_execs = 0

        class _DummyWriter:
            def is_closing(self):
                return False

            def close(self):
                pass

            async def wait_closed(self):
                pass

        async def fake_connect_clean():
            nonlocal connect_calls
            connect_calls += 1
            await asyncio.sleep(0.015)
            conn.gamecore_index = 1
            conn.ingame_index = 2
            conn._writer = _DummyWriter()  # type: ignore[assignment]
            conn._reader = object()  # type: ignore[assignment]

        async def fake_locked_execute(state_idx, lua_code, timeout):
            nonlocal active_execs, max_concurrent_execs
            active_execs += 1
            max_concurrent_execs = max(max_concurrent_execs, active_execs)
            await asyncio.sleep(0.01)
            active_execs -= 1
            return [f"OK|{state_idx}|{lua_code}"]

        conn.connect = fake_connect_clean  # type: ignore[method-assign]
        conn._locked_execute = fake_locked_execute  # type: ignore[method-assign]

        async def run_10():
            return await asyncio.gather(*(conn.execute_read(f"q{i}") for i in range(10)))

        results = asyncio.run(run_10())
        assert len(results) == 10
        assert connect_calls == 1
        assert max_concurrent_execs == 1


class TestCompactAdvisorToolsAndCache:
    def test_cold_start_raises_explicit_tool_error(self, tmp_path):
        conn = GameConnection(host="127.0.0.1", port=1, connect_timeout=0.2)
        gs = GameState(conn)
        cache = TurnAdvisorCache()
        with pytest.raises(ToolError) as exc_info:
            asyncio.run(
                _query_turn_briefing(
                    gs,
                    cache,
                    logs_dir=tmp_path / "NoLogs",
                    saves_dir=tmp_path / "NoSaves",
                    data_dir=tmp_path / "NoData",
                )
            )
        assert "当前无法读取" in str(exc_info.value)

    def test_compact_tools_fallback_to_zero_mod_and_hit_turn_cache(self, tmp_path):
        ldir = _build_rich_mp_logs(tmp_path / "Logs")
        sroot = tmp_path / "Saves"
        ddir = tmp_path / "Data"
        _build_framed_civ6save(
            sroot / "Multi" / "auto" / "AutoSave_0086.Civ6Save",
            turn=86,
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

        conn = GameConnection(host="127.0.0.1", port=1, connect_timeout=0.1)
        gs = GameState(conn)
        cache = TurnAdvisorCache()

        b1 = asyncio.run(
            _query_turn_briefing(gs, cache, logs_dir=ldir, saves_dir=sroot, data_dir=ddir)
        )
        assert len(b1) <= 3800
        assert "Gelonus" in b1
        assert cache.misses == 1 and cache.hits == 0

        b2 = asyncio.run(
            _query_turn_briefing(gs, cache, logs_dir=ldir, saves_dir=sroot, data_dir=ddir)
        )
        assert b2 == b1
        assert cache.hits == 1

        b3 = asyncio.run(
            _query_turn_briefing(
                gs, cache, force_refresh=True, logs_dir=ldir, saves_dir=sroot, data_dir=ddir
            )
        )
        assert b3 == b1
        assert cache.hits == 1

        cities_txt = asyncio.run(
            _query_cities_detail(gs, cache, logs_dir=ldir, saves_dir=sroot, data_dir=ddir)
        )
        assert "Pokrovka" in cities_txt and "Gelonus" in cities_txt

        tech_txt = asyncio.run(
            _query_tech_civic_status(gs, cache, logs_dir=ldir, saves_dir=sroot, data_dir=ddir)
        )
        assert "Metal Casting" in tech_txt and "Naval Tradition" in tech_txt

        diplo_txt = asyncio.run(
            _query_diplomacy_and_city_states(gs, cache, logs_dir=ldir, saves_dir=sroot, data_dir=ddir)
        )
        assert "Valletta" in diplo_txt

        units_txt = asyncio.run(
            _query_units_and_threats(gs, cache, logs_dir=ldir, saves_dir=sroot, data_dir=ddir)
        )
        assert "Courser" in units_txt

    def test_novice_advisor_prompt_contains_3_part_structure(self):
        prompt = build_novice_advisor_prompt("第 1 回合怎么坐城？")
        assert "本回合 Top 3 具体行动指令" in prompt
        assert "背后的《文明 6》机制解释" in prompt
        assert "未来 5～10 回合的短期目标" in prompt
        assert "第 1 回合怎么坐城？" in prompt
