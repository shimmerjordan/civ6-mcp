"""Everything the control panel can do, independent of any UI toolkit.

The web server calls :meth:`Controller.action` from its request threads and
streams :class:`EventHub` messages to the page. Slow work (downloads, checks,
tests) runs as named background tasks that report progress as events.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from civ_mcp.mentor import __version__, winutil
from civ_mcp.mentor.config import (
    MentorConfig,
    default_config_path,
    delete_secret,
    load_config,
    merge_settings,
    save_config,
    secret_source,
    set_secret,
)

log = logging.getLogger(__name__)

# Form fields of the settings page: dotted path -> type.
FIELDS: dict[str, type] = {
    "hotkey.push_to_talk": list,
    "audio.input_device": str,
    "audio.output_device": str,
    "stt.engine": str,
    "stt.fallback": str,
    "tts.engine": str,
    "tts.fallback": str,
    "tts.edge_voice": str,
    "tts.edge_rate": str,
    "tts.edge_proxy": str,
    "tts.sapi_voice": str,
    "tts.volume": float,
    "vision.on_keypress": bool,
    "game.local_player": str,
    "game.logs_dir": str,
    "coach.turn_briefing": bool,
    "coach.teaching_level": str,
    "coach.max_proactive_per_turn": int,
    "hud.enabled": bool,
    "hud.font_size": int,
    "hud.opacity": float,
    "hud.bottom_margin": int,
    "panel.auto_start": bool,
    "providers.openai.proxy": str,
    "providers.openai.base_url": str,
    "providers.qodercn.keep_warm": bool,
    "roles.fast.chain": list,
    "roles.fast.service_tier": str,
    "roles.strategist.chain": list,
    "roles.strategist.enabled": bool,
}

EDGE_VOICES = [
    ("zh-CN-XiaoxiaoNeural", "晓晓（女声，默认）"),
    ("zh-CN-YunxiNeural", "云希（男声）"),
    ("zh-CN-YunjianNeural", "云健（男声，有力）"),
    ("zh-CN-XiaoyiNeural", "晓伊（女声，活泼）"),
    ("zh-CN-YunyangNeural", "云扬（男声，播音）"),
    ("zh-CN-liaoning-XiaobeiNeural", "晓北（东北话）"),
    ("zh-CN-shaanxi-XiaoniNeural", "晓妮（陕西话）"),
    ("zh-TW-HsiaoChenNeural", "曉臻（台湾）"),
    ("zh-HK-HiuGaaiNeural", "曉佳（粤语）"),
]

FAST_PRESETS = [
    ("openai:gpt-6-luna, qodercn:DeepSeek-Flash", "OpenAI 优先，Qoder 备用（默认）"),
    ("qodercn:DeepSeek-Flash", "只用 Qoder · DeepSeek-Flash（实测首字 1.4 秒）"),
    ("qodercn:Qwen3.8-Flash", "只用 Qoder · Qwen3.8-Flash（更省额度，首字 2.3 秒）"),
    ("openai:gpt-6-luna", "只用 OpenAI"),
]

STRATEGIST_PRESETS = [
    (
        "agy:gemini-4-neon-high, qodercn, openai:gpt-6.1-terra",
        "agy → Qoder → OpenAI（默认）",
    ),
    ("qodercn", "只用 Qoder · Auto"),
    ("qodercn:Qwen4-Max", "只用 Qoder · Qwen4-Max"),
    ("qodercn:DeepSeek-V4-Pro", "只用 Qoder · DeepSeek-V4-Pro"),
    ("openai:gpt-6.1-terra", "只用 OpenAI"),
]

HOTKEY_PRESETS = [
    ("ralt, xbutton2", "右 Alt 或 鼠标侧键 2（默认）"),
    ("xbutton1", "鼠标侧键 1"),
    ("xbutton2", "鼠标侧键 2"),
    ("ralt", "右 Alt"),
    ("f8", "F8"),
    ("ctrl+space", "Ctrl + 空格"),
    ("capslock", "Caps Lock"),
]

TEACHING_LEVELS = [
    ("off", "只回答，不讲解"),
    ("light", "偶尔点拨"),
    ("normal", "正常讲解（默认）"),
    ("intense", "多讲原理"),
]

SECRET_PROVIDERS = ("openai", "qodercn")

TASK_LABELS = {
    "checks": "自检",
    "install_mod": "安装 Mod",
    "export_mod": "生成安装包",
    "download_model": "下载识别模型",
    "install_qoder": "安装 Qoder",
    "qoder_status": "检查 Qoder 登录",
    "qoder_models": "读取 Qoder 模型",
    "tts_test": "试听",
    "mic_test": "麦克风测试",
    "bench": "延迟测试",
    "briefing_preview": "读取对局数据",
    "sapi_voices": "读取系统语音",
}


def _get_path(cfg: MentorConfig, path: str) -> Any:
    head, *rest = path.split(".")
    if head in ("providers", "roles"):
        table = getattr(cfg, head)
        item = table.get(rest[0])
        return getattr(item, rest[1]) if item is not None else None
    return getattr(getattr(cfg, head), rest[0])


def settings_view(cfg: MentorConfig) -> dict[str, Any]:
    return {path: _get_path(cfg, path) for path in FIELDS}


def _coerce_field(path: str, value: Any) -> Any:
    kind = FIELDS[path]
    if kind is list:
        if isinstance(value, str):
            return [v.strip() for v in value.split(",") if v.strip()]
        return [str(v).strip() for v in (value or []) if str(v).strip()]
    if kind is bool:
        return (
            value
            if isinstance(value, bool)
            else str(value).lower() in ("1", "true", "yes", "on")
        )
    if kind is int:
        return int(float(value))
    if kind is float:
        return float(value)
    return "" if value is None else str(value).strip()


def form_to_changes(values: dict[str, Any]) -> dict[str, Any]:
    """{"tts.engine": "sapi", "roles.fast.chain": "a, b"} -> nested changes for merge_settings."""
    changes: dict[str, Any] = {}
    for path, raw in values.items():
        if path not in FIELDS:
            continue
        value = _coerce_field(path, raw)
        parts = path.split(".")
        node = changes
        for key in parts[:-1]:
            node = node.setdefault(key, {})
        node[parts[-1]] = value
    hotkeys = changes.get("hotkey", {}).get("push_to_talk")
    if hotkeys is not None:
        from civ_mcp.mentor.audio.hotkey import parse_combo

        if not hotkeys:
            raise ValueError("至少要有一个说话键")
        for spec in hotkeys:
            try:
                parse_combo(spec)
            except ValueError:
                raise ValueError(
                    f"认不出按键 {spec!r}（例子：ralt、xbutton2、f8、ctrl+space）"
                ) from None
    return changes


def mask_name(name: str) -> str:
    """ "alice" -> "a***e": enough to recognise your own account, not to read it off a screenshot."""
    name = name.strip()
    if not name:
        return ""
    if len(name) <= 2:
        return name[0] + "*"
    return name[0] + "*" * min(len(name) - 2, 4) + name[-1]


def engine_argv(config_path: Path | None) -> list[str]:
    """Command line that starts the engine: the .exe itself, or pythonw -m civ_mcp.mentor."""
    if getattr(sys, "frozen", False):
        base = [sys.executable]
    else:
        exe = Path(sys.executable)
        pyw = exe.with_name("pythonw.exe")
        base = [str(pyw if pyw.exists() else exe), "-m", "civ_mcp.mentor"]
    if config_path is not None:
        base += ["--config", str(config_path)]
    return base + ["engine"]


class EventHub:
    """Fan-out of panel events to every open event stream."""

    def __init__(self) -> None:
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=5000)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def publish(self, type_: str, **data: Any) -> None:
        msg = {"type": type_, **data}
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass


class EngineProcess:
    """The ``engine`` child process and its pipes."""

    def __init__(
        self,
        argv: list[str],
        on_event: Callable[[dict], None],
        on_stderr: Callable[[str], None],
        on_exit: Callable[[int], None],
    ):
        self.argv = argv
        self.on_event = on_event
        self.on_stderr = on_stderr
        self.on_exit = on_exit
        self.proc: subprocess.Popen | None = None
        self._send_lock = threading.Lock()
        self._readers: list[threading.Thread] = []

    def start(self) -> None:
        env = dict(os.environ)
        env.update(
            {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
        )
        self.proc = subprocess.Popen(
            self.argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            creationflags=winutil.CREATE_NO_WINDOW if winutil.IS_WINDOWS else 0,
        )
        winutil.assign_to_kill_job(self.proc.pid)  # the engine never outlives the panel
        self._readers = [
            threading.Thread(
                target=self._read_stdout, name="engine-stdout", daemon=True
            ),
            threading.Thread(
                target=self._read_stderr, name="engine-stderr", daemon=True
            ),
        ]
        for t in self._readers:
            t.start()
        threading.Thread(target=self._wait, name="engine-wait", daemon=True).start()

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def send(self, cmd: dict[str, Any]) -> bool:
        if not self.alive or self.proc is None or self.proc.stdin is None:
            return False
        data = (json.dumps(cmd, ensure_ascii=False) + "\n").encode("utf-8")
        with self._send_lock:
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except OSError:
                return False
        return True

    def stop(self, timeout: float = 6.0) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        self.send({"cmd": "stop"})
        try:
            proc.wait(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            pass
        if (
            winutil.IS_WINDOWS
        ):  # the venv launcher starts the real interpreter as a child: kill the tree
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                creationflags=winutil.CREATE_NO_WINDOW,
            )
        else:
            proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        for raw in self.proc.stdout:
            text = raw.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                self.on_stderr(text)
                continue
            if isinstance(obj, dict):
                self.on_event(obj)

    def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        for raw in self.proc.stderr:
            text = raw.decode("utf-8", errors="replace").rstrip()
            if text:
                self.on_stderr(text)

    def _wait(self) -> None:
        assert self.proc is not None
        code = self.proc.wait()
        for t in self._readers:  # let the last events (fatal, stopped) through first
            t.join(timeout=3.0)
        self.on_exit(code)


class Controller:
    def __init__(
        self, config_path: Path | None = None, *, shots_dir: Path | None = None
    ):
        self.config_path = config_path
        self.config_error = ""
        try:
            self.cfg = load_config(config_path)
        except (
            Exception
        ) as exc:  # a hand-edited mentor.toml with a mistake: open anyway, on defaults
            self.cfg = MentorConfig()
            self.config_error = str(exc)
        self.hub = EventHub()
        self.engine: EngineProcess | None = None
        self.engine_state = "stopped"  # stopped | starting | running | stopping
        self.engine_ready: dict[str, Any] = {}
        self.engine_status: dict[str, Any] = {}
        self.engine_fatal = ""
        self.engine_settings_stamp = 0.0
        self.settings_stamp = time.time()
        self.transcript: deque[dict[str, Any]] = deque(maxlen=200)
        self.logs: deque[dict[str, Any]] = deque(maxlen=600)
        self.checks: list[dict[str, Any]] = []
        self.checks_at = 0.0
        self.tasks: dict[str, dict[str, Any]] = {}
        self.devices: dict[str, list[str]] = {"input": [], "output": []}
        self.qoder_model_list: list[str] = []
        self.sapi_voice_list: list[str] = []
        self.last_export: str = ""
        self.shots_dir = shots_dir
        self._expected_fp = ""
        self._lock = threading.RLock()
        self._closing = False

    # ------------------------------------------------------------------
    # Life cycle
    # ------------------------------------------------------------------

    def start_background(self) -> None:
        threading.Thread(target=self._load_devices, daemon=True).start()
        self.run_task("checks", self._task_checks, online=False)
        # One click: opening the panel starts the mentor (not in the screenshot self-test).
        if (
            self.cfg.panel.auto_start
            and self.shots_dir is None
            and not self.config_error
        ):
            try:
                self.engine_start()
            except OSError as exc:
                self._log("error", f"自动启动失败：{exc}")

    def shutdown(self) -> None:
        self._closing = True
        engine = self.engine
        if engine is not None and engine.alive:
            engine.stop(timeout=4.0)

    # ------------------------------------------------------------------
    # Logging and events
    # ------------------------------------------------------------------

    def _log(self, level: str, text: str, source: str = "panel") -> None:
        entry = {
            "ts": round(time.time(), 3),
            "level": level,
            "text": text,
            "source": source,
        }
        self.logs.append(entry)
        self.hub.publish("log", **entry)

    def toast(self, text: str, level: str = "info") -> None:
        self.hub.publish("toast", text=text, level=level)

    # ------------------------------------------------------------------
    # Engine
    # ------------------------------------------------------------------

    def _set_engine_state(self, state: str) -> None:
        self.engine_state = state
        self.hub.publish(
            "engine",
            state=state,
            pid=self.engine.proc.pid if self.engine and self.engine.proc else None,
            fatal=self.engine_fatal,
            ready=self.engine_ready,
            restart_needed=self.restart_needed,
        )

    @property
    def restart_needed(self) -> bool:
        return (
            self.engine_state == "running"
            and self.settings_stamp > self.engine_settings_stamp
        )

    def engine_start(self) -> dict[str, Any]:
        with self._lock:
            if self.engine is not None and self.engine.alive:
                return {"already": True}
            self.engine_fatal = ""
            self.engine_ready = {}
            self.engine_status = {}
            self.engine_settings_stamp = time.time()
            argv = engine_argv(self.config_path)
            # Callbacks of an engine that was replaced (restart) must not touch the new one's state.
            engine = EngineProcess(
                argv,
                lambda ev: self._on_engine_event(ev) if self.engine is engine else None,
                lambda line: (
                    self._on_engine_stderr(line) if self.engine is engine else None
                ),
                lambda code: (
                    self._on_engine_exit(code) if self.engine is engine else None
                ),
            )
            self.engine = engine
            try:
                self.engine.start()
            except OSError as exc:
                self.engine = None
                self.engine_fatal = f"启动失败：{exc}"
                self._set_engine_state("stopped")
                raise
            self._set_engine_state("starting")
            self._log("info", "正在启动导师…")
        return {"started": True}

    def engine_stop(self) -> dict[str, Any]:
        engine = self.engine
        if engine is None or not engine.alive:
            return {"already": True}
        self._set_engine_state("stopping")
        threading.Thread(target=engine.stop, daemon=True).start()
        return {"stopping": True}

    def engine_restart(self) -> dict[str, Any]:
        def go() -> None:
            engine = self.engine
            if engine is not None and engine.alive:
                self._set_engine_state("stopping")
                engine.stop()
            for _ in range(50):
                if self.engine_state == "stopped":
                    break
                time.sleep(0.1)
            try:
                self.engine_start()
            except OSError as exc:
                self._log("error", f"重启失败：{exc}")

        threading.Thread(target=go, daemon=True).start()
        return {"restarting": True}

    def _on_engine_event(self, ev: dict[str, Any]) -> None:
        kind = ev.get("type")
        if kind == "ready":
            self.engine_ready = {k: v for k, v in ev.items() if k not in ("type", "ts")}
            for note in self.engine_ready.get("notes") or []:
                self._log("warning", note, "engine")
            self._set_engine_state("running")
            self._log("info", "导师已就绪")
        elif kind == "status":
            self.engine_status = {k: v for k, v in ev.items() if k != "type"}
        elif kind in ("question", "answer_done", "answer_cancelled", "say", "error"):
            self.transcript.append(ev)
            if kind == "error":
                self._log("error", str(ev.get("text", "")), "engine")
        elif kind == "log":
            self._log(str(ev.get("level", "info")), str(ev.get("text", "")), "engine")
            return
        elif kind == "fatal":
            self.engine_fatal = str(ev.get("text", ""))
            self._log("error", self.engine_fatal, "engine")
        self.hub.publish("engine_event", event=ev)

    def _on_engine_stderr(self, line: str) -> None:
        self._log("debug", line, "engine-stderr")

    def _on_engine_exit(self, code: int) -> None:
        if code not in (0, None) and not self.engine_fatal and not self._closing:
            tail = [
                e["text"]
                for e in list(self.logs)[-8:]
                if e["source"] == "engine-stderr"
            ]
            self.engine_fatal = f"导师意外退出（代码 {code}）" + (
                f"：{tail[-1][:200]}" if tail else ""
            )
            self._log("error", self.engine_fatal)
        elif code in (0, None):
            self._log("info", "导师已停止")
        self._set_engine_state("stopped")

    def engine_command(self, cmd: dict[str, Any]) -> dict[str, Any]:
        engine = self.engine
        if (
            engine is None
            or not engine.alive
            or self.engine_state not in ("running", "starting")
        ):
            raise RuntimeError("导师还没有启动")
        if not engine.send(cmd):
            raise RuntimeError("和导师进程的连接断了")
        return {"sent": True}

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------

    def run_task(
        self, name: str, fn: Callable[..., Any], **kwargs: Any
    ) -> dict[str, Any]:
        with self._lock:
            current = self.tasks.get(name)
            if current and current.get("state") == "running":
                return {"already": True}
            self.tasks[name] = {
                "state": "running",
                "progress": None,
                "message": "开始……",
                "started": time.time(),
            }
        self.hub.publish("task", name=name, **self.tasks[name])
        last = {"t": 0.0}

        def progress(message: str, fraction: float | None = None) -> None:
            info = self.tasks[name]
            info["message"] = message
            info["progress"] = fraction
            now = time.monotonic()
            if now - last["t"] > 0.25 or fraction in (0.0, 1.0):
                last["t"] = now
                self.hub.publish("task", name=name, **info)

        def runner() -> None:
            try:
                result = fn(progress, **kwargs)
                self.tasks[name] = {
                    "state": "done",
                    "progress": 1.0,
                    "message": "完成",
                    "result": result,
                    "finished": time.time(),
                }
            except Exception as exc:
                log.exception("task %s failed", name)
                self.tasks[name] = {
                    "state": "failed",
                    "progress": None,
                    "message": str(exc)[:500],
                    "finished": time.time(),
                }
                self._log("error", f"{TASK_LABELS.get(name, name)}失败：{exc}")
            self.hub.publish("task", name=name, **self.tasks[name])
            if name != "checks":
                self.hub.publish("state_changed")

        threading.Thread(target=runner, name=f"task-{name}", daemon=True).start()
        return {"started": True}

    # -- individual tasks --------------------------------------------------

    def _task_checks(
        self, progress: Callable, online: bool = False
    ) -> list[dict[str, Any]]:
        from civ_mcp.mentor.checks import run_checks

        progress("正在检查……", None)
        checks = [c.to_dict() for c in run_checks(self.cfg, online=online)]
        self.checks = checks
        self.checks_at = time.time()
        self.hub.publish("checks", checks=checks, at=self.checks_at)
        return checks

    def _task_install_mod(self, progress: Callable) -> dict[str, Any]:
        from civ_mcp.mentor.game import observer_mod as om
        from civ_mcp.sources.paths import get_mods_dir

        progress("生成并检查 Mod（只读检查）……", 0.2)
        dest = om.install_fresh(get_mods_dir())
        fp = om.installed_fingerprint(dest)
        self._log("info", f"观察 Mod 已安装到 {dest}（指纹 {fp}）")
        self._refresh_checks_soon()
        return {"path": str(dest), "fingerprint": fp}

    def _task_export_mod(self, progress: Callable) -> dict[str, Any]:
        from civ_mcp.mentor.game import observer_mod as om

        progress("打包……", 0.3)
        zip_path, fp = om.export_package(self.cfg.data_dir / "exports")
        self.last_export = str(zip_path)
        self._log("info", f"已生成给朋友的安装包：{zip_path}")
        try:
            winutil.open_path(zip_path, select=True)
        except OSError:
            pass
        return {"path": str(zip_path), "fingerprint": fp}

    def _task_download_model(
        self, progress: Callable, mirror: str = "", proxy: str = "", force: bool = False
    ) -> dict[str, Any]:
        from civ_mcp.mentor.setup_tasks import download_sensevoice
        from civ_mcp.mentor.stt.sensevoice import SenseVoiceSTT

        target = download_sensevoice(
            self.cfg, mirror=mirror, proxy=proxy, force=force, progress=progress
        )
        progress("加载模型试一下……", None)
        t0 = time.perf_counter()
        SenseVoiceSTT(
            target, num_threads=self.cfg.stt.num_threads, language=self.cfg.stt.language
        ).warmup()
        self._refresh_checks_soon()
        return {"path": str(target), "load_s": round(time.perf_counter() - t0, 1)}

    def _task_install_qoder(
        self, progress: Callable, proxy: str = ""
    ) -> dict[str, Any]:
        from civ_mcp.mentor.setup_tasks import install_qoder_cli

        path, version = install_qoder_cli(self.cfg, proxy=proxy, progress=progress)
        self._refresh_checks_soon()
        return {"path": str(path), "version": version}

    def _qoder_exe(self) -> str:
        from civ_mcp.mentor.llm.cli_backend import resolve_qoder_cli

        provider = self.cfg.providers.get("qodercn")
        exe, reason = resolve_qoder_cli(
            provider.cli if provider else "", self.cfg.data_dir / "bin"
        )
        if exe is None:
            raise RuntimeError(reason)
        return exe

    def _task_qoder_status(self, progress: Callable) -> dict[str, Any]:
        from civ_mcp.mentor.setup_tasks import qoder_status

        progress("正在询问 Qoder（大约 15 秒）……", None)
        data = qoder_status(
            self._qoder_exe(), self.cfg.data_dir / "cli-workdir" / "qodercn"
        )
        user = data.get("username") or data.get("Username") or data.get("user") or ""
        if isinstance(user, dict):
            user = user.get("name") or user.get("username") or ""
        logged_in = bool(user) or bool(data.get("email") or data.get("Email"))
        # Shown masked: the panel may end up in a screenshot someone shares.
        return {
            "logged_in": logged_in,
            "user": mask_name(str(user)),
            "user_type": str(data.get("userType") or data.get("user_type") or ""),
        }

    def _task_qoder_models(self, progress: Callable) -> list[str]:
        from civ_mcp.mentor.setup_tasks import qoder_models

        progress("读取模型列表（大约 15 秒）……", None)
        models = qoder_models(
            self._qoder_exe(), self.cfg.data_dir / "cli-workdir" / "qodercn"
        )
        self.qoder_model_list = models
        return models

    def _task_tts_test(self, progress: Callable, text: str = "") -> dict[str, Any]:
        from civ_mcp.mentor import app
        from civ_mcp.mentor.audio.devices import resolve_device
        from civ_mcp.mentor.audio.player import AudioPlayer

        notes: list[str] = []
        tts = app.build_tts(self.cfg, notes)
        if tts is None:
            raise RuntimeError("；".join(notes) or "没有可用的语音合成")
        text = text.strip() or "你好，我是你的文明6导师。按住说话键就能问我。"
        progress("合成中……", None)
        t0 = time.perf_counter()
        pcm = asyncio.run(tts.synthesize(text))
        synth_s = time.perf_counter() - t0
        player = AudioPlayer(
            device=resolve_device(self.cfg.audio.output_device, "output"),
            volume=self.cfg.tts.volume,
        )
        player.start()
        try:
            progress("播放中……", None)
            player.enqueue(pcm)
            asyncio.run(player.wait_idle())
            time.sleep(0.2)
        finally:
            player.close()
        return {
            "engine": tts.last_engine,
            "synth_s": round(synth_s, 2),
            "audio_s": round(len(pcm) / 48000, 1),
        }

    def _task_mic_test(
        self, progress: Callable, seconds: float = 3.0
    ) -> dict[str, Any]:
        import numpy as np
        import sounddevice as sd

        from civ_mcp.mentor.audio.devices import resolve_device
        from civ_mcp.mentor.audio.mic import SAMPLE_RATE

        seconds = max(1.0, min(8.0, float(seconds)))
        device = resolve_device(self.cfg.audio.input_device, "input")
        progress(f"正在录音 {seconds:.0f} 秒，请说一句话……", None)
        data = sd.rec(
            int(seconds * SAMPLE_RATE),
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="int16",
            device=device,
        )
        sd.wait()
        samples = data.reshape(-1).astype(np.float32)
        rms = float(np.sqrt(np.mean(samples**2))) if samples.size else 0.0
        peak = float(np.max(np.abs(samples))) if samples.size else 0.0
        level_db = 20 * np.log10(max(rms, 1.0) / 32768.0)
        result: dict[str, Any] = {
            "level_db": round(level_db, 1),
            "peak": int(peak),
            "text": None,
        }
        from civ_mcp.mentor.stt.sensevoice import SenseVoiceSTT

        stt = SenseVoiceSTT(
            self.cfg.sensevoice_dir,
            num_threads=self.cfg.stt.num_threads,
            language=self.cfg.stt.language,
        )
        if stt.available():
            progress("识别中……", None)
            result["text"] = stt.transcribe_sync(data.tobytes(), SAMPLE_RATE)
        return result

    def _task_bench(self, progress: Callable) -> dict[str, Any]:
        from civ_mcp.mentor import app
        from civ_mcp.mentor.brain.prompts import system_prompt
        from civ_mcp.mentor.llm.base import ChatMessage

        notes: list[str] = []
        out: dict[str, Any] = {}
        tts = app.build_tts(self.cfg, notes)

        async def go() -> None:
            if tts is not None:
                times = []
                for i in range(3):
                    progress(f"语音合成第 {i + 1} 次……", i / 6)
                    t0 = time.perf_counter()
                    await tts.synthesize("先把学院建在山脚下，下回合就能拿到尤里卡。")
                    times.append(round((time.perf_counter() - t0) * 1000))
                out["tts"] = {"engine": tts.last_engine, "ms": times}
            fast, strategist = app.build_routers(self.cfg, {}, notes)
            if fast is not None and fast.backends:
                progress(f"快速模型（{fast.backends[0].name}）……", 0.6)
                req = fast.request(
                    system_prompt("fast", "light"),
                    [
                        ChatMessage(
                            "user",
                            "文明6里学院区域的相邻加成来自哪些地形？一句话回答。",
                        )
                    ],
                )
                t0 = time.perf_counter()
                first = None
                async for _ in fast.stream(req):
                    if first is None:
                        first = round((time.perf_counter() - t0) * 1000)
                out["fast"] = {
                    "backend": fast.last_backend,
                    "first_token_ms": first,
                    "total_ms": round((time.perf_counter() - t0) * 1000),
                }
                await fast.aclose()
            if strategist is not None:
                await strategist.aclose()

        asyncio.run(go())
        out["notes"] = notes
        return out

    def _task_briefing_preview(self, progress: Callable) -> str:
        from civ_mcp.mentor import app
        from civ_mcp.mentor.cli import _prime_store

        progress("读取游戏日志……", None)
        mentor = app.build_mentor(self.cfg, audio=False, hud=False)

        async def go() -> str:
            await _prime_store(mentor)
            text = await mentor.briefing.build(
                max_chars=self.cfg.coach.briefing_max_chars
            )
            return mentor.store.status_line() + "\n\n" + (text or "（还没有对局数据）")

        return asyncio.run(go())

    def _task_sapi_voices(self, progress: Callable) -> list[str]:
        from civ_mcp.mentor.tts.sapi import SapiTTS

        voices = SapiTTS("").list_voices()
        self.sapi_voice_list = voices
        return voices

    def _refresh_checks_soon(self) -> None:
        threading.Timer(
            0.5, lambda: self.run_task("checks", self._task_checks, online=False)
        ).start()

    def _load_devices(self) -> None:
        try:
            import sounddevice as sd

            from civ_mcp.mentor.audio.devices import list_devices
            from civ_mcp.mentor.checks import is_virtual_audio

            devices = list_devices()
            first_api = (
                devices[0]["hostapi"] if devices else ""
            )  # MME: the names resolve_device matches first
            pick = [d for d in devices if d["hostapi"] == first_api] or devices
            defaults = {}
            for slot, kind in ((0, "input"), (1, "output")):
                index = sd.default.device[slot]
                defaults[kind] = (
                    devices[index]["name"]
                    if isinstance(index, int) and 0 <= index < len(devices)
                    else ""
                )
            names = [d["name"] for d in pick]
            self.devices = {
                "input": list(
                    dict.fromkeys(d["name"] for d in pick if d["inputs"] > 0)
                ),
                "output": list(
                    dict.fromkeys(d["name"] for d in pick if d["outputs"] > 0)
                ),
                "default_input": defaults["input"],
                "default_output": defaults["output"],
                "virtual": [
                    n
                    for n in dict.fromkeys(names + list(defaults.values()))
                    if n and is_virtual_audio(n)
                ],
            }
        except Exception as exc:
            self._log("warning", f"读取音频设备失败：{exc}")

    # ------------------------------------------------------------------
    # Settings and secrets
    # ------------------------------------------------------------------

    def save_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        changes = form_to_changes(values)
        new_cfg = merge_settings(self.cfg, changes)
        path = save_config(
            new_cfg, self.config_path or self.cfg.source_path or default_config_path()
        )
        new_cfg.source_path = path
        self.cfg = new_cfg
        self.config_error = ""
        self.settings_stamp = time.time()
        self._log("info", f"设置已保存到 {path}")
        self._refresh_checks_soon()
        self.hub.publish("state_changed")
        return {"path": str(path), "restart_needed": self.restart_needed}

    def reset_settings(self) -> dict[str, Any]:
        path = self.config_path or self.cfg.source_path or default_config_path()
        if path.exists():
            backup = path.with_name(path.name + ".bak")
            path.replace(backup)
            self._log("info", f"已恢复默认设置（原文件备份为 {backup.name}）")
        self.cfg = load_config(self.config_path)
        self.config_error = ""
        self.settings_stamp = time.time()
        self._refresh_checks_soon()
        self.hub.publish("state_changed")
        return {"restart_needed": self.restart_needed}

    def set_secret(self, provider: str, value: str) -> dict[str, Any]:
        if provider not in SECRET_PROVIDERS or provider not in self.cfg.providers:
            raise ValueError(f"不支持的密钥：{provider}")
        value = value.strip()
        if not value:
            raise ValueError("没有输入内容")
        if provider == "openai" and not value.startswith("sk-"):
            raise ValueError("OpenAI key 一般以 sk- 开头，请检查是否复制完整")
        set_secret(provider, value, self.cfg.providers[provider].keyring_user)
        self.settings_stamp = time.time()
        self._log("info", f"{provider} 密钥已保存到 Windows 凭据管理器")
        self._refresh_checks_soon()
        self.hub.publish("state_changed")
        return {"restart_needed": self.restart_needed}

    def delete_secret(self, provider: str) -> dict[str, Any]:
        if provider not in SECRET_PROVIDERS or provider not in self.cfg.providers:
            raise ValueError(f"不支持的密钥：{provider}")
        removed = delete_secret(provider, self.cfg.providers[provider].keyring_user)
        self.settings_stamp = time.time()
        self._refresh_checks_soon()
        self.hub.publish("state_changed")
        return {"removed": removed, "restart_needed": self.restart_needed}

    # ------------------------------------------------------------------
    # State for the page
    # ------------------------------------------------------------------

    def mod_state(self) -> dict[str, Any]:
        from civ_mcp.mentor.game import observer_mod as om
        from civ_mcp.sources.paths import get_mods_dir

        mods_dir = get_mods_dir()
        dest = mods_dir / om.MOD_FOLDER
        if not self._expected_fp:  # generating the mod to hash it takes a moment; it never changes while we run
            self._expected_fp = om.expected_fingerprint()
        return {
            "installed": om.installed_fingerprint(dest),
            "expected": self._expected_fp,
            "path": str(dest),
            "mods_dir": str(mods_dir),
            "mods_dir_exists": mods_dir.is_dir(),
            "name": om.MOD_NAME,
            "last_export": self.last_export,
        }

    def components_state(self) -> dict[str, Any]:
        from civ_mcp.mentor.checks import qoder_logged_in
        from civ_mcp.mentor.llm.cli_backend import resolve_cli, resolve_qoder_cli
        from civ_mcp.mentor.stt.sensevoice import find_model_files

        model = find_model_files(self.cfg.sensevoice_dir)
        provider = self.cfg.providers.get("qodercn")
        qexe, qreason = resolve_qoder_cli(
            provider.cli if provider else "", self.cfg.data_dir / "bin"
        )
        agy = self.cfg.providers.get("agy")
        agy_exe = resolve_cli(agy.cli or agy.kind) if agy else None
        return {
            "sensevoice": {
                "ready": model is not None,
                "path": str(self.cfg.sensevoice_dir),
            },
            "qoder": {
                "cli": qexe,
                "reason": qreason,
                "logged_in": qoder_logged_in(self.cfg),
                "models": self.qoder_model_list,
            },
            "agy": {"cli": agy_exe},
        }

    def paths(self) -> dict[str, str]:
        from civ_mcp.mentor import app
        from civ_mcp.sources.paths import get_mods_dir

        return {
            "data_dir": str(self.cfg.data_dir),
            "config": str(
                self.config_path or self.cfg.source_path or default_config_path()
            ),
            "logs_dir": str(app.logs_dir(self.cfg)),
            "mods_dir": str(get_mods_dir()),
            "engine_log": str(self.cfg.data_dir / "engine.log"),
            "exports": str(self.cfg.data_dir / "exports"),
        }

    def state(self) -> dict[str, Any]:
        return {
            "version": __version__,
            "frozen": bool(getattr(sys, "frozen", False)),
            "engine": {
                "state": self.engine_state,
                "pid": self.engine.proc.pid
                if self.engine and self.engine.proc and self.engine.alive
                else None,
                "ready": self.engine_ready,
                "status": self.engine_status,
                "fatal": self.engine_fatal,
                "restart_needed": self.restart_needed,
            },
            "settings": settings_view(self.cfg),
            "config_exists": (
                self.config_path or self.cfg.source_path or default_config_path()
            ).exists(),
            "config_error": self.config_error,
            "secrets": {p: secret_source(self.cfg, p) for p in SECRET_PROVIDERS},
            "options": {
                "edge_voices": EDGE_VOICES,
                "fast_presets": FAST_PRESETS,
                "strategist_presets": STRATEGIST_PRESETS,
                "hotkey_presets": HOTKEY_PRESETS,
                "teaching_levels": TEACHING_LEVELS,
                "devices": self.devices,
                "sapi_voices": self.sapi_voice_list,
                "qoder_models": self.qoder_model_list,
            },
            "checks": self.checks,
            "checks_at": self.checks_at,
            "mod": self.mod_state(),
            "components": self.components_state(),
            "tasks": self.tasks,
            "transcript": list(self.transcript),
            "logs": list(self.logs)[-300:],
            "paths": self.paths(),
            "shots": self.shots_dir is not None,
        }

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------

    def action(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        handlers: dict[str, Callable[[dict[str, Any]], Any]] = {
            "engine_start": lambda b: self.engine_start(),
            "engine_stop": lambda b: self.engine_stop(),
            "engine_restart": lambda b: self.engine_restart(),
            "ask": lambda b: self.engine_command(
                {
                    "cmd": "ask",
                    "text": str(b.get("text", ""))[:2000],
                    "speak": bool(b.get("speak", True)),
                }
            ),
            "ptt": lambda b: self.engine_command(
                {"cmd": "ptt", "down": bool(b.get("down"))}
            ),
            "interrupt": lambda b: self.engine_command({"cmd": "interrupt"}),
            "briefing": lambda b: self.engine_command({"cmd": "briefing"}),
            "clear_history": lambda b: self._clear_history(),
            "save_settings": lambda b: self.save_settings(dict(b.get("values") or {})),
            "reset_settings": lambda b: self.reset_settings(),
            "set_secret": lambda b: self.set_secret(
                str(b.get("provider", "")), str(b.get("value", ""))
            ),
            "delete_secret": lambda b: self.delete_secret(str(b.get("provider", ""))),
            "run_checks": lambda b: self.run_task(
                "checks", self._task_checks, online=bool(b.get("online"))
            ),
            "install_mod": lambda b: self.run_task(
                "install_mod", self._task_install_mod
            ),
            "uninstall_mod": lambda b: self._uninstall_mod(),
            "export_mod": lambda b: self.run_task("export_mod", self._task_export_mod),
            "download_model": lambda b: self.run_task(
                "download_model",
                self._task_download_model,
                mirror=str(b.get("mirror", "")),
                proxy=str(b.get("proxy", "")),
                force=bool(b.get("force")),
            ),
            "install_qoder": lambda b: self.run_task(
                "install_qoder", self._task_install_qoder, proxy=str(b.get("proxy", ""))
            ),
            "qoder_login": lambda b: self._qoder_login(),
            "qoder_status": lambda b: self.run_task(
                "qoder_status", self._task_qoder_status
            ),
            "qoder_models": lambda b: self.run_task(
                "qoder_models", self._task_qoder_models
            ),
            "tts_test": lambda b: self.run_task(
                "tts_test", self._task_tts_test, text=str(b.get("text", ""))[:300]
            ),
            "mic_test": lambda b: self.run_task(
                "mic_test", self._task_mic_test, seconds=float(b.get("seconds", 3))
            ),
            "bench": lambda b: self.run_task("bench", self._task_bench),
            "briefing_preview": lambda b: self._briefing_preview(),
            "sapi_voices": lambda b: self.run_task(
                "sapi_voices", self._task_sapi_voices
            ),
            "refresh_devices": lambda b: self._refresh_devices(),
            "open_path": lambda b: self._open_path(str(b.get("which", ""))),
            "create_shortcut": lambda b: self._create_shortcut(),
            "client_log": lambda b: self._client_log(
                str(b.get("level", "info")), str(b.get("text", ""))
            ),
            "_shot": lambda b: self._shot(str(b.get("page", "page"))),
            "_shots_done": lambda b: self._shots_done(),
        }
        handler = handlers.get(name)
        if handler is None:
            raise KeyError(f"unknown action {name!r}")
        result = handler(body)
        return result if isinstance(result, dict) else {"result": result}

    def _client_log(self, level: str, text: str) -> dict[str, Any]:
        """Errors from the page's own script, so they show up in the log and in gui-console.log."""
        level = level if level in ("debug", "info", "warning", "error") else "info"
        text = text[:1000]
        log.log(logging.ERROR if level == "error" else logging.INFO, "page: %s", text)
        self._log(level, text, "page")
        return {"logged": True}

    def _clear_history(self) -> dict[str, Any]:
        self.transcript.clear()
        if self.engine is not None and self.engine.alive:
            self.engine.send({"cmd": "clear_history"})
        return {"cleared": True}

    def _uninstall_mod(self) -> dict[str, Any]:
        from civ_mcp.mentor.game import observer_mod as om
        from civ_mcp.sources.paths import get_mods_dir

        removed = om.uninstall_mod(get_mods_dir())
        self._log("info", "观察 Mod 已卸载" if removed else "观察 Mod 本来就没有安装")
        self._refresh_checks_soon()
        self.hub.publish("state_changed")
        return {"removed": removed}

    def _qoder_login(self) -> dict[str, Any]:
        exe = self._qoder_exe()
        workdir = self.cfg.data_dir / "cli-workdir" / "qodercn"
        workdir.mkdir(parents=True, exist_ok=True)
        winutil.open_console([exe, "login"], cwd=workdir, title="Qoder CN 登录")
        self._log("info", "已打开 Qoder 登录窗口；在浏览器里登录后回到这里点“检查登录”")
        return {"opened": True}

    def _briefing_preview(self) -> dict[str, Any]:
        if (
            self.engine is not None
            and self.engine.alive
            and self.engine_state == "running"
        ):
            self.engine.send({"cmd": "dump_briefing"})
            return {"via": "engine"}
        return self.run_task("briefing_preview", self._task_briefing_preview)

    def _refresh_devices(self) -> dict[str, Any]:
        self._load_devices()
        return {"devices": self.devices}

    def _open_path(self, which: str) -> dict[str, Any]:
        paths = self.paths()
        if which not in paths:
            raise ValueError(f"unknown path {which!r}")
        target = Path(paths[which])
        if which in ("exports", "data_dir", "mods_dir"):
            target.mkdir(parents=True, exist_ok=True)
        if which == "config" and not target.exists():
            save_config(self.cfg, target)
        winutil.open_path(target, select=which in ("config", "engine_log"))
        return {"opened": str(target)}

    def shortcut_target(self) -> tuple[Path, str, Path]:
        """(program, arguments, working directory) for a desktop shortcut."""
        if getattr(sys, "frozen", False):
            exe = Path(sys.executable)
            return exe, "", exe.parent
        exe = Path(sys.executable)
        pyw = exe.with_name("pythonw.exe")
        repo = Path(__file__).resolve().parents[4]
        return (pyw if pyw.exists() else exe), "-m civ_mcp.mentor gui", repo

    def _create_shortcut(self) -> dict[str, Any]:
        target, args, workdir = self.shortcut_target()
        icon = target if getattr(sys, "frozen", False) else None
        link = winutil.desktop_dir() / "文明6语音导师.lnk"
        winutil.create_shortcut(
            link,
            target,
            args=args,
            workdir=workdir,
            icon=icon,
            description="文明6 语音导师控制面板",
        )
        self._log("info", f"已在桌面创建快捷方式：{link}")
        return {"path": str(link)}

    # -- screenshot self-test (civ-mentor gui --screenshot DIR) -------------

    def _shot(self, page: str) -> dict[str, Any]:
        if self.shots_dir is None:
            raise RuntimeError("screenshot mode is off")
        from civ_mcp.mentor.gui.app import WINDOW_TITLE

        path = self.shots_dir / f"{page}.png"
        ok = winutil.capture_own_window(WINDOW_TITLE, path)
        return {"saved": str(path) if ok else ""}

    def _shots_done(self) -> dict[str, Any]:
        if self.shots_dir is None:
            raise RuntimeError("screenshot mode is off")
        from civ_mcp.mentor.gui.app import WINDOW_TITLE

        threading.Timer(0.3, lambda: winutil.close_own_window(WINDOW_TITLE)).start()
        return {"closing": True}
