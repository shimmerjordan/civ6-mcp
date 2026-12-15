"""Tests for the resizable, always-on-top Advisor Companion GUI & embedded PTY."""

from __future__ import annotations

import queue
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from civ_mcp.auth import build_transport_security
from civ_mcp.gui import config as gui_cfg
from civ_mcp.gui import storage as gui_storage
from civ_mcp.gui.http_mcp_manager import (
    compute_local_mcp_urls,
    find_free_local_port,
    get_available_bind_hosts,
)
from civ_mcp.gui.pty_session import (
    PtySession,
    build_agy_launch_command,
    build_cli_launch_command,
    build_gemini_launch_command,
    build_shell_argv,
)
from civ_mcp.gui.server import GuiBackendState, WindowBridge, create_gui_app
from civ_mcp.sources.gemini_delegate import build_gemini_headless_cmd


class FakeWindowBridge(WindowBridge):
    def __init__(self) -> None:
        self.calls: list[tuple[bool, float]] = []

    def apply_window_prefs(self, *, always_on_top: bool, opacity: float) -> None:
        self.calls.append((always_on_top, opacity))


class FakePtySession:
    """In-memory stand-in for PtySession so WebSocket tests never spawn real shells."""

    def __init__(
        self,
        settings,
        *,
        rows: int = 30,
        cols: int = 100,
        launch_agy: bool = False,
        cli_provider: str | None = None,
        resume_id: str | None = None,
    ):
        self.settings = settings
        self.rows = rows
        self.cols = cols
        self.launch_agy = launch_agy
        self.cli_provider = cli_provider or getattr(settings, "cli_provider", "agy")
        self.resume_id = resume_id
        self.written: list[str] = []
        self.resizes: list[tuple[int, int]] = []
        self.closed = False
        self._alive = False
        self._out: queue.Queue[str] = queue.Queue()

    def start(self) -> None:
        self._alive = True
        rid_s = f" resume={self.resume_id}" if self.resume_id else ""
        prov_s = f" prov={self.cli_provider}" if self.cli_provider != "agy" else ""
        self._out.put(f"READY launch_agy={self.launch_agy}{prov_s}{rid_s} {self.cols}x{self.rows}\r\n")

    def is_alive(self) -> bool:
        return self._alive and not self.closed

    def read_chunk(self, size: int = 4096) -> str:
        if self.closed:
            return ""
        try:
            return self._out.get(timeout=0.05)
        except queue.Empty:
            return ""

    def write(self, data: str) -> None:
        self.written.append(data)
        self._out.put(f"ECHO:{data}")

    def resize(self, cols: int, rows: int) -> None:
        self.cols, self.rows = cols, rows
        self.resizes.append((cols, rows))

    def close(self) -> None:
        self.closed = True
        self._alive = False


