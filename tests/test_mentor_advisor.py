"""Tests for the control panel's agy advisor, models page and tools folder.

No test starts agy, opens a window, reads the real keyring or touches the real
data folder: agy is faked, the data folder is a temporary one.
"""

from __future__ import annotations

import json
import queue
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from civ_mcp.mentor import config as mc
from civ_mcp.mentor.advisor import agy
from civ_mcp.mentor.advisor import storage
from civ_mcp.mentor.advisor.terminal import PtySession, TerminalManager
from civ_mcp.mentor.gui import controller as ctl

# ---------------------------------------------------------------------------
# agy command lines
# ---------------------------------------------------------------------------


def _cfg(**advisor) -> mc.MentorConfig:
    return mc.merge_settings(mc.MentorConfig(), {"advisor": advisor} if advisor else {})


def test_agy_args_follow_the_advisor_settings():
    assert agy.agy_args(_cfg()) == [
        "--dangerously-skip-permissions"
    ]  # turbo by default
    args = agy.agy_args(
        _cfg(agy_mode="auto", agy_model="gemini-4-hydrogen-high", agy_effort="high"),
        resume_id="1de3450a-7192-4bed-bcdb-5f600d2ffd7f",
    )
    assert args == [
        "--mode",
        "auto",
        "--resume",
        "1de3450a-7192-4bed-bcdb-5f600d2ffd7f",
        "--model",
        "gemini-4-hydrogen-high",
        "--effort",
        "high",
    ]
    assert agy.agy_args(_cfg(agy_mode="")) == []  # agy's own default
    with pytest.raises(ValueError, match="会话"):
        agy.agy_args(_cfg(), resume_id="x; Remove-Item")
    bad = _cfg()
    bad.advisor.agy_model = "m'; calc; '"
    with pytest.raises(ValueError, match="模型"):
        agy.agy_args(bad)


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell command line")
def test_terminal_argv_quotes_for_powershell():
    argv = agy.terminal_argv(
        _cfg(), start_agy=True, agy=r"C:\Program Files\agy\agy.exe"
    )
    assert argv[:4] == ["powershell.exe", "-NoLogo", "-NoExit", "-Command"]
    assert argv[4].startswith(agy.UTF8_INIT)
    assert argv[4].endswith(
        r"; & 'C:\Program Files\agy\agy.exe' '--dangerously-skip-permissions'"
    )
    shell_only = agy.terminal_argv(_cfg(), start_agy=False)
    assert shell_only[4] == agy.UTF8_INIT
    assert agy.ps_quote("it's") == "'it''s'"


def test_mcp_registration_uses_this_program(monkeypatch, tmp_path):
    monkeypatch.setenv("CIV_MCP_DATA_DIR", str(tmp_path))
    cfg = mc.merge_settings(
        mc.MentorConfig(),
        {"game": {"local_player": "scythia"}, "advisor": {"mcp_server_name": "civ6"}},
    )
    cmd = agy.build_mcp_add_args(cfg, "agy.exe")
    assert cmd[:3] == ["agy.exe", "mcp", "add"]
    envs = [cmd[i + 1] for i, part in enumerate(cmd) if part == "--env"]
    assert "CIV_MCP_READ_ONLY=1" in envs and "CIV_MCP_LOG_SCOPE=fair" in envs
    assert "CIV_MCP_LOCAL_PLAYER=scythia" in envs
    assert f"CIV_MCP_DATA_DIR={tmp_path}" in envs
    tail = cmd[cmd.index("civ6") :]
    assert tail[1] == "--" and tail[-4:] == ["-m", "civ_mcp", "--profile", "readonly"]

    full = mc.merge_settings(
        cfg, {"advisor": {"mcp_profile": "full", "log_scope": "all"}}
    )
    envs = agy.mcp_env(full)
    assert "CIV_MCP_READ_ONLY" not in envs and envs["CIV_MCP_LOG_SCOPE"] == "all"

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\CivMentor\CivMentor.exe")
    assert agy.mcp_server_command("compact") == [
        r"C:\CivMentor\CivMentor.exe",
        "mcp",
        "--profile",
        "compact",
    ]


