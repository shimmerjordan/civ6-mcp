"""Tests for match archiving, turn time-travel, historical conversations, and storage management."""

from __future__ import annotations

import asyncio
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from civ_mcp.gui import config as gui_cfg
from civ_mcp.gui import storage
from civ_mcp.gui.pty_session import build_agy_launch_command
from civ_mcp.gui.server import GuiBackendState, create_gui_app
from civ_mcp.sources import logs, matches
from civ_mcp.sources.advisor import build_advisor_briefing
from test_gui import FakePtySession, FakeWindowBridge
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
        ok2, _ = matches.rename_archived_match(meta.match_id, "熟人局斯基泰·复盘", data_dir=ddir)
        assert ok2 is True
        listed = matches.list_archived_matches(ddir)
        assert len(listed) == 1 and listed[0].name == "熟人局斯基泰·复盘"

        # Hot-swap active context to archived match + Turn 10
        ctx = matches.ActiveAdvisorContext(match_id=meta.match_id, target_turn=10)
        matches.save_active_context(ctx, data_dir=ddir)
        eff_logs, eff_mid, eff_turn = matches.resolve_effective_context(data_dir=ddir, environ={})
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


class TestConversationsAndStorage:
    SAMPLE_AGY_LIST = """
Saved conversations: 3 (total 2.1 MB)

ID                                    SIZE      MODIFIED          STATUS  TITLE
a97a9266-dde1-4cda-b2f5-f7cebccd7fac  1.0 MB    2026-12-14 15:45  idle    Civ6 Multiplayer Advisor Briefing Analysis
1de3450a-7192-4bed-bcdb-5f600d2ffd7f  640.0 KB  2026-12-14 14:23  idle    分析 T62 希腊战争局势
c17a995a-724e-4662-99d2-bd6d1483c500  416.0 KB  2026-12-14 15:58  idle    (untitled)
"""

    def test_parse_conversations_and_pin_sorting(self, tmp_path):
        ddir = tmp_path / "Data"
        ok, _, _ = storage.save_session_meta(
            "1de3450a-7192-4bed-bcdb-5f600d2ffd7f",
            alias="斯基泰T62复盘",
            note="打赢紧急战争",
            match_id="match-1",
            pinned=True,
            data_dir=ddir,
        )
        assert ok is True

        parsed = storage.parse_agy_conversations_output(
            self.SAMPLE_AGY_LIST, storage.load_session_meta(ddir)
        )
        assert parsed["total_count"] == 3
        assert parsed["total_size"] == "2.1 MB"
        assert len(parsed["conversations"]) == 3
        # Pinned conversation floats to top
        first = parsed["conversations"][0]
        assert first["id"] == "1de3450a-7192-4bed-bcdb-5f600d2ffd7f"
        assert first["alias"] == "斯基泰T62复盘"
        assert first["match_id"] == "match-1"
        assert first["pinned"] is True

        # Resume CLI command includes --resume
        cmd = build_agy_launch_command(
            gui_cfg.GuiSettings(), resume_id="1de3450a-7192-4bed-bcdb-5f600d2ffd7f"
        )
        assert "--resume" in cmd and "1de3450a-7192-4bed-bcdb-5f600d2ffd7f" in cmd

    def test_storage_overview_clear_export_and_migrate(self, tmp_path):
        ddir = tmp_path / "DataA"
        sroot = tmp_path / "Saves"
        (ddir / "captures").mkdir(parents=True)
        (ddir / "captures" / "civ6_full.jpg").write_bytes(b"IMG" * 100)
        (ddir / "diary_rome_1.jsonl").write_text('{"turn":1}\n', encoding="utf-8")
        (sroot / "Single").mkdir(parents=True)
        (sroot / "Single" / "0_MCP_0001.Civ6Save").write_bytes(b"MCP")
        (sroot / "Single" / "MyRealSave.Civ6Save").write_bytes(b"KEEP")
        (sroot / "Multi" / "auto").mkdir(parents=True)
        (sroot / "Multi" / "auto" / "AutoSave_0062.Civ6Save").write_bytes(b"KEEP_MP")

        ldir = _build_synthetic_mp_logs(tmp_path / "Logs")
        matches.archive_current_match("TestMatch", logs_dir=ldir, saves_dir=sroot, data_dir=ddir)

        ov = storage.get_storage_overview(data_dir=ddir, saves_dir=sroot, include_agy=False)
        assert ov["buckets"]["matches"]["count"] == 1
        assert ov["buckets"]["captures"]["count"] == 1
        assert ov["buckets"]["mcp_autosaves"]["count"] == 1

        # Export ZIP backup contains archived match
        ok, _, zpath = storage.export_data_backup(data_dir=ddir)
        assert ok is True and zpath is not None and zpath.exists()
        with zipfile.ZipFile(zpath) as zf:
            assert any("match.json" in name for name in zf.namelist())

        # Clear safe buckets — NEVER deletes user's real saves or MP saves!
        assert storage.clear_storage_bucket("captures", data_dir=ddir, saves_dir=sroot)[0] is True
        assert list((ddir / "captures").glob("*")) == []
        assert storage.clear_storage_bucket("mcp_autosaves", data_dir=ddir, saves_dir=sroot)[0] is True
        assert not (sroot / "Single" / "0_MCP_0001.Civ6Save").exists()
        assert (sroot / "Single" / "MyRealSave.Civ6Save").exists()
        assert (sroot / "Multi" / "auto" / "AutoSave_0062.Civ6Save").exists()

        # Migrate data_dir copies matches cleanly
        ddir_b = tmp_path / "DataB"
        ok_m, _, new_p = storage.migrate_data_dir(str(ddir_b), copy_existing=True, old_dir=ddir)
        assert ok_m is True and new_p == ddir_b
        assert len(matches.list_archived_matches(ddir_b)) == 1


