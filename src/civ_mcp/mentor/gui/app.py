"""The control panel window: ``civ-mentor gui``, ``CivMentor.bat`` or ``CivMentor.exe``.

The page is served by :mod:`civ_mcp.mentor.gui.server` and shown in a WebView2
window (pywebview). Closing the window stops the mentor and everything it
started.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from pathlib import Path

from civ_mcp.mentor import winutil

log = logging.getLogger(__name__)

WINDOW_TITLE = "文明6 语音导师"
MUTEX_NAME = "Local\\CivMentorControlPanel-v1"
STATIC_DIR = Path(__file__).resolve().parent / "static"
ICON_PATH = STATIC_DIR / "icon.ico"
SHOTS_TIMEOUT_S = 120.0


def message_box(text: str, title: str = WINDOW_TITLE, *, error: bool = True) -> None:
    if winutil.IS_WINDOWS:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10 if error else 0x40)
    else:
        print(text, file=sys.stderr)


def _apply_window_prefs_when_shown(controller: object, timeout_s: float = 30.0) -> None:
    """Pin the window and set its opacity as saved, once the window exists."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if controller.apply_window_prefs():  # type: ignore[attr-defined]
            return
        time.sleep(0.2)


def main(config_path: Path | None = None, screenshot: str | None = None) -> int:
    shots_dir = Path(screenshot).resolve() if screenshot else None
    instance = winutil.SingleInstance(MUTEX_NAME)
    if instance.already_running and shots_dir is None:
        if not winutil.bring_window_to_front(WINDOW_TITLE):
            message_box(
                "控制面板已经打开了，请在任务栏里找“文明6 语音导师”。", error=False
            )
        return 0
    try:
        import webview
    except ImportError as exc:
        message_box(
            f"缺少界面组件 pywebview：{exc}\n\n在仓库目录运行：uv sync --extra gui --extra mentor"
        )
        return 1

    from civ_mcp.mentor.gui.controller import Controller
    from civ_mcp.mentor.gui.server import PanelServer

    if shots_dir is not None:
        shots_dir.mkdir(parents=True, exist_ok=True)
    controller = Controller(config_path, shots_dir=shots_dir)
    server = PanelServer(controller, STATIC_DIR)
    server.start()
    controller.start_background()

    webview.create_window(
        WINDOW_TITLE,
        server.page_url(shots=shots_dir is not None),
        width=1240,
        height=840,
        min_size=(980, 660),
        background_color="#10151d",
        text_select=True,
    )
    if shots_dir is not None:  # never leave a test window open
        timer = threading.Timer(
            SHOTS_TIMEOUT_S, lambda: winutil.close_own_window(WINDOW_TITLE)
        )
        timer.daemon = True
        timer.start()
    panel = controller.cfg.panel
    if panel.always_on_top or panel.opacity < 1.0:
        threading.Thread(
            target=_apply_window_prefs_when_shown, args=(controller,), daemon=True
        ).start()
    try:
        webview.start(
            gui="edgechromium", icon=str(ICON_PATH) if ICON_PATH.exists() else None
        )
    except Exception as exc:
        log.exception("window failed")
        message_box(
            f"打不开界面窗口：{exc}\n\n需要 Microsoft Edge WebView2 运行库（Windows 10/11 一般自带）。"
            "\n可以从 https://developer.microsoft.com/microsoft-edge/webview2/ 安装。"
        )
        return 1
    finally:
        controller.shutdown()
        server.stop()
    return 0