def test_augmented_env_drops_pyinstaller_variables_and_finds_agy():
    base = {
        "PATH": r"C:\Windows",
        "_PYI_APPLICATION_HOME_DIR": r"C:\x",
        "_MEIPASS2": r"C:\y",
    }
    env = agy.augmented_env(r"C:\tools\agy\agy.exe", base)
    assert (
        env["PATH"].split(";" if sys.platform == "win32" else ":")[0] == r"C:\tools\agy"
    )
    assert not any(k.startswith("_PYI_") or k == "_MEIPASS2" for k in env)
    assert env["TERM"] == "xterm-256color" and env["PYTHONIOENCODING"] == "utf-8"
    assert base["PATH"] == r"C:\Windows"  # the caller's mapping is not changed


def test_parse_models_and_mask_email():
    out = "gemini-4-neon-high\tGemini 4 Neon (High)\nnot a model line\n\nplain-id\n"
    assert agy.parse_models(out) == [
        ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
        ("plain-id", "plain-id"),
    ]
    assert (
        agy.mask_email("Logged in as alice.smith@example.com (Pro)")
        == "Logged in as a***@e***.com (Pro)"
    )


SAMPLE_AGY_LIST = """
Saved conversations: 3 (total 2.1 MB)

ID                                    SIZE      MODIFIED          STATUS  TITLE
a97a9266-dde1-4cda-b2f5-f7cebccd7fac  1.0 MB    2026-12-14 15:45  idle    Civ6 Multiplayer Advisor Briefing Analysis
1de3450a-7192-4bed-bcdb-5f600d2ffd7f  640.0 KB  2026-12-14 14:23  idle    分析 T62 希腊战争局势
c17a995a-724e-4662-99d2-bd6d1483c500  416.0 KB  2026-12-14 15:58  idle
"""


def test_conversations_parse_with_notes_and_pins(monkeypatch, tmp_path):
    monkeypatch.setenv("CIV_MCP_DATA_DIR", str(tmp_path))
    agy.save_conversation_meta(
        "1de3450a-7192-4bed-bcdb-5f600d2ffd7f",
        alias="斯基泰T62复盘",
        note="打赢紧急战争",
        match_id="match-1",
        pinned=True,
    )
    assert (tmp_path / "session_meta.json").is_file()
    parsed = agy.parse_conversations(SAMPLE_AGY_LIST, agy.load_conversation_meta())
    assert parsed["total_count"] == 3 and parsed["total_size"] == "2.1 MB"
    first = parsed["conversations"][0]
    assert first["id"] == "1de3450a-7192-4bed-bcdb-5f600d2ffd7f"  # pinned first
    assert first["alias"] == "斯基泰T62复盘" and first["match_id"] == "match-1"
    assert first["pinned"] is True
    assert parsed["conversations"][-1]["title"] == "（无标题）"
    with pytest.raises(ValueError):
        agy.save_conversation_meta("../../etc", alias="x")


def test_clean_conversations_checks_its_arguments(monkeypatch):
    monkeypatch.setattr(agy, "find_agy", lambda cfg: "agy.exe")
    calls: list[list[str]] = []
    monkeypatch.setattr(
        agy,
        "_run",
        lambda cfg, argv, timeout: (
            calls.append(argv)
            or SimpleNamespace(returncode=0, stdout="done", stderr="")
        ),
    )
    cfg = mc.MentorConfig()
    with pytest.raises(ValueError, match="时间写法"):
        agy.clean_conversations(cfg, [], older_than="7 days")
    with pytest.raises(ValueError, match="指定"):
        agy.clean_conversations(cfg, [])
    assert calls == []
    assert agy.clean_conversations(cfg, [], older_than="7d", keep_recent=3) == "done"
    assert calls[-1] == [
        "agy.exe",
        "conversations",
        "clean",
        "-y",
        "--older-than",
        "7d",
        "--keep-recent",
        "3",
    ]
    agy.compact_conversations(cfg, ["a97a9266-dde1"], delete_backups=True)
    assert calls[-1][-2:] == ["--delete-backups", "a97a9266-dde1"]


# ---------------------------------------------------------------------------
# Storage and the old advisor window's settings
# ---------------------------------------------------------------------------


@pytest.fixture
def data_root(tmp_path, monkeypatch):
    """A temporary data folder, saves folder and pointer file."""
    data = tmp_path / "DataA"
    saves = tmp_path / "Saves"
    data.mkdir()
    monkeypatch.setenv("CIV_MCP_DATA_DIR", str(data))
    monkeypatch.setenv("CIV_MCP_SAVES_DIR", str(saves))
    monkeypatch.setattr(storage, "DEFAULT_DATA_DIR", tmp_path / "home")
    monkeypatch.setattr(
        storage, "POINTER_FILE", tmp_path / "home" / "gui_settings.json"
    )
    return SimpleNamespace(data=data, saves=saves, tmp=tmp_path)