class TestGuiNewEndpoints:
    def test_matches_context_storage_and_resume_ws(self, tmp_path):
        ldir = _build_synthetic_mp_logs(tmp_path / "Logs")
        sroot = tmp_path / "Saves"
        ddir = tmp_path / "Data"
        _write_fake_save(sroot / "Multi" / "auto" / "AutoSave_0015.Civ6Save")

        created: list[FakePtySession] = []

        def factory(settings, **kw):
            sess = FakePtySession(settings, **kw)
            created.append(sess)
            return sess

        state = GuiBackendState(
            settings_path=tmp_path / "gui.json",
            data_dir=ddir,
            logs_dir=ldir,
            saves_dir=sroot,
            window_bridge=FakeWindowBridge(),
            token="tok",
            pty_factory=factory,
        )
        client = TestClient(create_gui_app(state))
        h = {"X-Gui-Token": "tok"}

        # 1. List & archive match (pure Chinese display name -> ASCII-safe match_id)
        r_arch = client.post("/api/matches/archive", headers=h, json={"name": "熟人局归档"})
        assert r_arch.status_code == 200 and r_arch.json()["ok"] is True
        mid = r_arch.json()["match"]["match_id"]
        assert mid.isascii()
        assert r_arch.json()["match"]["name"] == "熟人局归档"

        # Archived match briefing skips unrelated live AutoSave-Header
        arch_brief = asyncio.run(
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
        assert "AutoSave-Header" not in arch_brief
        assert f"Match={mid}" in arch_brief

        r_m = client.get("/api/matches", headers=h)
        assert r_m.status_code == 200
        assert len(r_m.json()["archived"]) == 1
        assert r_m.json()["active_turns"] == [10, 15]

        # 2. Hot-switch match & turn
        r_ctx = client.post("/api/context", headers=h, json={"match_id": mid, "target_turn": 10})
        assert r_ctx.status_code == 200
        assert r_ctx.json()["active_context"]["match_id"] == mid
        assert r_ctx.json()["active_context"]["target_turn"] == 10

        # 3. Conversation metadata save
        cid = "a97a9266-dde1-4cda-b2f5-f7cebccd7fac"
        r_meta = client.post(
            f"/api/conversations/{cid}/meta",
            headers=h,
            json={"alias": "战局复盘", "match_id": mid, "pinned": True},
        )
        assert r_meta.status_code == 200 and r_meta.json()["ok"] is True

        # 4. Storage export & clear
        r_exp = client.post("/api/storage/export", headers=h)
        assert r_exp.status_code == 200 and r_exp.json()["ok"] is True
        r_clr = client.post("/api/storage/clear", headers=h, json={"bucket": "exports"})
        assert r_clr.status_code == 200 and r_clr.json()["ok"] is True

        # 5. WebSocket restart with resume_id passes resume_id to PtySession
        with client.websocket_connect("/ws/terminal?token=tok&cols=90&rows=25&launch_agy=false") as ws:
            _ = ws.receive_json()
            ws.send_json({"type": "restart", "cols": 100, "rows": 30, "launch_agy": True, "resume_id": cid})
            msg = ws.receive_json()
            assert f"resume={cid}" in msg["data"]
            assert created[-1].resume_id == cid
