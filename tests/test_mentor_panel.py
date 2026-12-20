"""Tests for the voice mentor's control panel: settings form, web server, engine pipe, helpers.

None of them opens a window, a microphone, a speaker or the real config file.
"""

from __future__ import annotations

import array
import asyncio
import http.client
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

from civ_mcp.mentor import config as mc
from civ_mcp.mentor.audio.hotkey import describe_combo
from civ_mcp.mentor.cli import _subcommand
from civ_mcp.mentor.gui import controller as ctl
from civ_mcp.mentor.gui.server import PanelServer
from civ_mcp.mentor.tts.base import FallbackTTS

# ---------------------------------------------------------------------------
# Settings form
# ---------------------------------------------------------------------------


def test_settings_view_covers_every_field_and_round_trips():
    cfg = mc.MentorConfig()
    view = ctl.settings_view(cfg)
    assert set(view) == set(ctl.FIELDS)
    assert view["panel.auto_start"] is True
    assert view["hotkey.push_to_talk"] == ["ralt", "xbutton2"]
    again = ctl.settings_view(mc.merge_settings(cfg, ctl.form_to_changes(view)))
    assert again == view


def test_form_to_changes_coerces_and_nests():
    changes = ctl.form_to_changes(
        {
            "hud.font_size": "20.0",
            "tts.volume": "0.5",
            "panel.auto_start": "false",
            "vision.on_keypress": True,
            "game.local_player": None,
            # Models and keys are saved by the models page (save_models), not this form.
            "roles.fast.chain": "qodercn:DeepSeek-Flash",
            "providers.openai.proxy": "http://127.0.0.1:7890",
            "not.a.field": "ignored",
        }
    )
    assert changes == {
        "hud": {"font_size": 20},
        "tts": {"volume": 0.5},
        "panel": {"auto_start": False},
        "vision": {"on_keypress": True},
        "game": {"local_player": ""},
    }
    cfg = mc.merge_settings(mc.MentorConfig(), changes)
    assert cfg.hud.font_size == 20 and cfg.panel.auto_start is False
    assert [e.provider for e in cfg.roles["fast"].chain] == ["openai", "qodercn"]


def test_form_to_changes_refuses_bad_hotkeys():
    with pytest.raises(ValueError, match="至少要有一个说话键"):
        ctl.form_to_changes({"hotkey.push_to_talk": " , "})
    with pytest.raises(ValueError, match="notakey"):
        ctl.form_to_changes({"hotkey.push_to_talk": "ralt, notakey"})
    assert ctl.form_to_changes({"hotkey.push_to_talk": "ctrl+space, xbutton1"}) == {
        "hotkey": {"push_to_talk": ["ctrl+space", "xbutton1"]}
    }


def test_panel_section_survives_save_and_load(tmp_path):
    cfg = mc.merge_settings(mc.MentorConfig(), {"panel": {"auto_start": False}})
    path = mc.save_config(cfg, tmp_path / "mentor.toml")
    text = path.read_text(encoding="utf-8")
    assert "[panel]" in text and "auto_start = false" in text
    assert mc.load_config(path).panel.auto_start is False
    assert mc.load_config(tmp_path / "missing.toml").panel.auto_start is True


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "masked"),
    [
        ("alice", "a***e"),
        ("ab", "a*"),
        ("a", "a*"),
        ("  bob ", "b*b"),
        ("", ""),
        ("abcdefghij", "a****j"),
    ],
)
def test_mask_name(name, masked):
    assert ctl.mask_name(name) == masked


def test_engine_argv_from_source_and_frozen(tmp_path, monkeypatch):
    argv = ctl.engine_argv(tmp_path / "m.toml")
    assert argv[1:] == [
        "-m",
        "civ_mcp.mentor",
        "--config",
        str(tmp_path / "m.toml"),
        "engine",
    ]
    assert ctl.engine_argv(None)[-1] == "engine" and "--config" not in ctl.engine_argv(
        None
    )
    fake_exe = str(tmp_path / "CivMentor.exe")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", fake_exe)
    assert ctl.engine_argv(None) == [fake_exe, "engine"]