def test_storage_overview_clear_export_and_move(data_root):
    from civ_mcp.sources import matches
    from test_multiplayer_advisor import _build_synthetic_mp_logs

    data, saves = data_root.data, data_root.saves
    (data / "captures").mkdir()
    (data / "captures" / "civ6_full.jpg").write_bytes(b"IMG" * 100)
    (data / "diary_rome_1.jsonl").write_text('{"turn":1}\n', encoding="utf-8")
    (saves / "Single").mkdir(parents=True)
    (saves / "Single" / "0_MCP_0001.Civ6Save").write_bytes(b"MCP")
    (saves / "Single" / "MyRealSave.Civ6Save").write_bytes(b"KEEP")
    (saves / "Multi" / "auto").mkdir(parents=True)
    (saves / "Multi" / "auto" / "AutoSave_0062.Civ6Save").write_bytes(b"KEEP_MP")
    logs = _build_synthetic_mp_logs(data_root.tmp / "Logs")
    ok, msg, _ = matches.archive_current_match("TestMatch", logs_dir=logs)
    assert ok, msg

    overview = storage.storage_overview()
    buckets = overview["buckets"]
    assert overview["data_dir"] == str(data)
    assert buckets["matches"]["count"] == 1 and buckets["captures"]["count"] == 1
    assert buckets["mcp_autosaves"]["count"] == 1 and buckets["telemetry"]["count"] == 1
    assert not buckets["matches"]["clearable"]

    backup = storage.export_backup()
    import zipfile

    with zipfile.ZipFile(backup) as zf:
        assert any(name.endswith("match.json") for name in zf.namelist())

    assert storage.clear_bucket("captures") == "已删除 1 个文件"
    storage.clear_bucket("mcp_autosaves")
    assert not (saves / "Single" / "0_MCP_0001.Civ6Save").exists()
    assert (saves / "Single" / "MyRealSave.Civ6Save").exists()
    assert (saves / "Multi" / "auto" / "AutoSave_0062.Civ6Save").exists()
    with pytest.raises(ValueError):
        storage.clear_bucket("matches")  # archives are never emptied in one click

    with pytest.raises(ValueError, match="完整路径"):
        storage.change_data_dir("relative\\folder")
    with pytest.raises(ValueError, match="现在用的"):
        storage.change_data_dir(str(data))
    with pytest.raises(ValueError, match="里面"):
        storage.change_data_dir(str(data / "inner"))
    (data / "mentor" / "models").mkdir(parents=True)
    (data / "mentor" / "models" / "big.onnx").write_bytes(b"0" * 10)
    (data / "mentor" / "trace.jsonl").write_text("{}\n", encoding="utf-8")
    target, copied = storage.change_data_dir(str(data_root.tmp / "DataB"))
    assert target == data_root.tmp / "DataB" and copied >= 2
    assert len(matches.list_archived_matches(target)) == 1
    assert (target / "mentor" / "trace.jsonl").is_file()
    assert not (target / "mentor" / "models").exists()  # downloads are not copied
    assert storage.read_pointer()["data_dir"] == str(target)
    assert (data / "captures").is_dir()  # nothing was deleted from the old folder


def test_old_window_settings_are_taken_over_once(data_root):
    storage.write_pointer(
        {
            "read_only": False,
            "log_scope": "all",
            "agy_mode": "auto",
            "agy_model": "gemini-4-neon-high",
            "agy_effort": "HIGH",
            "auto_launch_agy": False,
            "font_size": 15,
            "local_player": "玩家小明",
            "data_dir": "",
        }
    )
    changes = storage.old_window_settings(mc.AdvisorConfig(), "")
    assert changes == {
        "advisor": {
            "mcp_profile": "full",
            "log_scope": "all",
            "agy_mode": "auto",
            "agy_effort": "high",
            "agy_model": "gemini-4-neon-high",
            "auto_launch": False,
            "font_size": 15,
        },
        "game": {"local_player": "玩家小明"},
    }
    cfg = mc.merge_settings(mc.MentorConfig(), changes)
    assert cfg.advisor.mcp_profile == "full" and cfg.game.local_player == "玩家小明"
    assert "game" not in storage.old_window_settings(
        mc.AdvisorConfig(), "2"
    )  # already set
    storage.mark_old_window_settings_moved()
    assert storage.old_window_settings(mc.AdvisorConfig(), "") == {}
    # A profile of "full" without read_only=False stays read-only.
    storage.write_pointer({"mcp_profile": "full"})
    assert storage.old_window_settings(mc.AdvisorConfig(), "") == {}