class TestGuiConfig:
    def test_settings_clamping_and_persistence(self, tmp_path):
        path = tmp_path / "gui_settings.json"
        s = gui_cfg.GuiSettings(
            always_on_top=False,
            opacity=0.1,  # clamped to 0.40
            width=100,  # clamped to 460
            height=9999,  # clamped to 2160
            font_size=40,  # clamped to 24
            read_only=True,
            log_scope="INVALID",  # falls back to fair
            local_player="  玩家小明  ",
            agy_model="gemini-4-neon-high",
            agy_effort="XHIGH",
        )
        assert s.opacity == 0.40
        assert s.width == 460
        assert s.height == 2160
        assert s.font_size == 24
        assert s.log_scope == "fair"
        assert s.local_player == "玩家小明"
        assert s.agy_effort == "xhigh"

        gui_cfg.save_settings(s, path)
        assert [p.name for p in tmp_path.iterdir()] == ["gui_settings.json"]
        loaded = gui_cfg.load_settings(path)
        assert loaded.to_dict() == s.to_dict()

    def test_build_agy_mcp_add_args_readonly_and_full(self):
        s = gui_cfg.GuiSettings(
            read_only=True,
            log_scope="fair",
            local_player="scythia",
            mcp_server_name="civ6",
            working_dir=r"F:\Games\civ6-mcp",
        )
        cmd = gui_cfg.build_agy_mcp_add_args(s, agy_bin="agy.exe")
        assert cmd[:3] == ["agy.exe", "mcp", "add"]
        assert "CIV_MCP_READ_ONLY=1" in cmd
        assert "CIV_MCP_LOG_SCOPE=fair" in cmd
        assert "CIV_MCP_LOCAL_PLAYER=scythia" in cmd
        assert cmd[-5:] == ["--", "uv", "run", "--directory", s.working_dir] or cmd[-6:] == [
            "--",
            "uv",
            "run",
            "--directory",
            s.working_dir,
            "civ-mcp",
        ]

        s_full = gui_cfg.GuiSettings(read_only=False, log_scope="all", local_player="")
        cmd_full = gui_cfg.build_agy_mcp_add_args(s_full, agy_bin="agy.exe")
        assert "CIV_MCP_READ_ONLY=1" not in cmd_full
        assert "CIV_MCP_LOG_SCOPE=all" in cmd_full

    def test_build_agy_launch_and_shell_argv(self):
        # Default agy_mode is 'turbo' -> auto-approves tool calls via --dangerously-skip-permissions
        s = gui_cfg.GuiSettings(agy_model="gemini-4-hydrogen-high", agy_effort="high")
        assert s.agy_mode == "turbo"
        cmd = build_agy_launch_command(s)
        assert "--dangerously-skip-permissions" in cmd
        assert "--model" in cmd and "gemini-4-hydrogen-high" in cmd
        assert "--effort" in cmd and "high" in cmd

        argv = build_shell_argv(s, launch_agy=True)
        assert any("--dangerously-skip-permissions" in part for part in argv)
        assert any("gemini-4-hydrogen-high" in part for part in argv)

        # Explicit non-turbo mode uses --mode and omits --dangerously-skip-permissions
        s_auto = gui_cfg.GuiSettings(agy_mode="auto")
        cmd_auto = build_agy_launch_command(s_auto, resume_id="abc-123")
        assert "--dangerously-skip-permissions" not in cmd_auto
        assert "--mode" in cmd_auto and "auto" in cmd_auto
        assert "--resume" in cmd_auto and "abc-123" in cmd_auto

        # Empty string falls back to agy CLI default (no mode flags)
        s_def = gui_cfg.GuiSettings(agy_mode="")
        assert s_def.agy_mode == ""
        cmd_def = build_agy_launch_command(s_def)
        assert "--dangerously-skip-permissions" not in cmd_def
        assert "--mode" not in cmd_def

    def test_gemini_cli_launch_mcp_sync_sessions_and_delegation(self):
        # 1. Gemini CLI launch command (Turbo -> --yolo --skip-trust, separate gemini_model)
        s_gem = gui_cfg.GuiSettings(
            cli_provider="gemini",
            agy_mode="turbo",
            gemini_model="gemini-2.5-pro",
            local_player="scythia",
        )
        cmd_gem = build_gemini_launch_command(s_gem, resume_id="latest")
        assert "gemini" in cmd_gem
        assert "--yolo" in cmd_gem
        assert "--skip-trust" in cmd_gem
        assert "--model" in cmd_gem and "gemini-2.5-pro" in cmd_gem
        assert "--resume" in cmd_gem and "latest" in cmd_gem
        assert build_cli_launch_command(s_gem) == build_gemini_launch_command(s_gem)

        # Non-turbo Gemini mode uses --approval-mode auto_edit
        s_auto = gui_cfg.GuiSettings(cli_provider="gemini", agy_mode="auto")
        cmd_auto = build_gemini_launch_command(s_auto)
        assert "--yolo" not in cmd_auto
        assert "--approval-mode" in cmd_auto and "auto_edit" in cmd_auto

        # 2. Gemini MCP add command includes -s user --trust --no-sync
        mcp_cmd = gui_cfg.build_gemini_mcp_add_args(s_gem, gemini_bin="gemini.cmd")
        assert mcp_cmd[:5] == ["gemini.cmd", "mcp", "add", "-s", "user"]
        assert "--trust" in mcp_cmd
        assert "CIV_MCP_READ_ONLY=1" in mcp_cmd
        assert "--no-sync" in mcp_cmd

        # 3. Gemini session parser
        sample = (
            "Available sessions for this project (2):\n"
            "  1. Scythia T86 build review (2 hours ago) [a1b2c3d4-1111-2222-3333-444455556666]\n"
            "  2. Endgame war plan (1 day ago) [b2c3d4e5-1111-2222-3333-444455556666]\n"
        )
        parsed = gui_storage.parse_gemini_sessions_output(sample)
        assert parsed["total_count"] == 2
        assert parsed["conversations"][0]["resume_arg"] == "1"
        assert parsed["conversations"][0]["provider"] == "gemini"

        # 4. Headless delegation command
        h_cmd = build_gemini_headless_cmd("Analyze T86", gemini_bin="gemini.cmd", model="gemini-3.5-flash")
        assert h_cmd[0] == "gemini.cmd" and "-p" in h_cmd and "Analyze T86" in h_cmd
        assert "--model" in h_cmd and "gemini-3.5-flash" in h_cmd
        assert "__none__" in h_cmd

    def test_install_observer_mod_copies_files(self, tmp_path):
        repo_root = Path(__file__).resolve().parents[1]
        mods_dir = tmp_path / "Mods"
        ok, msg = gui_cfg.install_observer_mod(repo_dir=repo_root, mods_dir=mods_dir)
        assert ok is True, msg
        assert (mods_dir / "civ6_mcp_observer" / "civ6_mcp_observer.modinfo").exists()
        assert (mods_dir / "civ6_mcp_observer" / "Civ6McpObserver.lua").exists()


