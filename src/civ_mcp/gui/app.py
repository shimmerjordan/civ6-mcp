"""Desktop GUI window host (pywebview Edge WebView2 + pure-Win32 TopMost & Opacity).

IMPORTANT: Never call ``window.on_top = ...`` or ``window.native.Invoke(...)``
from Python event/HTTP threads! In ``pythonnet`` + WinForms, calling synchronous
``Control.Invoke`` with a Python delegate while holding the Python GIL deadlocks
against the WinForms STA UI thread waiting for the GIL.

Instead, we resolve our own process's top-level ``HWND`` directly via Win32
``user32.dll`` (``ctypes.WinDLL`` releases the GIL across native calls) and use
``SetWindowPos(..., SWP_ASYNCWINDOWPOS)`` + ``SetLayeredWindowAttributes``.
"""

from __future__ import annotations

import logging
import os
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

import uvicorn

from civ_mcp.gui.config import save_settings
from civ_mcp.gui.server import GuiBackendState, WindowBridge, create_gui_app

log = logging.getLogger(__name__)

WINDOW_TITLE = "Civ 6 MCP Advisor · agy"


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _find_own_window_hwnd_win32(expected_title: str = WINDOW_TITLE) -> int:
    """Find this process's visible top-level GUI HWND via pure Win32 (zero pythonnet)."""
    if sys.platform != "win32":
        return 0
    import win32gui
    import win32process

    my_pid = os.getpid()
    found: list[int] = []

    def _cb(hwnd: int, _: None) -> bool:
        if not win32gui.IsWindowVisible(hwnd):
            return True
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid != my_pid:
            return True
        title = win32gui.GetWindowText(hwnd)
        if expected_title in title:
            found.append(hwnd)
        return True

    try:
        win32gui.EnumWindows(_cb, None)
    except Exception:
        return 0
    return found[0] if found else 0


def _apply_win32_topmost_and_opacity(
    hwnd: int, *, always_on_top: bool, opacity: float
) -> None:
    """Apply TopMost Z-order and layered window opacity via pure Win32 user32 calls."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32

    # 1. Asynchronous TopMost toggle (must declare 64-bit HWND argtypes so -1/-2 sign-extend!)
    set_window_pos = user32.SetWindowPos
    set_window_pos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    set_window_pos.restype = wintypes.BOOL

    HWND_TOPMOST = wintypes.HWND(-1)
    HWND_NOTOPMOST = wintypes.HWND(-2)
    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    SWP_NOACTIVATE = 0x0010
    SWP_ASYNCWINDOWPOS = 0x4000
    insert_after = HWND_TOPMOST if always_on_top else HWND_NOTOPMOST
    set_window_pos(
        wintypes.HWND(hwnd),
        insert_after,
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_ASYNCWINDOWPOS,
    )

    # 2. Layered window alpha (Windows 8+ supports WS_EX_LAYERED with WebView2 DirectComposition)
    GWL_EXSTYLE = -20
    WS_EX_LAYERED = 0x00080000
    LWA_ALPHA = 0x00000002
    clamped = max(0.40, min(1.0, float(opacity)))
    alpha = max(102, min(255, int(round(clamped * 255))))
    style = user32.GetWindowLongW(wintypes.HWND(hwnd), GWL_EXSTYLE)
    if alpha >= 255:
        if style & WS_EX_LAYERED:
            user32.SetLayeredWindowAttributes(wintypes.HWND(hwnd), 0, 255, LWA_ALPHA)
    else:
        if not (style & WS_EX_LAYERED):
            user32.SetWindowLongW(wintypes.HWND(hwnd), GWL_EXSTYLE, style | WS_EX_LAYERED)
        user32.SetLayeredWindowAttributes(wintypes.HWND(hwnd), 0, alpha, LWA_ALPHA)


def _get_win32_window_size(hwnd: int) -> tuple[int, int] | None:
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        import win32gui

        l, t, r, b = win32gui.GetWindowRect(hwnd)
        w, h = r - l, b - t
        if w >= 300 and h >= 200:
            return w, h
    except Exception:
        pass
    return None


class PyWebViewBridge(WindowBridge):
    """Controls live ``always_on_top`` and ``opacity`` without touching pythonnet on worker threads."""

    def __init__(self) -> None:
        self.window: Any = None
        self._hwnd: int = 0

    def attach(self, window: Any) -> None:
        self.window = window

    def resolve_hwnd(self) -> int:
        if sys.platform != "win32":
            return 0
        if self._hwnd:
            try:
                import win32gui

                if win32gui.IsWindow(self._hwnd):
                    return self._hwnd
            except Exception:
                pass
        self._hwnd = _find_own_window_hwnd_win32(WINDOW_TITLE)
        return self._hwnd

    def apply_window_prefs(self, *, always_on_top: bool, opacity: float) -> None:
        if sys.platform == "win32":
            hwnd = self.resolve_hwnd()
            if hwnd:
                try:
                    _apply_win32_topmost_and_opacity(
                        hwnd, always_on_top=always_on_top, opacity=opacity
                    )
                except Exception as exc:
                    log.debug("Win32 window prefs update failed: %s", exc)
            return

        # Non-Windows platforms (Cocoa / GTK)
        win = self.window
        if win is not None:
            try:
                win.on_top = bool(always_on_top)
            except Exception as exc:
                log.debug("Failed toggling on_top: %s", exc)


def _ensure_gui_stdio() -> None:
    """Redirect None stdout/stderr under pythonw.exe to ~/.civ6-mcp/gui.log."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        log_path = Path.home() / ".civ6-mcp" / "gui.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = log_path.open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = fh
        if sys.stderr is None:
            sys.stderr = fh
    except OSError:
        pass