# ---------------------------------------------------------------------------
# The terminal
# ---------------------------------------------------------------------------


class FakeSession:
    """Stands in for PtySession: echoes what is written."""

    created: list[FakeSession] = []

    def __init__(self, argv, *, cwd=None, env=None, rows=30, cols=100):
        self.argv, self.cwd, self.env = argv, cwd, env
        self.rows, self.cols = rows, cols
        self.written: list[str] = []
        self.resizes: list[tuple[int, int]] = []
        self.closed = False
        self._out: queue.Queue[str] = queue.Queue()
        self.pid = None
        FakeSession.created.append(self)

    def start(self):
        self._out.put(f"READY {self.cols}x{self.rows}\r\n")

    def is_alive(self):
        return not self.closed

    def read_chunk(self, size=4096):
        try:
            return self._out.get(timeout=0.05)
        except queue.Empty:
            return ""

    def write(self, data):
        self.written.append(data)
        self._out.put(f"ECHO:{data}")

    def resize(self, cols, rows):
        self.resizes.append((cols, rows))

    def close(self):
        self.closed = True


def _until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_terminal_manager_streams_replays_and_restarts():
    FakeSession.created = []
    term = TerminalManager(session_factory=FakeSession)
    sub, replay = term.subscribe()
    assert replay == {"type": "replay", "gen": 0, "data": "", "running": False}
    gen = term.start(["shell"], cwd=None, env=None, cols=90, rows=25, mode="shell")
    assert gen == 1 and term.info["running"] and term.info["mode"] == "shell"
    assert _until(lambda: "READY 90x25" in term.snapshot()["data"])
    assert term.write("dir\r") and FakeSession.created[0].written == ["dir\r"]
    assert _until(lambda: "ECHO:dir" in term.snapshot()["data"])
    term.resize(120, 40)
    assert FakeSession.created[0].resizes == [(120, 40)]

    gen2 = term.start(["agy"], cwd=None, env=None, mode="agy", resume_id="abc")
    assert gen2 == 2 and FakeSession.created[0].closed
    assert term.info["resume_id"] == "abc"
    messages = []
    while not sub.queue.empty():
        messages.append(sub.queue.get_nowait())
    assert {"type": "reset", "gen": 2} in messages
    assert all(
        m["gen"] == 1 for m in messages[: messages.index({"type": "reset", "gen": 2})]
    )
    snap = term.snapshot()
    assert snap["gen"] == 2 and "ECHO:dir" not in snap["data"]  # the old output is gone

    assert term.stop() and FakeSession.created[1].closed
    assert _until(lambda: not term.info["running"])
    assert "终端会话已结束" in term.snapshot()["data"]
    assert term.write("x") is False and term.stop() is False

    sub.overflow = True  # a slow page: the stream replays instead of the lost messages
    again = term.resync(sub)
    assert again["type"] == "replay" and "终端会话已结束" in again["data"]
    assert sub.queue.empty() and not sub.overflow
    term.unsubscribe(sub)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ConPTY")
def test_real_conpty_runs_powershell(tmp_path):
    pytest.importorskip("winpty")
    session = PtySession(
        [
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NoExit",
            "-Command",
            agy.UTF8_INIT,
        ],
        cwd=tmp_path,
        rows=24,
        cols=100,
    )
    session.start()
    try:
        session.write("echo ('CIV6_' + 'CONPTY_OK ' + '文明'); exit\r")
        buf = ""
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and "CIV6_CONPTY_OK 文明" not in buf:
            chunk = session.read_chunk(4096)
            if chunk:
                buf += chunk
            else:
                time.sleep(0.05)
        assert "CIV6_CONPTY_OK 文明" in buf
    finally:
        session.close()
    assert not session.is_alive()


# ---------------------------------------------------------------------------
# The controller: models page, tools folder, advisor
# ---------------------------------------------------------------------------


