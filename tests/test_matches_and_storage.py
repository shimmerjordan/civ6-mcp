"""Tests for match archiving and turn time-travel, and the control panel's match page.

Conversation and storage management are tested in test_mentor_advisor.py.
"""

from __future__ import annotations

import asyncio

from civ_mcp.mentor.advisor import matches as panel_matches
from civ_mcp.sources import logs, matches
from civ_mcp.sources.advisor import build_advisor_briefing
from test_multiplayer_advisor import _build_synthetic_mp_logs, _write_fake_save


class TestTurnTimeTravel:
    def test_as_of_turn_filters_all_tables_without_future_spoilers(self, tmp_path):
        ldir = _build_synthetic_mp_logs(tmp_path / "Logs")
        sroot = tmp_path / "Saves"
        _write_fake_save(sroot / "Multi" / "auto" / "AutoSave_0015.Civ6Save")

        # Full snapshot is at T15 (Scythia Sci +12, Gold 360, Deal #1001 at T12, War at T14, Combat at T15)
        snap10 = logs.read_log_telemetry(
            logs_dir=ldir, player_hint="ClientPlayer", as_of_turn=10
        )
        assert snap10.latest_turn == 10
        assert snap10.available_turns == (10, 15)
        assert snap10.as_of_turn == 10
        assert snap10.stats_by_turn[10]["CIVILIZATION_SCYTHIA"].gold_balance == 90
        assert 15 not in snap10.stats_by_turn
        # Future events (T12 deal, T14 war/boost, T15 combat) MUST NOT leak into T10!
        assert snap10.deals == []
        assert snap10.combats == []
        assert snap10.boosts == []
        assert all(ev.turn <= 10 for ev in snap10.diplomacy_events)

        brief10 = asyncio.run(
            build_advisor_briefing(
                player="ClientPlayer",
                scope="fair",
                turn=10,
                logs_dir=ldir,
                saves_dir=sroot,
                mods_dir=tmp_path / "Mods",
                skip_tuner=True,
            )
        )
        assert "Turn 10" in brief10
        assert "Time-Travel T10" in brief10
        assert "Sci +10" in brief10
        assert "Formal War" not in brief10  # happened at T14!


class TestMatchArchiveAndHotSwap:
    def test_archive_switch_rename_and_delete_match(self, tmp_path):
        ldir = _build_synthetic_mp_logs(tmp_path / "Logs")
        sroot = tmp_path / "Saves"
        ddir = tmp_path / "Data"
        _write_fake_save(sroot / "Multi" / "auto" / "AutoSave_0015.Civ6Save")
        _write_fake_save(sroot / "Multi" / "auto" / "prev" / "AutoSave_0142.Civ6Save")

        ok, msg, meta = matches.archive_current_match(
            "熟人局斯基泰",
            notes="和朋友开黑第一局",
            logs_dir=ldir,
            saves_dir=sroot,
            data_dir=ddir,
        )
        assert ok is True, msg
        assert meta is not None
        assert meta.min_turn == 10 and meta.max_turn == 15
        assert meta.available_turns == [10, 15]

        # Rename archived match
        ok2, _ = matches.rename_archived_match(
            meta.match_id, "熟人局斯基泰·复盘", data_dir=ddir
        )
        assert ok2 is True
        listed = matches.list_archived_matches(ddir)
        assert len(listed) == 1 and listed[0].name == "熟人局斯基泰·复盘"

        # Hot-swap active context to archived match + Turn 10
        ctx = matches.ActiveAdvisorContext(match_id=meta.match_id, target_turn=10)
        matches.save_active_context(ctx, data_dir=ddir)
        eff_logs, eff_mid, eff_turn = matches.resolve_effective_context(
            data_dir=ddir, environ={}
        )
        assert eff_mid == meta.match_id
        assert eff_turn == 10
        assert eff_logs == ddir / "matches" / meta.match_id / "logs"

        # Save campaign grouping finds Multi/auto and Multi/auto/prev
        groups = matches.group_saves_by_campaign(sroot)
        cats = {g["category"] for g in groups}
        assert {"multi_auto", "multi_prev"}.issubset(cats)

        # Delete resets active_context cleanly back to live
        ok3, _ = matches.delete_archived_match(meta.match_id, data_dir=ddir)
        assert ok3 is True
        assert matches.list_archived_matches(ddir) == []
        assert matches.load_active_context(data_dir=ddir, environ={}).match_id == "live"


class TestPanelMatchPage:
    def test_archive_switch_turn_rename_and_delete(self, tmp_path, monkeypatch):
        ldir = _build_synthetic_mp_logs(tmp_path / "Logs")
        sroot = tmp_path / "Saves"
        ddir = tmp_path / "Data"
        _write_fake_save(sroot / "Multi" / "auto" / "AutoSave_0015.Civ6Save")
        monkeypatch.setenv("CIV_MCP_DATA_DIR", str(ddir))
        monkeypatch.setenv("CIV_MCP_SAVES_DIR", str(sroot))

        view = panel_matches.matches_view(ldir, player_hint="ClientPlayer")
        assert view["context"]["match_id"] == "live" and view["turns"] == [10, 15]
        assert view["live"]["available"] and view["live"]["latest_turn"] == 15
        assert view["archived"] == []

        # A Chinese name gets an ASCII-safe id
        result = panel_matches.archive(ldir, "熟人局归档")
        mid = result["match"]["match_id"]
        assert mid.isascii() and result["match"]["name"] == "熟人局归档"

        # The archived match's briefing does not use the live save
        brief = asyncio.run(
            build_advisor_briefing(
                player="ClientPlayer",
                scope="fair",
                match_id=mid,
                turn=10,
                saves_dir=sroot,
                mods_dir=tmp_path / "Mods",
                data_dir=ddir,
                skip_tuner=True,
            )
        )
        assert "AutoSave-Header" not in brief and f"Match={mid}" in brief

        switched = panel_matches.set_context(ldir, match_id=mid, target_turn=10)
        assert switched["context"]["match_id"] == mid
        assert switched["context"]["target_turn"] == 10 and switched["turns"] == [
            10,
            15,
        ]
        assert (
            matches.load_active_context(environ={}).match_id == mid
        )  # what the MCP server reads
        back = panel_matches.set_context(ldir, reset_turn=True)
        assert back["context"]["target_turn"] is None

        assert panel_matches.rename(mid, "改名了")
        assert panel_matches.matches_view(ldir)["archived"][0]["name"] == "改名了"
        panel_matches.delete(mid)
        assert panel_matches.matches_view(ldir)["context"]["match_id"] == "live"

    def test_tuner_detail_is_in_words(self):
        from civ_mcp.sources.tuner_probe import TunerProbeResult

        closed = TunerProbeResult(
            reachable=False, reason="TCP 127.0.0.1:4318 not open (...)"
        )
        assert panel_matches.tuner_detail(closed).startswith("没有连上")
        in_game = TunerProbeResult(
            reachable=True,
            in_game=True,
            turn=42,
            civ_type="CIVILIZATION_SCYTHIA",
            is_turn_active=True,
        )
        assert (
            panel_matches.tuner_detail(in_game)
            == "第 42 回合（CIVILIZATION_SCYTHIA），轮到你"
        )
        menu = TunerProbeResult(
            reachable=True, reason="Connected to FireTuner, but ..."
        )
        assert "还没读到对局" in panel_matches.tuner_detail(menu)
        past = TunerProbeResult(
            reachable=False, reason="Skipped (historical match/turn view)"
        )
        assert panel_matches.tuner_detail(past) == "看归档对局或以前的回合时不用它"