def test_shortcut_from_source_starts_the_panel_in_the_repo():
    target, args, workdir = ctl.Controller.shortcut_target(None)  # does not use self
    assert args == "-m civ_mcp.mentor gui"
    assert (workdir / "pyproject.toml").is_file()
    assert target.name.lower().startswith("python")


def test_describe_combo_uses_readable_names():
    assert describe_combo("ralt") == "右 Alt"
    assert describe_combo("xbutton2") == "鼠标侧键 2"
    assert describe_combo("mouse5") == "鼠标侧键 2"
    assert describe_combo("ctrl + space") == "Ctrl + 空格"
    assert describe_combo("f8") == "F8"


@pytest.mark.parametrize(
    ("argv", "sub"),
    [
        ([], None),
        (["gui"], "gui"),
        (["--config", "x.toml", "engine"], "engine"),
        (["-v", "--config", "engine.toml", "doctor"], "doctor"),
        (["--config", "x.toml"], None),
    ],
)
def test_subcommand_skips_global_options(argv, sub):
    assert _subcommand(argv) == sub


# ---------------------------------------------------------------------------
# TTS warm-up
# ---------------------------------------------------------------------------


class _FakeTTS:
    sample_rate = 24000

    def __init__(self, name: str, *, fail: bool = False, delay: float = 0.0):
        self.name = name
        self.fail = fail
        self.delay = delay
        self.calls = 0

    async def synthesize(self, text: str) -> bytes:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("")
        return b"\0\0" * 10


def test_tts_warmup_failure_is_not_counted_against_the_engine():
    edge, sapi = _FakeTTS("edge", fail=True), _FakeTTS("sapi")
    tts = FallbackTTS([edge, sapi], demote_after=1)
    asyncio.run(tts.warmup())
    assert edge.calls == 1 and sapi.calls == 0  # only the first engine is warmed
    assert tts._failures == {} and tts._demoted_until == {}
    asyncio.run(tts.synthesize("你好"))  # edge is still tried first
    assert edge.calls == 2 and sapi.calls == 1


def test_tts_warmup_gives_up_quietly_after_its_timeout():
    slow = _FakeTTS("edge", delay=5.0)
    tts = FallbackTTS([slow, _FakeTTS("sapi")])
    started = time.monotonic()
    asyncio.run(tts.warmup(timeout_s=0.05))
    assert time.monotonic() - started < 2.0
    assert tts._failures == {}


# ---------------------------------------------------------------------------
# Web server (with a stand-in controller)
# ---------------------------------------------------------------------------


class _FakeController:
    def __init__(self):
        self.hub = ctl.EventHub()
        self.calls: list[tuple[str, dict]] = []

    def state(self):
        return {"hello": "世界"}

    def action(self, name, body):
        self.calls.append((name, body))
        if name == "echo":
            return {"echo": body}
        if name == "refuse":
            raise ValueError("不行")
        if name == "crash":
            raise ZeroDivisionError("boom")
        raise KeyError(name)


