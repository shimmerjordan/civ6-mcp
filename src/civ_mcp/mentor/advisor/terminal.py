"""The panel's terminal: a real console (ConPTY on Windows) streamed to xterm.js.

agy's interface needs a genuine terminal for colours, arrow keys, Chinese input
and resizing. :class:`TerminalManager` keeps one session, buffers its recent
output for a page that (re)connects, and fans the output out to every open
``/api/term`` stream. Messages, each with the session's ``gen`` number:
``reset`` (a new session starts), ``replay`` (the buffered output, sent first on
every connection), ``output``, ``exit``.
"""

from __future__ import annotations

import logging
import os
import queue
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from civ_mcp.mentor import winutil

log = logging.getLogger(__name__)

BUFFER_CHARS = 256_000  # recent output kept for a page that connects later


class PtySession:
    """A child process on a pseudo console (ConPTY or winpty on Windows, pty elsewhere)."""

    def __init__(
        self,
        argv: list[str],
        *,
        cwd: Path | str | None = None,
        env: dict[str, str] | None = None,
        rows: int = 30,
        cols: int = 100,
    ):
        self.argv = argv
        self.cwd = str(cwd) if cwd else os.getcwd()
        self.env = env
        self.rows = max(5, min(200, int(rows)))
        self.cols = max(20, min(400, int(cols)))
        self._proc: Any = None
        self._posix_fd: int | None = None
        self._posix_pid: int | None = None
        self._closed = False

    @property
    def pid(self) -> int | None:
        if sys.platform == "win32":
            return getattr(self._proc, "pid", None)
        return self._posix_pid

    def start(self) -> None:
        env = dict(self.env if self.env is not None else os.environ)
        if sys.platform == "win32":
            from winpty import PtyProcess

            self._proc = PtyProcess.spawn(
                self.argv, cwd=self.cwd, env=env, dimensions=(self.rows, self.cols)
            )
            return
        import fcntl
        import pty
        import struct
        import termios

        pid, fd = pty.fork()
        if pid == 0:  # the child
            os.chdir(self.cwd)
            os.execvpe(self.argv[0], self.argv, env)
        self._posix_pid, self._posix_fd = pid, fd
        fcntl.ioctl(
            fd, termios.TIOCSWINSZ, struct.pack("HHHH", self.rows, self.cols, 0, 0)
        )

    def is_alive(self) -> bool:
        if self._closed:
            return False
        if sys.platform == "win32":
            return bool(self._proc is not None and self._proc.isalive())
        if self._posix_pid is None:
            return False
        try:
            return os.waitpid(self._posix_pid, os.WNOHANG)[0] == 0
        except ChildProcessError:
            return False

    def read_chunk(self, size: int = 4096) -> str:
        """The next output (blocks until there is some); "" at the end."""
        if self._closed:
            return ""
        try:
            if sys.platform == "win32":
                if self._proc is None:
                    return ""
                data = self._proc.read(size)
                return data if isinstance(data, str) else str(data)
            if self._posix_fd is None:
                return ""
            return os.read(self._posix_fd, size).decode("utf-8", errors="replace")
        except (EOFError, OSError):
            return ""
        except Exception:
            log.debug("terminal read failed", exc_info=True)
            return ""

    def write(self, data: str) -> None:
        if self._closed or not data:
            return
        if sys.platform == "win32":
            if self._proc is not None and self._proc.isalive():
                self._proc.write(data)
        elif self._posix_fd is not None:
            os.write(self._posix_fd, data.encode("utf-8"))

    def resize(self, cols: int, rows: int) -> None:
        self.cols = max(20, min(400, int(cols)))
        self.rows = max(5, min(200, int(rows)))
        if self._closed:
            return
        try:
            if sys.platform == "win32":
                if self._proc is not None and self._proc.isalive():
                    self._proc.setwinsize(self.rows, self.cols)
            elif self._posix_fd is not None:
                import fcntl
                import struct
                import termios

                fcntl.ioctl(
                    self._posix_fd,
                    termios.TIOCSWINSZ,
                    struct.pack("HHHH", self.rows, self.cols, 0, 0),
                )
        except Exception as exc:
            log.debug("terminal resize ignored: %s", exc)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if sys.platform == "win32":
            proc, self._proc = self._proc, None
            if proc is not None:
                try:
                    if proc.isalive():
                        proc.terminate(force=True)
                except Exception:
                    pass
                try:
                    proc.close()
                except Exception:
                    pass
            return
        if self._posix_fd is not None:
            try:
                os.close(self._posix_fd)
            except OSError:
                pass
            self._posix_fd = None
        if self._posix_pid is not None:
            try:
                os.kill(self._posix_pid, 9)
            except OSError:
                pass
            self._posix_pid = None


