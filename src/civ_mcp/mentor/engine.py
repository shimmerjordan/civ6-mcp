"""The mentor as a child process of the control panel (``civ-mentor engine``).

The panel starts this process and talks to it over pipes, one JSON object per
line. stdout carries events (``hello``, ``ready``, ``status`` every second,
``listening`` when the talk key goes down, ``hearing`` once a voice comes in,
``recognizing`` when it comes up, ``idle``, ``question``, ``step`` (what the
answer being prepared is doing), ``answer_partial``, ``answer_done``, ``say``,
``hud``, ``devices`` after following Windows to another sound device,
``mic_test`` / ``mic_level`` / ``mic_test_done`` during a microphone test,
``depth`` when the thinking depth changed (panel, voice or the in-game
panel), ``log``, ``error``, ``stopped``); stdin carries commands::

    {"cmd": "ask", "text": "...", "speak": true}   a typed question
    {"cmd": "ptt", "down": true|false}             the panel's talk button
    {"cmd": "interrupt"}                           stop thinking and speaking now
    {"cmd": "briefing"}                            turn reminder now
    {"cmd": "dump_briefing"}                       send the data the model sees
    {"cmd": "clear_history"}                       forget the conversation
    {"cmd": "set_depth", "level": "fast"}          fast | normal | deep | custom
    {"cmd": "mic_test", "seconds": 4}              record and recognise locally
    {"cmd": "stop"}                                shut down

When stdin closes (the panel went away) the engine shuts down, and every
process it started (warm Qoder processes) dies with it through a Windows job.
Keeping the engine in its own process means a crash in audio or speech code
never takes the panel down, and "stop" always frees the microphone.
"""

from __future__ import annotations

import asyncio
import json
import logging
import logging.handlers
import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from civ_mcp.mentor import __version__

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
PARTIAL_MIN_GAP_S = 0.12
STATUS_EVERY_S = 1.0


class EventWriter:
    """Thread-safe JSON-lines writer."""

    def __init__(self, write_line: Callable[[str], None]):
        self._write_line = write_line
        self._lock = threading.Lock()
        self.closed = False

    def emit(self, type_: str, **data: Any) -> None:
        if self.closed:
            return
        line = json.dumps(
            {"type": type_, "ts": round(time.time(), 3), **data},
            ensure_ascii=False,
            default=str,
        )
        with self._lock:
            try:
                self._write_line(line + "\n")
            except (OSError, ValueError):
                self.closed = True  # the panel is gone


def pipe_writer(stream: Any) -> Callable[[str], None]:
    """Write UTF-8 to a text stream's binary buffer, whatever the console code page is."""
    out = getattr(stream, "buffer", None)
    if out is None:

        def write_text(line: str) -> None:
            stream.write(line)
            stream.flush()

        return write_text

    def write_bytes(line: str) -> None:
        out.write(line.encode("utf-8"))
        out.flush()

    return write_bytes