@pytest.fixture
def panel(tmp_path):
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text(
        "<html><script src=/static/app.js></script></html>", encoding="utf-8"
    )
    (static / "app.js").write_text("console.log(1)", encoding="utf-8")
    (static / "vendor").mkdir()
    (static / "vendor" / "xterm.js").write_text("/* xterm */", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("do not serve", encoding="utf-8")
    fake = _FakeController()
    server = PanelServer(fake, static)
    server.start()
    yield server, fake
    server.stop()


def _request(server, method, path, *, body=None, headers=None, host=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    h = {"Host": host or f"127.0.0.1:{server.port}"}
    h.update(headers or {})
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        h["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=data, headers=h)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def test_server_serves_the_page_with_a_content_security_policy(panel):
    server, _ = panel
    status, headers, body = _request(server, "GET", "/")
    assert status == 200 and b"app.js" in body
    assert "default-src 'self'" in headers["Content-Security-Policy"]
    status, headers, _ = _request(server, "GET", "/static/app.js")
    assert status == 200 and headers["Content-Type"].startswith("text/javascript")
    status, _, body = _request(server, "GET", "/static/vendor/xterm.js")
    assert status == 200 and body == b"/* xterm */"
    assert server.page_url().startswith(f"http://127.0.0.1:{server.port}/?token=")


@pytest.mark.parametrize(
    "path",
    [
        "/static/../secret.txt",
        "/static/..%2Fsecret.txt",
        "/static/%2e%2e/secret.txt",
        "/static/vendor/../../secret.txt",
        "/static/vendor",
        "/static/",
        "/static/nope.js",
        "/secret.txt",
    ],
)
def test_server_never_serves_files_outside_static(panel, path):
    server, _ = panel
    status, _, body = _request(server, "GET", path)
    assert status == 404 and b"do not serve" not in body


def test_server_api_needs_the_token_and_a_local_host(panel):
    server, fake = panel
    token = {"X-Mentor-Token": server.token}
    assert _request(server, "GET", "/api/state")[0] == 401
    assert (
        _request(server, "GET", "/api/state", headers={"X-Mentor-Token": "wrong"})[0]
        == 401
    )
    assert (
        _request(server, "GET", "/api/state", headers=token, host="evil.example")[0]
        == 403
    )
    assert (
        _request(
            server,
            "GET",
            "/api/state",
            headers=token,
            host=f"evil.example:{server.port}",
        )[0]
        == 403
    )
    status, _, body = _request(
        server, "GET", "/api/state", headers=token, host=f"localhost:{server.port}"
    )
    assert status == 200 and json.loads(body) == {"hello": "世界"}
    assert _request(server, "GET", "/api/events?token=wrong")[0] == 401
    assert _request(server, "POST", "/api/action/echo", body={})[0] == 401
    assert (
        _request(
            server,
            "POST",
            "/api/action/echo",
            body={},
            headers={**token, "Origin": "http://evil.example"},
        )[0]
        == 403
    )
    assert fake.calls == []


def test_server_actions_report_results_and_errors(panel):
    server, fake = panel
    token = {"X-Mentor-Token": server.token}
    origin = {"Origin": f"http://127.0.0.1:{server.port}"}
    status, _, body = _request(
        server,
        "POST",
        "/api/action/echo",
        body={"a": "甲"},
        headers={**token, **origin},
    )
    assert status == 200 and json.loads(body) == {
        "ok": True,
        "result": {"echo": {"a": "甲"}},
    }
    status, _, body = _request(
        server, "POST", "/api/action/refuse", body={}, headers=token
    )
    assert status == 200 and json.loads(body) == {"ok": False, "error": "不行"}
    status, _, body = _request(
        server, "POST", "/api/action/crash", body={}, headers=token
    )
    assert status == 200 and json.loads(body)["error"].startswith("ZeroDivisionError")
    assert (
        _request(server, "POST", "/api/action/missing", body={}, headers=token)[0]
        == 404
    )
    assert (
        _request(server, "POST", "/api/action/echo", body=b"[1, 2]", headers=token)[0]
        == 400
    )
    assert (
        _request(server, "POST", "/api/action/echo", body=b"{not json", headers=token)[
            0
        ]
        == 400
    )
    assert _request(server, "POST", "/api/other", body={}, headers=token)[0] == 404
    assert [name for name, _ in fake.calls] == ["echo", "refuse", "crash", "missing"]


@pytest.mark.parametrize(
    ("length", "status"), [(str(2 << 20), 413), ("-5", 400), ("lots", 400)]
)
def test_server_refuses_bad_body_lengths_and_closes(panel, length, status):
    server, fake = panel
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    try:
        conn.putrequest("POST", "/api/action/echo", skip_host=True)
        conn.putheader("Host", f"127.0.0.1:{server.port}")
        conn.putheader("X-Mentor-Token", server.token)
        conn.putheader("Content-Length", length)
        conn.endheaders()  # no body is sent: the length alone is refused
        resp = conn.getresponse()
        resp.read()
        # The body was not read, so the connection must not be reused.
        assert resp.status == status and resp.getheader("Connection") == "close"
    finally:
        conn.close()
    assert fake.calls == []


@pytest.mark.parametrize(
    ("path", "extra", "status"),
    [
        ("/api/action/echo", {}, 401),  # no token
        ("/api/action/echo", {"Origin": "http://evil.example", "token": True}, 403),
        ("/api/other", {"token": True}, 404),
    ],
)
def test_refused_requests_leave_the_connection_usable(panel, path, extra, status):
    """A refused request's body is read, so the next request on the connection works."""
    server, fake = panel
    base = {"Host": f"127.0.0.1:{server.port}", "Content-Type": "application/json"}
    token = {"X-Mentor-Token": server.token}
    headers = {k: v for k, v in extra.items() if k != "token"}
    first = {**base, **(token if extra.get("token") else {}), **headers}
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    try:
        conn.request("POST", path, body=b'{"a": 1}', headers=first)
        resp = conn.getresponse()
        resp.read()
        assert resp.status == status and resp.getheader("Connection") != "close"
        conn.request(
            "POST", "/api/action/echo", body=b'{"b": 2}', headers={**base, **token}
        )
        resp = conn.getresponse()
        assert resp.status == 200
        assert json.loads(resp.read()) == {"ok": True, "result": {"echo": {"b": 2}}}
    finally:
        conn.close()
    assert fake.calls == [("echo", {"b": 2})]


def test_dropped_connections_are_not_logged_as_errors(panel, caplog):
    server, _ = panel
    caplog.set_level("DEBUG", logger="civ_mcp.mentor.gui.server")
    try:
        raise ConnectionResetError(10054, "reset by peer")
    except ConnectionResetError:
        server._httpd.handle_error(None, ("127.0.0.1", 1))
    assert [r.levelname for r in caplog.records] == ["DEBUG"]
    caplog.clear()
    try:
        raise ValueError("a real bug")
    except ValueError:
        server._httpd.handle_error(None, ("127.0.0.1", 1))
    assert [r.levelname for r in caplog.records] == ["ERROR"]


def test_server_streams_events(panel):
    server, fake = panel
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    try:
        conn.request(
            "GET",
            f"/api/events?token={server.token}",
            headers={"Host": f"127.0.0.1:{server.port}"},
        )
        resp = conn.getresponse()
        assert resp.status == 200 and resp.getheader("Content-Type").startswith(
            "text/event-stream"
        )
        assert (
            resp.fp.readline() == b"retry: 1500\n"
        )  # sent after the stream subscribed
        fake.hub.publish("toast", text="你好", level="info")
        line = b""
        while not line.startswith(b"data: "):
            line = resp.fp.readline()
        assert json.loads(line[6:]) == {
            "type": "toast",
            "text": "你好",
            "level": "info",
        }
    finally:
        conn.close()


class _EchoSession:
    def __init__(self, argv, **kw):
        self.out: list[str] = ["\x1b[32m欢迎\x1b[0m\r\n"]
        self.pid = None
        self.closed = False

    def start(self):
        pass

    def is_alive(self):
        return not self.closed

    def read_chunk(self, size=4096):
        if self.out:
            return self.out.pop(0)
        time.sleep(0.02)
        return ""

    def write(self, data):
        self.out.append(data)

    def resize(self, cols, rows):
        pass

    def close(self):
        self.closed = True


def _sse_messages(resp):
    while True:
        line = resp.fp.readline()
        if not line:
            return
        if line.startswith(b"data: "):
            yield json.loads(line[6:])


def test_server_streams_the_terminal(panel):
    from civ_mcp.mentor.advisor.terminal import TerminalManager

    server, fake = panel
    assert _request(server, "GET", f"/api/term?token={server.token}")[0] == 404
    fake.terminal = TerminalManager(session_factory=_EchoSession)
    assert _request(server, "GET", "/api/term?token=wrong")[0] == 401
    fake.terminal.start(["shell"], cwd=None, env=None)
    assert _wait_for(lambda: "欢迎" in fake.terminal.snapshot()["data"])
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    try:
        conn.request(
            "GET",
            f"/api/term?token={server.token}",
            headers={"Host": f"127.0.0.1:{server.port}"},
        )
        resp = conn.getresponse()
        assert resp.status == 200
        messages = _sse_messages(resp)
        first = next(messages)  # what the terminal showed before the page connected
        assert first == {
            "type": "replay",
            "gen": 1,
            "data": "\x1b[32m欢迎\x1b[0m\r\n",
            "running": True,
        }
        fake.terminal.write("dir\r")
        assert next(messages) == {"type": "output", "gen": 1, "data": "dir\r"}
        fake.terminal.start(["agy"], cwd=None, env=None)
        assert next(messages) == {"type": "reset", "gen": 2}
        assert next(messages)["data"].endswith("欢迎\x1b[0m\r\n")
    finally:
        conn.close()
        fake.terminal.stop()


# ---------------------------------------------------------------------------
# Controller (temporary config, no engine, no devices)
# ---------------------------------------------------------------------------


@pytest.fixture
def controller(tmp_path, monkeypatch):
    path = tmp_path / "mentor.toml"
    path.write_text(
        f"data_dir = '{tmp_path / 'data'}'\n\n[panel]\nauto_start = false\n",
        encoding="utf-8",
    )
    c = ctl.Controller(path)
    monkeypatch.setattr(c, "_refresh_checks_soon", lambda: None)
    monkeypatch.setattr(
        ctl, "secret_source", lambda cfg, name: None
    )  # not the real keyring
    return c


def test_controller_saves_settings_to_its_own_file(controller):
    events = controller.hub.subscribe()
    result = controller.save_settings(
        {"coach.teaching_level": "light", "hotkey.push_to_talk": "ralt, f8"}
    )
    text = controller.config_path.read_text(encoding="utf-8")
    assert result["path"] == str(controller.config_path)
    assert (
        'teaching_level = "light"' in text
        and '"f8"' in text
        and "auto_start = false" in text
    )
    assert controller.cfg.coach.teaching_level == "light"
    assert controller.config_path.with_name("mentor.toml.bak").exists()
    kinds = [events.get_nowait()["type"] for _ in range(events.qsize())]
    assert "state_changed" in kinds
    with pytest.raises(ValueError):
        controller.save_settings({"hotkey.push_to_talk": "notakey"})
    assert controller.cfg.hotkey.push_to_talk == [
        "ralt",
        "f8",
    ]  # unchanged after a refusal


def test_controller_reset_keeps_a_backup(controller):
    controller.save_settings({"coach.teaching_level": "intense"})
    controller.reset_settings()
    assert controller.cfg.coach.teaching_level == "normal"
    assert not controller.config_path.exists()
    assert 'teaching_level = "intense"' in controller.config_path.with_name(
        "mentor.toml.bak"
    ).read_text(encoding="utf-8")


def test_controller_checks_secrets_before_storing_them(controller, monkeypatch):
    stored: list[tuple] = []
    monkeypatch.setattr(ctl, "set_secret", lambda *a: stored.append(a))
    with pytest.raises(ValueError, match="sk-"):
        controller.set_secret("openai", "not-a-key")
    with pytest.raises(ValueError):
        controller.set_secret("openai", "   ")
    with pytest.raises(ValueError):
        controller.set_secret("agy", "sk-abc")
    with pytest.raises(ValueError):
        controller.delete_secret("somewhere")
    assert stored == []
    controller.set_secret("openai", "  sk-test-123  ")
    assert stored == [
        ("openai", "sk-test-123", controller.cfg.providers["openai"].keyring_user)
    ]


def test_depth_buttons_keep_the_choice_and_tell_the_running_mentor(controller):
    assert controller.state()["depth"] == "normal"
    assert controller.action("set_depth", {"level": "fast"}) == {
        "depth": "fast",
        "sent": False,
    }
    assert controller.cfg.coach.depth == "fast"
    assert 'depth = "fast"' in controller.config_path.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        controller.action("set_depth", {"level": "loud"})
    sent: list[dict] = []
    controller.engine = SimpleNamespace(
        alive=True, proc=None, send=lambda cmd: sent.append(cmd) or True
    )
    assert controller.set_depth("deep") == {"depth": "deep", "sent": True}
    assert sent == [{"cmd": "set_depth", "level": "deep"}]
    # Changed by voice or with the in-game buttons: the engine reports it and
    # the choice is kept for the next start.
    controller._on_engine_event(
        {"type": "depth", "level": "normal", "source": "voice", "changed": True}
    )
    assert controller.cfg.coach.depth == "normal"
    # Back to the default, which the file leaves out.
    assert "depth =" not in controller.config_path.read_text(encoding="utf-8")


def test_clearing_the_history_forgets_the_saved_memory(controller):
    from civ_mcp.mentor.brain.mentor import MEMORY_FILE

    memory = controller.cfg.data_dir / MEMORY_FILE
    memory.parent.mkdir(parents=True, exist_ok=True)
    memory.write_text("{}", encoding="utf-8")
    assert controller._clear_history() == {"cleared": True}
    assert not memory.exists()


def test_controller_opens_on_defaults_when_the_config_is_broken(tmp_path):
    path = tmp_path / "mentor.toml"
    path.write_text("[coach\nteaching_level = ", encoding="utf-8")
    c = ctl.Controller(path)
    assert c.config_error
    assert c.cfg.coach.teaching_level == "normal"


def test_controller_dispatch_errors(controller):
    with pytest.raises(KeyError):
        controller.action("format_disk", {})
    with pytest.raises(RuntimeError, match="还没有启动"):
        controller.action("ask", {"text": "你好"})
    with pytest.raises(RuntimeError):
        controller.action("_shot", {"page": "home"})  # screenshot mode only
    assert controller.action("client_log", {"level": "shout", "text": "x" * 5000}) == {
        "logged": True
    }
    entry = controller.logs[-1]
    assert (
        entry["level"] == "info"
        and entry["source"] == "page"
        and len(entry["text"]) == 1000
    )


def test_controller_state_is_json(controller):
    state = json.loads(json.dumps(controller.state(), ensure_ascii=False, default=str))
    assert state["engine"]["state"] == "stopped"
    assert set(state["settings"]) == set(ctl.FIELDS)
    assert (
        state["config_error"] == "" and state["settings"]["panel.auto_start"] is False
    )
    assert len(state["mod"]["expected"]) == 16


# ---------------------------------------------------------------------------
# Engine child process over pipes
# ---------------------------------------------------------------------------

_CHILD = r"""
import json, sys
print(json.dumps({"type": "ready"}), flush=True)
for line in sys.stdin:
    cmd = json.loads(line)
    if cmd.get("cmd") == "stop":
        print(json.dumps({"type": "stopped"}), flush=True)
        sys.stderr.write("bye\n")
        break
    print(json.dumps({"type": "echo", "cmd": cmd}), flush=True)
    print("not json", flush=True)
"""


def _wait_for(cond, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_engine_process_pipes_events_and_delivers_them_before_exit():
    order: list[str] = []
    events: list[dict] = []
    stderr: list[str] = []
    exited = threading.Event()

    def on_event(ev):
        events.append(ev)
        order.append(ev["type"])

    def on_exit(code):
        order.append(f"exit:{code}")
        exited.set()

    engine = ctl.EngineProcess(
        [sys.executable, "-c", _CHILD], on_event, stderr.append, on_exit
    )
    engine.start()
    try:
        assert _wait_for(lambda: "ready" in order)
        assert engine.send({"cmd": "ask", "text": "学院怎么摆？"})
        assert _wait_for(lambda: "echo" in order)
        assert events[-1]["cmd"] == {"cmd": "ask", "text": "学院怎么摆？"}
        engine.stop(timeout=10)
        assert exited.wait(15)
    finally:
        if engine.alive:
            engine.proc.kill()
    assert order == ["ready", "echo", "stopped", "exit:0"]
    assert "not json" in stderr and "bye" in stderr
    assert not engine.alive and engine.send({"cmd": "ask"}) is False


def _published(q):
    return [q.get_nowait() for _ in range(q.qsize())]


def _running_engine(controller, monkeypatch, *events):
    """Stand in for a running mentor whose replies to a command arrive from its pipe thread."""
    controller.engine = SimpleNamespace(alive=True, proc=None)
    controller.engine_state = "running"
    sent: list[dict] = []

    def engine_command(cmd):
        sent.append(cmd)

        def reply():
            for ev in events:
                if ev == "exit":
                    controller._on_engine_exit(0)
                else:
                    controller._on_engine_event(ev)

        threading.Thread(target=reply, daemon=True).start()
        return {"sent": True}

    monkeypatch.setattr(controller, "engine_command", engine_command)
    return sent


def test_mic_test_goes_to_the_running_mentor(controller, monkeypatch):
    sent = _running_engine(
        controller,
        monkeypatch,
        {"type": "mic_test", "phase": "recording", "seconds": 2.0},
        {"type": "mic_level", "db": -20.0, "voiced": True, "left": 1.9},
        {
            "type": "mic_test_done",
            "ts": 1.0,
            "ok": True,
            "status": "ok",
            "text": "你好",
        },
    )
    events = controller.hub.subscribe()
    progress: list[str] = []
    result = controller._task_mic_test(lambda text, frac: progress.append(text), 2)
    assert sent == [{"cmd": "mic_test", "seconds": 2.0}]
    assert result == {"ok": True, "status": "ok", "text": "你好"}
    assert progress == ["请说一句话……"]
    published = _published(events)
    assert [m["type"] for m in published] == ["mic_test", "mic_level"]
    assert published[1] == {
        "type": "mic_level",
        "db": -20.0,
        "voiced": True,
        "left": 1.9,
    }
    assert controller._mic_test_waiter is None and not controller.transcript


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (
            {"type": "mic_test_done", "ok": False, "error": "正在录音，稍后再试"},
            "正在录音",
        ),
        ("exit", "导师已停止，测试中断"),
    ],
)
def test_mic_test_in_the_mentor_reports_refusals(controller, monkeypatch, reply, error):
    _running_engine(controller, monkeypatch, reply)
    with pytest.raises(RuntimeError, match=error):
        controller._task_mic_test(lambda text, frac: None, 2)
    assert controller._mic_test_waiter is None


class _SenseVoiceStub:
    """SenseVoice that 'recognises' without a model; records what it was given."""

    calls: ClassVar[list[int]] = []  # reset by the test that uses it

    def __init__(self, model_dir, **kwargs):
        self.name = "sensevoice"

    def available(self):
        return True

    def transcribe_sync(self, pcm, rate):
        self.calls.append(len(pcm))
        return " 先造侦察兵 "


def test_mic_test_without_the_mentor_records_here(controller, monkeypatch):
    from civ_mcp.mentor import deps
    from civ_mcp.mentor.audio import devices
    from civ_mcp.mentor.audio import mic as mic_mod
    from civ_mcp.mentor.stt import sensevoice

    def block(amplitude, samples=320):
        return array.array("h", [amplitude, -amplitude] * (samples // 2)).tobytes()

    streams: list[threading.Event] = []

    def start(self):  # a sound card: a quiet room, then someone talking
        stop = threading.Event()
        streams.append(stop)

        def feed():  # 20 ms blocks: 0.6 s of room noise, then words with pauses
            n = 0
            while not stop.is_set():
                self.buffer.push(block(60 if n < 30 or n % 20 >= 15 else 4000))
                n += 1
                time.sleep(0.02)

        threading.Thread(target=feed, daemon=True).start()

    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace())
    monkeypatch.setattr(mic_mod.MicRecorder, "start", start)
    monkeypatch.setattr(mic_mod.MicRecorder, "close", lambda self: streams[-1].set())
    monkeypatch.setattr(devices, "sync_portaudio", lambda: None)
    monkeypatch.setattr(devices, "pick_device", lambda wanted, kind: (3, ""))
    monkeypatch.setattr(devices, "device_name", lambda index, kind: "耳机麦克风")
    monkeypatch.setattr(sensevoice, "SenseVoiceSTT", _SenseVoiceStub)
    monkeypatch.setattr(deps, "has_module", lambda name: True)
    _SenseVoiceStub.calls = []
    events = controller.hub.subscribe()
    progress: list[str] = []

    result = controller._task_mic_test(lambda text, frac: progress.append(text), 1)

    assert streams and streams[-1].is_set()  # the microphone is closed again
    assert result["source"] == "panel" and result["device"] == "耳机麦克风"
    assert (result["voiced"], result["silent"], result["status"]) == (True, False, "ok")
    assert result["text"] == "先造侦察兵" and result["stt"] == "sensevoice"
    assert result["peak_db"] > result["threshold_db"] > result["noise_db"]
    assert _SenseVoiceStub.calls and 0.8 <= result["seconds"] <= 2.5
    assert progress == ["正在用“耳机麦克风”录音，请说一句话……", "识别中……"]
    kinds = [m["type"] for m in _published(events)]
    assert kinds[0] == "mic_test" and kinds[-1] == "mic_test"
    assert kinds.count("mic_level") >= 5


def test_controller_exit_without_fatal_explains_the_crash(controller):
    controller._on_engine_stderr("Traceback: something broke")
    controller._on_engine_exit(3)
    assert controller.engine_state == "stopped"
    assert (
        controller.engine_fatal.startswith("导师意外退出（代码 3）")
        and "something broke" in controller.engine_fatal
    )
    controller.engine_fatal = ""
    controller._on_engine_exit(0)
    assert controller.engine_fatal == "" and controller.logs[-1]["text"] == "导师已停止"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows shortcuts")
def test_shortcut_round_trip_releases_com_cleanly(tmp_path, capfd):
    pytest.importorskip("win32com.client")
    import gc

    from civ_mcp.mentor import winutil

    target = Path(sys.executable)
    link = winutil.create_shortcut(
        tmp_path / "导师.lnk",
        target,
        args="-m civ_mcp.mentor gui",
        workdir=tmp_path,
        icon=target,
        description="测试",
    )
    info = winutil.read_shortcut(link)
    gc.collect()
    assert info["target"].lower() == str(target).lower()
    assert info["args"] == "-m civ_mcp.mentor gui"
    assert info["workdir"] == str(tmp_path)
    assert info["icon"].lower().startswith(str(target).lower())
    assert "releasing IUnknown" not in capfd.readouterr().err


def test_static_files_exist_for_the_packaged_build():
    from civ_mcp.mentor.gui.app import ICON_PATH, STATIC_DIR

    for name in ("index.html", "app.js", "app.css"):
        assert (Path(STATIC_DIR) / name).is_file()
    assert Path(ICON_PATH).is_file()