class Subscriber:
    def __init__(self) -> None:
        self.queue: queue.Queue = queue.Queue(maxsize=4000)
        self.overflow = False  # messages were dropped: the stream sends a fresh replay


class TerminalManager:
    """One terminal session at a time, shared by every open page."""

    def __init__(self, session_factory: Callable[..., Any] = PtySession):
        self._factory = session_factory
        self._lock = threading.Lock()
        self._session: Any = None
        self._gen = 0
        self._buffer: deque[str] = deque()
        self._buffered = 0
        self._subs: list[Subscriber] = []
        self.info: dict[str, Any] = {
            "running": False,
            "mode": "",
            "resume_id": "",
            "started": None,
        }

    # -- streams ------------------------------------------------------------

    def subscribe(self) -> tuple[Subscriber, dict[str, Any]]:
        """A new stream and the replay to send first. Its queue holds only what comes later."""
        sub = Subscriber()
        with self._lock:
            self._subs.append(sub)
            return sub, self._snapshot_locked()

    def unsubscribe(self, sub: Subscriber) -> None:
        with self._lock:
            if sub in self._subs:
                self._subs.remove(sub)

    def resync(self, sub: Subscriber) -> dict[str, Any]:
        """After an overflow: forget the queued messages and replay the buffer instead."""
        with self._lock:
            while True:
                try:
                    sub.queue.get_nowait()
                except queue.Empty:
                    break
            sub.overflow = False
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict[str, Any]:
        return {
            "type": "replay",
            "gen": self._gen,
            "data": "".join(self._buffer),
            "running": bool(self.info.get("running")),
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked()

    def _publish_locked(self, msg: dict[str, Any]) -> None:
        for sub in self._subs:
            try:
                sub.queue.put_nowait(msg)
            except queue.Full:
                sub.overflow = True

    def _publish(self, msg: dict[str, Any]) -> None:
        with self._lock:
            self._publish_locked(msg)

    # -- session ------------------------------------------------------------

    @property
    def running(self) -> bool:
        with self._lock:
            return self._session is not None and self._session.is_alive()

    def start(
        self,
        argv: list[str],
        *,
        cwd: Path | str | None,
        env: dict[str, str] | None,
        cols: int = 100,
        rows: int = 30,
        mode: str = "shell",
        resume_id: str = "",
    ) -> int:
        """Replace the current session (if any) with a new one; returns its ``gen``."""
        with self._lock:
            old, self._session = self._session, None
            self._gen += 1
            gen = self._gen
            self._buffer.clear()
            self._buffered = 0
            self.info = {
                "running": False,
                "mode": mode,
                "resume_id": resume_id,
                "started": None,
            }
            self._publish_locked({"type": "reset", "gen": gen})
        if old is not None:
            old.close()
        session = self._factory(argv, cwd=cwd, env=env, rows=rows, cols=cols)
        try:
            session.start()
        except Exception as exc:
            self._publish(
                {"type": "exit", "gen": gen, "text": f"\r\n[终端启动失败] {exc}\r\n"}
            )
            raise RuntimeError(f"终端启动失败：{exc}") from exc
        if session.pid:
            winutil.assign_to_kill_job(
                session.pid
            )  # agy and its MCP server close with the panel
        with self._lock:
            if self._gen != gen:  # replaced while starting
                session.close()
                return gen
            self._session = session
            self.info = {
                "running": True,
                "mode": mode,
                "resume_id": resume_id,
                "started": time.time(),
            }
        threading.Thread(
            target=self._pump, args=(session, gen), name="terminal-read", daemon=True
        ).start()
        return gen

    def _pump(self, session: Any, gen: int) -> None:
        while True:
            chunk = session.read_chunk(4096)
            if chunk:
                with self._lock:
                    if self._gen != gen:
                        return
                    self._buffer.append(chunk)
                    self._buffered += len(chunk)
                    while self._buffered > BUFFER_CHARS and len(self._buffer) > 1:
                        self._buffered -= len(self._buffer.popleft())
                    self._publish_locked({"type": "output", "gen": gen, "data": chunk})
                continue
            if not session.is_alive():
                break
            time.sleep(0.02)
        with self._lock:
            if self._gen != gen:
                return
            self.info["running"] = False
            text = "\r\n[终端会话已结束：点上面的按钮重新开始]\r\n"
            self._buffer.append(text)
            self._publish_locked({"type": "exit", "gen": gen, "text": text})

    def write(self, data: str) -> bool:
        with self._lock:
            session = self._session
        if session is None or not session.is_alive():
            return False
        session.write(data)
        return True

    def resize(self, cols: int, rows: int) -> None:
        with self._lock:
            session = self._session
        if session is not None:
            session.resize(cols, rows)

    def stop(self) -> bool:
        with self._lock:
            session, self._session = self._session, None
        if session is None:
            return False
        session.close()
        return True