@pytest.fixture
def panel_ctl(tmp_path, monkeypatch):
    data = tmp_path / "data"
    monkeypatch.setenv("CIV_MCP_DATA_DIR", str(tmp_path / "root"))
    path = tmp_path / "mentor.toml"
    path.write_text(
        f"data_dir = '{data}'\n\n[panel]\nauto_start = false\n\n[tools]\ndir = '{tmp_path / 'tools'}'\n",
        encoding="utf-8",
    )
    FakeSession.created = []
    c = ctl.Controller(path, terminal=TerminalManager(session_factory=FakeSession))
    monkeypatch.setattr(c, "_refresh_checks_soon", lambda: None)
    monkeypatch.setattr(ctl, "secret_source", lambda cfg, name: None)
    return c


def _draft_from_view(cfg) -> dict:
    view = ctl.models_view(cfg)
    return {
        "providers": [dict(p) for p in view["providers"]],
        "roles": {
            name: {
                "enabled": role["enabled"],
                "service_tier": role["service_tier"],
                "chain": [dict(e) for e in role["chain"]],
            }
            for name, role in view["roles"].items()
        },
        "stt": dict(view["stt"]),
    }


def test_models_view_round_trips(panel_ctl):
    cfg = panel_ctl.cfg
    new, keys = ctl.models_changes(cfg, _draft_from_view(cfg))
    assert keys == {}
    assert ctl.models_view(new) == ctl.models_view(cfg)
    assert (
        mc.config_to_dict(new).get("providers") is None
    )  # nothing differs from the defaults


def test_models_changes_adds_an_openai_compatible_provider(panel_ctl):
    draft = _draft_from_view(panel_ctl.cfg)
    draft["providers"].append(
        {
            "name": "siliconflow",
            "kind": "openai_chat",
            "label": "硅基流动",
            "base_url": "https://api.siliconflow.cn/v1",
            "effort_style": "enable_thinking",
            "models": "deepseek-ai/DeepSeek-V3, Qwen/Qwen3-32B,deepseek-ai/DeepSeek-V3",
            "extra_body": '{"top_p": 0.8}',
            "headers": {"X-Test": 1},
            "key": "  sf-key  ",
        }
    )
    draft["roles"]["fast"]["chain"].insert(
        0,
        {
            "provider": "siliconflow",
            "model": "Qwen/Qwen3-32B",
            "effort": "none",
            "vision": True,
        },
    )
    draft["roles"]["fast"]["chain"][1]["vision"] = False  # openai: not the default
    draft["roles"]["fast"]["chain"][2]["vision"] = True  # qodercn: the default
    draft["roles"]["strategist"]["enabled"] = False
    draft["roles"]["fast"]["service_tier"] = "fast"
    draft["stt"]["engine"] = "openai"
    draft["stt"]["provider"] = "siliconflow"
    draft["stt"]["openai_model"] = "FunAudioLLM/SenseVoiceSmall"
    new, keys = ctl.models_changes(panel_ctl.cfg, draft)
    assert keys == {"siliconflow": "sf-key"}
    p = new.providers["siliconflow"]
    assert p.kind == "openai_chat" and p.label == "硅基流动"
    assert p.models == ["deepseek-ai/DeepSeek-V3", "Qwen/Qwen3-32B"]
    assert p.extra_body == {"top_p": 0.8} and p.headers == {"X-Test": "1"}
    fast = new.roles["fast"]
    assert [e.provider for e in fast.chain] == ["siliconflow", "openai", "qodercn"]
    assert fast.chain[0].vision is True and fast.chain[1].vision is False
    assert fast.chain[2].vision is None and fast.service_tier == "fast"
    assert new.roles["strategist"].enabled is False
    assert new.stt.engine == "openai" and new.stt.provider == "siliconflow"
    text = mc.dump_toml(mc.config_to_dict(new))
    assert "[providers.siliconflow]" in text and 'kind = "openai_chat"' in text
    assert "sf-key" not in text  # keys never go to the file


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            lambda d: d["providers"].append(
                {"name": "bad name", "kind": "openai_chat"}
            ),
            "只能用",
        ),
        (lambda d: d["providers"].append(dict(d["providers"][0])), "重复"),
        (lambda d: d["providers"][0].update(kind="openai_chat"), "内置接口"),
        (
            lambda d: d["providers"].append({"name": "x", "kind": "openai_chat"}),
            "接口地址",
        ),
        (
            lambda d: d["providers"].append(
                {"name": "x", "kind": "openai_chat", "base_url": "ftp://x"}
            ),
            "http",
        ),
        (lambda d: d["providers"][0].update(extra_body="{not json"), "JSON"),
        (lambda d: d["providers"][0].update(extra_body="[1, 2]"), "JSON 对象"),
        (lambda d: d["providers"][0].update(key="not-a-key"), "sk-"),
        (lambda d: d["providers"][2].update(key="sk-abc"), "不用 API key"),
        (lambda d: d["roles"]["fast"]["chain"][0].update(provider="nope"), "没有接口"),
        (lambda d: d["roles"]["fast"]["chain"][0].update(model=""), "要填模型名"),
        (
            lambda d: d["roles"]["fast"]["chain"][0].update(effort="max"),
            "不支持思考强度",
        ),
        (
            lambda d: d["roles"]["fast"]["chain"][1].update(effort="minimal"),
            "不支持思考强度",
        ),
        (lambda d: d["roles"]["fast"].update(chain=[]), "至少要有一个模型"),
    ],
)
def test_models_changes_refuses_mistakes(panel_ctl, change, message):
    draft = _draft_from_view(panel_ctl.cfg)
    change(draft)
    with pytest.raises(ValueError, match=message):
        ctl.models_changes(panel_ctl.cfg, draft)


