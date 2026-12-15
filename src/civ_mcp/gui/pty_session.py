"""Cross-platform interactive pseudo-terminal (ConPTY on Windows, pty on POSIX).

Gives the embedded ``xterm.js`` terminal a genuine TTY so interactive TUI apps
like ``agy`` render 24-bit colors, handle Chinese IME, arrow keys, slash
commands, and live window resizes seamlessly.
"""

from __future__ import annotations

import logging
import os
import shlex
import sys
from pathlib import Path
from typing import Any

from civ_mcp.gui.config import (
    GuiSettings,
    build_augmented_env,
    find_agy_executable,
    find_gemini_executable,
)

log = logging.getLogger(__name__)


def build_shell_argv(
    settings: GuiSettings,
    *,
    launch_agy: bool = False,
    cli_provider: str | None = None,
    resume_id: str | None = None,
) -> list[str]:
    """Build the command argv for the embedded PTY session (supports ``agy`` and ``gemini``)."""
    should_launch = launch_agy or bool(resume_id)
    provider = (cli_provider or getattr(settings, "cli_provider", "agy") or "agy").strip().lower()
    if sys.platform == "win32":
        init_utf8 = (
            "chcp 65001 > $null; "
            "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "$OutputEncoding = [System.Text.Encoding]::UTF8"
        )
        if should_launch:
            cli_cmd = build_cli_launch_command(
                settings, provider=provider, resume_id=resume_id
            )
            return [
                "powershell.exe",
                "-NoLogo",
                "-NoExit",
                "-Command",
                f"{init_utf8}; {cli_cmd}",
            ]
        return [
            "powershell.exe",
            "-NoLogo",
            "-NoExit",
            "-Command",
            init_utf8,
        ]

    shell = os.environ.get("SHELL", "/bin/bash")
    if should_launch:
        cli_cmd = build_cli_launch_command(
            settings, provider=provider, resume_id=resume_id
        )
        return [shell, "-i", "-c", f"{cli_cmd}; exec {shlex.quote(shell)} -i"]
    return [shell, "-i"]


def build_agy_launch_command(
    settings: GuiSettings,
    *,
    resume_id: str | None = None,
) -> str:
    """Construct the shell invocation for ``agy`` honoring mode/model/effort/resume settings."""
    mode = getattr(settings, "agy_mode", "turbo")
    if sys.platform == "win32":
        parts = ["agy"]
        if mode == "turbo":
            parts.append("--dangerously-skip-permissions")
        elif mode in ("auto", "accept-edits", "plan"):
            parts.extend(["--mode", f"'{mode}'"])
        if resume_id:
            parts.extend(["--resume", f"'{resume_id}'"])
        if settings.agy_model:
            parts.extend(["--model", f"'{settings.agy_model}'"])
        if settings.agy_effort:
            parts.extend(["--effort", f"'{settings.agy_effort}'"])
        return " ".join(parts)

    parts = [shlex.quote(find_agy_executable() or "agy")]
    if mode == "turbo":
        parts.append("--dangerously-skip-permissions")
    elif mode in ("auto", "accept-edits", "plan"):
        parts.extend(["--mode", shlex.quote(mode)])
    if resume_id:
        parts.extend(["--resume", shlex.quote(resume_id)])
    if settings.agy_model:
        parts.extend(["--model", shlex.quote(settings.agy_model)])
    if settings.agy_effort:
        parts.extend(["--effort", shlex.quote(settings.agy_effort)])
    return " ".join(parts)


def build_gemini_launch_command(
    settings: GuiSettings,
    *,
    resume_id: str | None = None,
) -> str:
    """Construct the shell invocation for official Gemini CLI (independent OAuth quota)."""
    mode = getattr(settings, "agy_mode", "turbo")
    g_model = getattr(settings, "gemini_model", "") or ""
    if sys.platform == "win32":
        parts = ["gemini", "--skip-trust"]
        if mode == "turbo":
            parts.append("--yolo")
        elif mode in ("auto", "accept-edits"):
            parts.extend(["--approval-mode", "'auto_edit'"])
        elif mode == "plan":
            parts.extend(["--approval-mode", "'plan'"])
        if resume_id:
            parts.extend(["--resume", f"'{resume_id}'"])
        if g_model:
            parts.extend(["--model", f"'{g_model}'"])
        return " ".join(parts)

    parts = [shlex.quote(find_gemini_executable() or "gemini"), "--skip-trust"]
    if mode == "turbo":
        parts.append("--yolo")
    elif mode in ("auto", "accept-edits"):
        parts.extend(["--approval-mode", "auto_edit"])
    elif mode == "plan":
        parts.extend(["--approval-mode", "plan"])
    if resume_id:
        parts.extend(["--resume", shlex.quote(resume_id)])
    if g_model:
        parts.extend(["--model", shlex.quote(g_model)])
    return " ".join(parts)