def main() -> None:
    """Launch the resizable, always-on-top Civ 6 Advisor desktop GUI."""
    _ensure_gui_stdio()
    logging.basicConfig(level=logging.INFO)
    try:
        import webview
    except ImportError as exc:
        print(
            "GUI dependencies not installed. Run:\n"
            "  uv pip install pywebview pywinpty\n"
            "or:\n"
            "  uv sync --extra gui",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc

    bridge = PyWebViewBridge()
    state = GuiBackendState(window_bridge=bridge)
    app = create_gui_app(state)

    port = _find_free_port()
    uvi_config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        log_config=None,
        ws="auto",
    )
    uvi_server = uvicorn.Server(uvi_config)

    server_thread = threading.Thread(target=uvi_server.run, daemon=True)
    server_thread.start()

    # Wait briefly for loopback server to bind
    deadline = time.monotonic() + 5.0
    while not uvi_server.started and time.monotonic() < deadline:
        time.sleep(0.05)

    cfg = state.settings
    window = webview.create_window(
        title=WINDOW_TITLE,
        url=f"http://127.0.0.1:{port}/",
        width=cfg.width,
        height=cfg.height,
        resizable=True,
        min_size=(460, 340),
        on_top=cfg.always_on_top,
        background_color="#0e131b",
        text_select=True,
    )
    bridge.attach(window)

    def _apply_initial_prefs_delayed() -> None:
        # Wait until WebView2 finishes initializing before applying layered alpha
        for _ in range(30):
            time.sleep(0.15)
            hwnd = bridge.resolve_hwnd()
            if hwnd:
                bridge.apply_window_prefs(
                    always_on_top=state.settings.always_on_top,
                    opacity=state.settings.opacity,
                )
                return

    threading.Thread(target=_apply_initial_prefs_delayed, daemon=True).start()

    if state.settings.http_mcp_auto_start:
        def _auto_start_http_mcp() -> None:
            try:
                res = state.http_mcp.start(state.settings, data_dir=state.data_dir)
                log.info("Auto-start local HTTP MCP: %s", res.get("message"))
            except Exception as exc:
                log.warning("Auto-start local HTTP MCP failed: %s", exc)

        threading.Thread(target=_auto_start_http_mcp, daemon=True).start()

    def _on_closing() -> None:
        try:
            size = _get_win32_window_size(bridge.resolve_hwnd())
            if size is not None:
                state.settings.width, state.settings.height = size
                save_settings(state.settings, state.settings_path)
        except Exception:
            pass
        state.close_all_sessions()
        uvi_server.should_exit = True

    window.events.closing += _on_closing

    try:
        webview.start(gui="edgechromium" if sys.platform == "win32" else None)
    finally:
        state.close_all_sessions()
        uvi_server.should_exit = True
        server_thread.join(timeout=2.0)


if __name__ == "__main__":
    main()