def test_official_openai_key_check_skips_other_endpoints(panel_ctl):
    draft = _draft_from_view(panel_ctl.cfg)
    draft["providers"][0].update(base_url="https://proxy.example/v1", key="any-key")
    _, keys = ctl.models_changes(panel_ctl.cfg, draft)
    assert keys == {"openai": "any-key"}


def test_save_models_stores_keys_and_forgets_removed_providers(panel_ctl, monkeypatch):
    stored, deleted = [], []
    monkeypatch.setattr(ctl, "set_secret", lambda *a: stored.append(a))
    monkeypatch.setattr(ctl, "delete_secret", lambda *a: deleted.append(a) or True)
    draft = _draft_from_view(panel_ctl.cfg)
    draft["providers"].append(
        {
            "name": "deepseek",
            "kind": "openai_chat",
            "base_url": "https://api.deepseek.com/v1",
            "key": "ds-key",
        }
    )
    draft["roles"]["strategist"]["chain"].append(
        {"provider": "deepseek", "model": "deepseek-reasoner", "effort": ""}
    )
    panel_ctl.save_models(draft)
    assert stored == [("deepseek", "ds-key", "deepseek")]
    text = panel_ctl.config_path.read_text(encoding="utf-8")
    assert "[providers.deepseek]" in text and "deepseek-reasoner" in text
    assert (
        mc.load_config(panel_ctl.config_path)
        .providers["deepseek"]
        .base_url.endswith("/v1")
    )

    draft = _draft_from_view(panel_ctl.cfg)
    draft["providers"] = [p for p in draft["providers"] if p["name"] != "deepseek"]
    draft["roles"]["strategist"]["chain"] = [
        e for e in draft["roles"]["strategist"]["chain"] if e["provider"] != "deepseek"
    ]
    panel_ctl.save_models(draft)
    assert "deepseek" not in panel_ctl.cfg.providers
    assert deleted == [("deepseek", "deepseek")]


def test_window_prefs_are_saved_without_asking_for_a_restart(panel_ctl, monkeypatch):
    applied = []
    monkeypatch.setattr(
        ctl.winutil, "set_window_prefs", lambda title, **kw: applied.append(kw) or True
    )
    stamp = panel_ctl.settings_stamp
    result = panel_ctl.window_prefs({"always_on_top": True, "opacity": 0.1})
    assert result["always_on_top"] is True and result["opacity"] == 0.3
    assert applied == [{"always_on_top": True, "opacity": 0.3}]
    assert panel_ctl.settings_stamp == stamp
    assert mc.load_config(panel_ctl.config_path).panel.always_on_top is True