class EventBridge:
    """Mentor events -> panel events, with answer text coalesced to a few updates a second."""

    def __init__(self, writer: EventWriter, *, min_gap_s: float = PARTIAL_MIN_GAP_S):
        self.writer = writer
        self.min_gap_s = min_gap_s
        self._last_partial = 0.0
        self._pending: dict[str, Any] | None = None

    def __call__(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "answer_partial":
            now = time.monotonic()
            if now - self._last_partial < self.min_gap_s:
                self._pending = data
                return
            self._last_partial = now
            self._pending = None
        elif kind in ("answer_done", "answer_cancelled", "error"):
            self._pending = None
        self.writer.emit(kind, **data)

    def flush(self) -> None:
        pending, self._pending = self._pending, None
        if pending is not None:
            self._last_partial = time.monotonic()
            self.writer.emit("answer_partial", **pending)


class IpcHud:
    """Forwards to the subtitle overlay (when there is one) and tells the panel what it shows."""

    def __init__(self, inner: Any, writer: EventWriter):
        self.inner = inner
        self.writer = writer

    def show(self, state: str, text: str = "") -> None:
        if self.inner is not None:
            self.inner.show(state, text)
        if state != "answer":  # answer text reaches the panel through answer_partial
            self.writer.emit("hud", state=state, text=text)

    def suspend(self, hidden: bool) -> None:
        if self.inner is not None:
            self.inner.suspend(hidden)
        self.writer.emit("hud_suspended", hidden=hidden)

    def speaking(self, on: bool) -> None:
        speaking = getattr(self.inner, "speaking", None)
        if speaking is not None:
            speaking(on)

    def close(self) -> None:
        if self.inner is not None:
            self.inner.close()


class PanelLogHandler(logging.Handler):
    def __init__(self, writer: EventWriter):
        super().__init__(level=logging.WARNING)
        self.writer = writer

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.writer.emit(
                "log",
                level=record.levelname.lower(),
                text=f"{record.name}: {record.getMessage()}"[:600],
            )
        except Exception:
            pass


def status_payload(mentor: Any) -> dict[str, Any]:
    store = mentor.store
    hb_age = time.time() - store.heartbeat_at if store.heartbeat_at else None
    if store.observer_alive():
        source = "mod"
    elif store.sections:
        source = "mod_stale"
    elif store.clock.state.turn is not None:
        source = "netlog"
    else:
        source = "none"
    me = (
        store.player_label(store.local_player) if store.local_player is not None else ""
    )
    return {
        "turn": store.turn,
        "local_active": store.local_turn_active(),
        "waiting": [store.player_label(p) for p in store.waiting_on()],
        "source": source,
        "heartbeat_age": round(hb_age, 1) if hb_age is not None else None,
        "sections": sorted(store.sections),
        "window": mentor.window_mode,
        "me": me,
        "activity": mentor.activity(),
        "line": store.status_line(),
        "depth": getattr(mentor, "depth", ""),
        "memory": mentor.conversation.stats()
        if hasattr(mentor.conversation, "stats")
        else {},
    }


def handle_command(mentor: Any, writer: EventWriter, cmd: dict[str, Any]) -> None:
    """Run one panel command on the event loop thread."""
    name = cmd.get("cmd")
    if name == "ask":
        mentor.ask(str(cmd.get("text") or ""), speak=bool(cmd.get("speak", True)))
    elif name == "ptt":
        if cmd.get("down"):
            mentor.ptt_down()
        else:
            mentor.ptt_up()
    elif name == "interrupt":
        mentor.interrupt()
        mentor.hud.show("idle", "")
    elif name == "briefing":
        mentor.briefing_now()
    elif name == "dump_briefing":

        async def dump() -> None:
            text = await mentor.briefing.build(
                max_chars=mentor.cfg.coach.briefing_max_chars
            )
            writer.emit("briefing_text", text=text or "（还没有对局数据）")

        mentor._spawn(dump())
    elif name == "clear_history":
        mentor.conversation.clear()
        writer.emit("log", level="info", text="已清空对话记录")
    elif name == "set_depth":
        mentor.set_depth(str(cmd.get("level") or ""), source="panel")
    elif name == "say":
        mentor._spawn(mentor.say(str(cmd.get("text") or "")))
    elif name == "mic_test":
        try:
            seconds = float(cmd.get("seconds", 4))
        except (TypeError, ValueError):
            seconds = 4.0
        mentor.start_mic_test(seconds)
    elif name == "stop":
        mentor.stop()
    else:
        writer.emit("error", text=f"未知命令：{name}")


async def warm_stt(stt: Any, writer: EventWriter) -> None:
    """Load the speech recognisers now, and say which ones work (only those)."""
    from civ_mcp.mentor import deps

    if stt is None or not hasattr(stt, "warmup"):
        return
    t0 = time.perf_counter()
    try:
        await asyncio.to_thread(stt.warmup)
    except Exception as exc:
        writer.emit("error", text=f"语音识别不可用：{deps.explain(exc)}")
        return
    failed = getattr(stt, "warmup_errors", {}) or {}
    for name, exc in failed.items():
        writer.emit(
            "log",
            level="warning",
            text=f"语音识别 {name} 加载失败，改用备用：{deps.explain(exc)}",
        )
    working = [
        getattr(e, "name", "")
        for e in getattr(stt, "engines", [])
        if getattr(e, "name", "") not in failed
    ]
    writer.emit(
        "log",
        level="info",
        text=f"语音识别已就绪：{'、'.join(working) or stt.name}"
        f"（加载 {time.perf_counter() - t0:.1f} 秒）",
    )


async def serve(
    mentor: Any,
    writer: EventWriter,
    bridge: EventBridge,
    stdin: Any,
    *,
    ready_info: dict[str, Any],
) -> None:
    loop = asyncio.get_running_loop()

    def reader() -> None:
        source = getattr(stdin, "buffer", stdin)
        for raw in source:
            text = (
                raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
            )
            text = text.strip()
            if not text:
                continue
            try:
                cmd = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(cmd, dict):
                loop.call_soon_threadsafe(handle_command, mentor, writer, cmd)
        loop.call_soon_threadsafe(mentor.stop)  # stdin closed: the panel is gone

    if stdin is not None:
        threading.Thread(target=reader, name="engine-stdin", daemon=True).start()

    async def ticker() -> None:
        last_status = 0.0
        while True:
            bridge.flush()
            now = time.monotonic()
            if now - last_status >= STATUS_EVERY_S:
                last_status = now
                try:
                    writer.emit("status", **status_payload(mentor))
                except Exception:
                    log.debug("status failed", exc_info=True)
            await asyncio.sleep(0.2)

    tick = asyncio.ensure_future(ticker())
    mentor._spawn(warm_stt(mentor.parts.stt, writer))
    writer.emit("ready", **ready_info)
    try:
        await mentor.run()
    finally:
        tick.cancel()
        await asyncio.gather(tick, return_exceptions=True)


def _setup_logging(data_dir: Path, writer: EventWriter, verbose: bool = False) -> None:
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            data_dir / "engine.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
        fh.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
        root.addHandler(fh)
    except OSError:
        pass
    root.addHandler(PanelLogHandler(writer))


def _backend_names(router: Any) -> list[str]:
    if router is None:
        return []
    describe = getattr(router, "describe", None)
    if describe is not None:
        return describe()
    return [b.name for b in getattr(router, "backends", [])]


def run_engine(
    config_path: Path | None = None, *, verbose: bool = False, audio: bool = True
) -> int:
    from civ_mcp.mentor import app, winutil
    from civ_mcp.mentor.config import load_config

    proto = sys.stdout
    if proto is None:  # started without a pipe: nothing to talk to
        return 2
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except Exception:
        pass
    # Stray print() calls from libraries must not corrupt the event stream.
    sys.stdout = (
        sys.stderr
        if sys.stderr is not None
        else open(os.devnull, "w", encoding="utf-8")
    )
    writer = EventWriter(pipe_writer(proto))
    winutil.kill_children_with_me()
    writer.emit(
        "hello", protocol=PROTOCOL_VERSION, pid=os.getpid(), version=__version__
    )
    try:
        cfg = load_config(config_path)
    except Exception as exc:
        writer.emit("fatal", text=f"配置文件有错：{exc}")
        return 1
    _setup_logging(cfg.data_dir, writer, verbose)
    bridge = EventBridge(writer)
    try:
        mentor = app.build_mentor(
            cfg,
            audio=audio,
            hud=cfg.hud.enabled,
            console=lambda text: writer.emit("log", level="info", text=text),
            on_event=bridge,
        )
    except Exception as exc:
        log.exception("engine start-up failed")
        writer.emit("fatal", text=f"导师启动失败：{exc}")
        return 1
    from civ_mcp.mentor.brain.mentor import _NullHud

    mentor.hud = IpcHud(
        None if isinstance(mentor.hud, _NullHud) else mentor.hud, writer
    )
    parts = mentor.parts
    ready_info = {
        "notes": list(parts.notes),
        "hotkeys": list(cfg.hotkey.push_to_talk),
        "mic": parts.mic is not None,
        "speaker": parts.player is not None,
        "stt": [
            getattr(e, "name", type(e).__name__)
            for e in getattr(parts.stt, "engines", [])
        ]
        if parts.stt
        else [],
        "tts": [
            getattr(e, "name", type(e).__name__)
            for e in getattr(parts.tts, "engines", [])
        ]
        if parts.tts
        else [],
        "fast": _backend_names(parts.fast),
        "strategist": _backend_names(parts.strategist),
        "briefing": (
            ["同快速回答"]
            if parts.briefing is not None and parts.briefing is parts.fast
            else _backend_names(parts.briefing)
        ),
        "hud": mentor.hud.inner is not None,
        "depth": mentor.depth,
    }
    if parts.devices is not None:
        ready_info["devices"] = parts.devices.describe(parts.mic, parts.player)
    code = 0
    try:
        asyncio.run(serve(mentor, writer, bridge, sys.stdin, ready_info=ready_info))
    except Exception as exc:
        log.exception("engine crashed")
        writer.emit("fatal", text=f"导师出错退出：{exc}")
        code = 1
    finally:
        app.close_parts(parts)
        writer.emit("stopped", code=code)
    return code