def build_cli_launch_command(
    settings: GuiSettings,
    *,
    provider: str | None = None,
    resume_id: str | None = None,
) -> str:
    """Dispatch CLI command builder to ``agy`` or ``gemini`` based on active provider."""
    eff = (provider or getattr(settings, "cli_provider", "agy") or "agy").strip().lower()
    if eff == "gemini":
        return build_gemini_launch_command(settings, resume_id=resume_id)
    return build_agy_launch_command(settings, resume_id=resume_id)


class PtySession:
    """Wraps a real ConPTY (Windows) or POSIX PTY child process."""

    def __init__(
        self,
        settings: GuiSettings,
        *,
        rows: int = 30,
        cols: int = 100,
        launch_agy: bool = False,
        cli_provider: str | None = None,
        resume_id: str | None = None,
    ) -> None:
        self.settings = settings
        self.rows = max(5, rows)
        self.cols = max(20, cols)
        self.launch_agy = launch_agy
        self.cli_provider = (cli_provider or getattr(settings, "cli_provider", "agy") or "agy").strip().lower()
        self.resume_id = resume_id
        self._proc: Any = None
        self._posix_fd: int | None = None
        self._posix_pid: int | None = None
        self._closed = False

    def start(self) -> None:
        argv = build_shell_argv(
            self.settings,
            launch_agy=self.launch_agy,
            cli_provider=self.cli_provider,
            resume_id=self.resume_id,
        )
        cwd = self.settings.working_dir
        if not cwd or not Path(cwd).exists():
            cwd = str(Path.cwd())
        env = build_augmented_env()

        if sys.platform == "win32":
            from winpty import PtyProcess

            self._proc = PtyProcess.spawn(
                argv,
                cwd=cwd,
                env=env,
                dimensions=(self.rows, self.cols),
            )
            log.info("Started ConPTY session (%dx%d): %s", self.cols, self.rows, argv[0])
        else:
            import fcntl
            import pty
            import struct
            import termios

            pid, fd = pty.fork()
            if pid == 0:
                os.chdir(cwd)
                os.execvpe(argv[0], argv, env)
            self._posix_pid = pid
            self._posix_fd = fd
            winsize = struct.pack("HHHH", self.rows, self.cols, 0, 0)
            fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)
            log.info("Started POSIX PTY session (%dx%d) pid=%d", self.cols, self.rows, pid)

    def is_alive(self) -> bool:
        if self._closed:
            return False
        if sys.platform == "win32":
            return bool(self._proc is not None and self._proc.isalive())
        if self._posix_pid is None:
            return False
        try:
            pid, _ = os.waitpid(self._posix_pid, os.WNOHANG)
            return pid == 0
        except ChildProcessError:
            return False

    def read_chunk(self, size: int = 4096) -> str:
        """Blocking read of the next PTY output chunk (run via ``asyncio.to_thread``)."""
        if self._closed:
            return ""
        if sys.platform == "win32":
            if self._proc is None:
                return ""
            try:
                data = self._proc.read(size)
                return data if isinstance(data, str) else str(data)
            except EOFError:
                return ""
            except Exception:
                return ""
        if self._posix_fd is None:
            return ""
        try:
            raw = os.read(self._posix_fd, size)
            return raw.decode("utf-8", errors="replace")
        except OSError:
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

                winsize = struct.pack("HHHH", self.rows, self.cols, 0, 0)
                fcntl.ioctl(self._posix_fd, termios.TIOCSWINSZ, winsize)
        except Exception as exc:
            log.debug("PTY resize ignored: %s", exc)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if sys.platform == "win32":
            if self._proc is not None:
                try:
                    if self._proc.isalive():
                        self._proc.terminate(force=True)
                except Exception:
                    pass
                try:
                    self._proc.close()
                except Exception:
                    pass
                self._proc = None
        else:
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