class TestGuiServerAndWebSocket:
    def _make_client(self, tmp_path):
        bridge = FakeWindowBridge()
        created: list[FakePtySession] = []

        def factory(settings, **kw):
            sess = FakePtySession(settings, **kw)
            created.append(sess)
            return sess

        state = GuiBackendState(
            settings_path=tmp_path / "gui.json",
            window_bridge=bridge,
            token="test-secret-token",
            pty_factory=factory,
        )
        app = create_gui_app(state)
        return TestClient(app), bridge, state, created

    def test_index_and_vendored_xterm_assets(self, tmp_path):
        client, _, _, _ = self._make_client(tmp_path)
        r = client.get("/")
        assert r.status_code == 200
        assert "test-secret-token" in r.text
        assert "/static/vendor/xterm.js" in r.text

        for asset in ("xterm.js", "xterm.css", "addon-fit.js"):
            ar = client.get(f"/static/vendor/{asset}")
            assert ar.status_code == 200
            assert len(ar.content) > 500

    def test_api_token_enforced_and_window_prefs_applied(self, tmp_path):
        client, bridge, _, _ = self._make_client(tmp_path)
        assert client.get("/api/config").status_code == 403
        assert client.get("/api/config", headers={"X-Gui-Token": "wrong"}).status_code == 403

        headers = {"X-Gui-Token": "test-secret-token"}
        r = client.post(
            "/api/config",
            headers=headers,
            json={"always_on_top": False, "opacity": 0.82, "local_player": "玩家小明"},
        )
        assert r.status_code == 200
        data = r.json()
        assert data["settings"]["always_on_top"] is False
        assert data["settings"]["opacity"] == pytest.approx(0.82)
        assert data["settings"]["local_player"] == "玩家小明"
        assert bridge.calls == [(False, pytest.approx(0.82))]

    def test_terminal_websocket_io_resize_and_restart(self, tmp_path):
        client, _, _, created = self._make_client(tmp_path)
        with client.websocket_connect(
            "/ws/terminal?token=test-secret-token&cols=90&rows=25&launch_agy=false"
        ) as ws:
            msg = ws.receive_json()
            assert msg["type"] == "output"
            assert "READY launch_agy=False 90x25" in msg["data"]

            ws.send_json({"type": "resize", "cols": 120, "rows": 40})
            ws.send_json({"type": "input", "data": "agy --version\r"})
            echo = ws.receive_json()
            assert echo["type"] == "output"
            assert "ECHO:agy --version\r" in echo["data"]
            assert created[0].resizes == [(120, 40)]

            # Restart with launch_agy=True closes session 0 and spawns session 1
            ws.send_json({"type": "restart", "cols": 110, "rows": 35, "launch_agy": True})
            msg2 = ws.receive_json()
            assert "READY launch_agy=True 110x35" in msg2["data"]
            assert created[0].closed is True

            # Restart switching provider to 'gemini' passes cli_provider='gemini'
            ws.send_json({"type": "restart", "cols": 110, "rows": 35, "launch_agy": True, "provider": "gemini"})
            msg3 = ws.receive_json()
            assert "prov=gemini" in msg3["data"]
            assert created[-1].cli_provider == "gemini"

        assert created[-1].closed is True