def test_tools_folder_moves_with_its_downloads(panel_ctl, tmp_path):
    old = tmp_path / "tools"
    (old / "sensevoice").mkdir(parents=True)
    (old / "sensevoice" / "model.int8.onnx").write_bytes(b"model")
    with pytest.raises(ValueError, match="完整路径"):
        panel_ctl.set_tools_dir("relative")
    panel_ctl.engine = SimpleNamespace(alive=True)
    with pytest.raises(RuntimeError, match="先停止导师"):
        panel_ctl.set_tools_dir(str(tmp_path / "new"))
    panel_ctl.engine = None
    result = panel_ctl._task_move_tools(lambda *a: None, target=tmp_path / "new")
    assert result["moved"] == ["sensevoice"]
    assert (
        tmp_path / "new" / "sensevoice" / "model.int8.onnx"
    ).read_bytes() == b"model"
    assert panel_ctl.cfg.tools_dir == tmp_path / "new"
    assert panel_ctl.cfg.sensevoice_dir == tmp_path / "new" / "sensevoice"
    assert mc.load_config(panel_ctl.config_path).tools.dir == str(tmp_path / "new")
    state = panel_ctl.tools_state()
    assert state["custom"] is True and state["items"]["sensevoice"]["bytes"] == 5


def test_advisor_settings_are_checked_and_saved(panel_ctl):
    with pytest.raises(ValueError, match="工具档位"):
        panel_ctl.advisor_save({"mcp_profile": "everything"})
    with pytest.raises(ValueError, match="不允许的字符"):
        panel_ctl.advisor_save({"agy_model": "x; calc"})
    stamp = panel_ctl.settings_stamp
    result = panel_ctl.advisor_save(
        {
            "mcp_profile": "compact",
            "log_scope": "self",
            "font_size": "30",
            "auto_launch": "false",
        }
    )
    assert result["settings"]["mcp_profile"] == "compact"
    assert (
        result["settings"]["font_size"] == 24
        and result["settings"]["auto_launch"] is False
    )
    assert panel_ctl.settings_stamp == stamp  # the voice mentor does not use these
    saved = mc.load_config(panel_ctl.config_path).advisor
    assert saved.log_scope == "self" and saved.mcp_profile == "compact"
    panel_ctl.settings_stamp = 0.0
    panel_ctl.advisor_save({"local_player": "2"})  # the voice mentor uses this one
    assert panel_ctl.cfg.game.local_player == "2" and panel_ctl.settings_stamp > 0


def test_terminal_start_registers_civ6_mcp_once(panel_ctl, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(agy, "find_agy", lambda cfg: None)
        with pytest.raises(RuntimeError, match="没有找到 agy"):
            panel_ctl.term_start("agy")
    panel_ctl.term_start("shell", cols=80, rows=20)
    shell = FakeSession.created[-1]
    assert shell.cwd == panel_ctl.cfg.data_dir / "agy-workdir" and shell.cwd.is_dir()
    assert (shell.cols, shell.rows) == (80, 20)
    assert panel_ctl.terminal.info["mode"] == "shell"

    synced = []
    monkeypatch.setattr(agy, "find_agy", lambda cfg: r"C:\fake\agy.exe")
    monkeypatch.setattr(agy, "sync_mcp", lambda cfg: synced.append(1) or "已注册")
    panel_ctl.term_start("agy")
    assert synced == [1] and panel_ctl.terminal.info["mode"] == "agy"
    if sys.platform == "win32":
        assert (
            "'C:\\fake\\agy.exe' '--dangerously-skip-permissions'"
            in FakeSession.created[-1].argv[-1]
        )
    panel_ctl.term_start("agy", resume_id="a97a9266-dde1")
    assert synced == [1]  # registered already, with the same settings
    assert panel_ctl.terminal.info["resume_id"] == "a97a9266-dde1"
    panel_ctl.advisor_save({"log_scope": "all"})
    panel_ctl.term_start("agy")
    assert synced == [1, 1]  # the settings changed: registered again
    assert panel_ctl.action("term_input", {"data": "hi"}) == {}
    assert FakeSession.created[-1].written == ["hi"]
    panel_ctl.shutdown()
    assert FakeSession.created[-1].closed


def test_state_has_the_new_pages(panel_ctl):
    state = json.loads(json.dumps(panel_ctl.state(), ensure_ascii=False, default=str))
    assert {"models", "tools", "advisor", "panel"} <= set(state)
    assert [p["name"] for p in state["models"]["providers"]] == [
        "openai",
        "qodercn",
        "agy",
    ]
    assert state["options"]["efforts_by_kind"]["qodercn"][0] == ""
    assert "minimal" not in state["options"]["efforts_by_kind"]["qodercn"]
    assert state["tools"]["dir"] == str(Path(state["paths"]["tools"]))
    assert state["advisor"]["terminal"]["running"] is False