class TestGuiLocalHttpMcpController:
    def test_sanitize_local_bind_host_and_transport_security(self):
        # Accepts loopback, LAN IPs, and 0.0.0.0; rejects public URLs/hostnames
        assert gui_cfg.sanitize_local_bind_host("127.0.0.1") == "127.0.0.1"
        assert gui_cfg.sanitize_local_bind_host("192.168.1.42") == "192.168.1.42"
        assert gui_cfg.sanitize_local_bind_host("0.0.0.0") == "0.0.0.0"
        assert gui_cfg.sanitize_local_bind_host("https://evil.example.com") == "127.0.0.1"
        assert gui_cfg.sanitize_local_bind_host("public.domain.com") == "127.0.0.1"

        # Settings clamping for local HTTP MCP fields
        s = gui_cfg.GuiSettings(
            mcp_profile="compact",
            read_only=False,  # compact forces read_only=True
            http_mcp_host="192.168.1.42",
            http_mcp_port=80,  # clamped to 1024
            http_mcp_profile="INVALID",  # falls back to compact
            http_mcp_auth=False,
        )
        assert s.read_only is True
        assert s.mcp_profile == "compact"
        assert s.http_mcp_host == "192.168.1.42"
        assert s.http_mcp_port == 1024
        assert s.http_mcp_profile == "compact"

        # Transport security allows bound LAN IP and its origins
        sec = build_transport_security(host="192.168.1.42")
        assert "192.168.1.42:*" in sec.allowed_hosts
        assert "http://192.168.1.42:*" in sec.allowed_origins

        # Presets and URL computation
        presets = get_available_bind_hosts()
        assert presets[0]["value"] == "127.0.0.1"
        assert any(p["value"] == "0.0.0.0" for p in presets)
        urls = compute_local_mcp_urls("192.168.1.42", 8765)
        assert urls["primary_mcp_url"] == "http://192.168.1.42:8765/mcp"
        assert urls["is_loopback_only"] is False
        assert "httpUrl" in urls["gemini_config_json"]

    def test_gui_local_http_mcp_start_probe_oauth_restart_and_stop(self, tmp_path):
        """Real end-to-end local IP + port HTTP MCP lifecycle managed by the GUI backend."""
        state = GuiBackendState(
            settings_path=tmp_path / "gui.json",
            token="test-secret-token",
        )
        app = create_gui_app(state)
        client = TestClient(app)
        headers = {"X-Gui-Token": "test-secret-token"}
        port = find_free_local_port("127.0.0.1", 18765)

        try:
            # HTML contains the local HTTP MCP configuration controls
            html = client.get("/").text
            assert "localHttpMcpCard" in html
            assert "httpHostInput" in html
            assert "httpPortInput" in html

            # Free-port helper endpoint works
            fp = client.get(f"/api/http-mcp/free-port?host=127.0.0.1&start_port={port}", headers=headers)
            assert fp.status_code == 200
            assert 1024 <= fp.json()["port"] <= 65535

            # 1. Start in direct local mode (127.0.0.1 + port, no OAuth, compact 6 tools)
            start_res = client.post(
                "/api/http-mcp/start",
                headers=headers,
                json={
                    "http_mcp_host": "127.0.0.1",
                    "http_mcp_port": port,
                    "http_mcp_profile": "compact",
                    "http_mcp_auth": False,
                },
            )
            assert start_res.status_code == 200
            st = start_res.json()
            assert st["ok"] is True, st
            assert st["running"] is True
            assert st["primary_mcp_url"] == f"http://127.0.0.1:{port}/mcp"
            assert st["tool_count"] == 6
            assert st["auth_enabled"] is False

            # 2. Active MCP probe verifies real JSON-RPC initialize + tools/list
            probe_res = client.post("/api/http-mcp/test", headers=headers)
            assert probe_res.status_code == 200
            pr = probe_res.json()
            assert pr["ok"] is True, pr
            assert "get_turn_briefing" in pr["tools"]
            assert len(pr["tools"]) == 6

            # 3. Restart with local OAuth passcode protection enabled
            restart_res = client.post(
                "/api/http-mcp/restart",
                headers=headers,
                json={
                    "http_mcp_host": "127.0.0.1",
                    "http_mcp_port": port,
                    "http_mcp_profile": "compact",
                    "http_mcp_auth": True,
                    "http_mcp_passcode": "LocalPass!2026",
                },
            )
            assert restart_res.status_code == 200
            st2 = restart_res.json()
            assert st2["ok"] is True, st2
            assert st2["running"] is True
            assert st2["auth_enabled"] is True
            assert st2["passcode"] == "LocalPass!2026"

            # Probe in OAuth mode verifies metadata=200 & unauth /mcp=401
            probe2 = client.post("/api/http-mcp/test", headers=headers).json()
            assert probe2["ok"] is True, probe2

            # 4. Stop cleanly terminates process
            stop_res = client.post("/api/http-mcp/stop", headers=headers)
            assert stop_res.status_code == 200
            assert stop_res.json()["running"] is False
        finally:
            state.close_all_sessions()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ConPTY smoke test")
def test_real_windows_conpty_runs_powershell_and_agy():
    """Verify real Windows ConPTY spawns PowerShell with UTF-8 + agy on PATH."""
    pytest.importorskip("winpty")
    settings = gui_cfg.GuiSettings()
    sess = PtySession(settings, rows=24, cols=100, launch_agy=False)
    sess.start()
    try:
        sess.write("echo 'CIV6_CONPTY_OK'; agy --version; exit\r")
        buf = ""
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline and "CIV6_CONPTY_OK" not in buf:
            chunk = sess.read_chunk(4096)
            if chunk:
                buf += chunk
            else:
                time.sleep(0.05)
        assert "CIV6_CONPTY_OK" in buf
    finally:
        sess.close()
