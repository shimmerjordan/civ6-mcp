"""Game window: display mode and screenshots for the model.

Window mode matters for two things:

* the HUD is an ordinary topmost window, so it shows over windowed and
  borderless games but not over exclusive fullscreen (and must never take
  focus there, or the game minimizes); in exclusive fullscreen the mentor
  speaks only;
* screen grabs read what the desktop compositor shows, which in exclusive
  fullscreen is often black. Then ``PrintWindow`` is tried, and if that is
  black too the question goes out without a picture.

Only the game window's client area is captured, never the whole desktop.
"""

from __future__ import annotations

import ctypes
import io
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

QUNS_RUNNING_D3D_FULL_SCREEN = 3
QUNS_BUSY = 2
QUNS_PRESENTATION_MODE = 4
WS_CAPTION = 0x00C00000
GWL_STYLE = -16


@dataclass
class WindowState:
    found: bool
    hwnd: int | None = None
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0
    mode: str = "none"  # none | windowed | borderless | exclusive | unknown
    foreground: bool = False
    app_option: str = ""  # FullScreen value from AppOptions.txt, as a hint

    @property
    def hud_allowed(self) -> bool:
        return self.mode != "exclusive"

    def label(self) -> str:
        names = {
            "none": "未找到游戏窗口",
            "windowed": "窗口模式",
            "borderless": "无边框全屏",
            "exclusive": "独占全屏",
            "unknown": "未知",
        }
        return names.get(self.mode, self.mode)


def app_options_fullscreen() -> str:
    """``FullScreen`` from the game's AppOptions.txt (0 windowed, 1 fullscreen, 2 borderless)."""
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        return ""
    path = (
        Path(base) / "Firaxis Games" / "Sid Meier's Civilization VI" / "AppOptions.txt"
    )
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "FullScreen":
                return parts[1]
    except OSError:
        pass
    return ""


def _notification_state() -> int | None:
    try:
        state = ctypes.c_int(0)
        if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0:
            return state.value
    except Exception:
        pass
    return None


def _monitor_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    from ctypes import wintypes

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    user32 = ctypes.windll.user32
    user32.MonitorFromWindow.restype = wintypes.HANDLE
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    mon = user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
    info = MONITORINFO()
    info.cbSize = ctypes.sizeof(MONITORINFO)
    if not user32.GetMonitorInfoW(mon, ctypes.byref(info)):
        return None
    r = info.rcMonitor
    return r.left, r.top, r.right - r.left, r.bottom - r.top


def classify_mode(
    client: tuple[int, int, int, int],
    monitor: tuple[int, int, int, int] | None,
    has_caption: bool,
    notification_state: int | None,
) -> str:
    """Pure decision used by :func:`detect_window` (kept separate for tests)."""
    if monitor is None:
        return "unknown"
    covers = (
        client[0] <= monitor[0]
        and client[1] <= monitor[1]
        and client[2] >= monitor[2]
        and client[3] >= monitor[3]
    )
    if not covers or has_caption:
        return "windowed"
    if notification_state == QUNS_RUNNING_D3D_FULL_SCREEN:
        return "exclusive"
    return "borderless"


def detect_window() -> WindowState:
    if sys.platform != "win32":
        return WindowState(found=False, mode="unknown")
    try:
        from civ_mcp.sources.screen import find_verified_game_window

        win = find_verified_game_window()
    except Exception as exc:
        log.debug("window lookup failed: %s", exc)
        win = None
    hint = app_options_fullscreen()
    if win is None:
        return WindowState(found=False, app_option=hint)
    hwnd = int(win.window_id)
    user32 = ctypes.windll.user32
    style = user32.GetWindowLongW(hwnd, GWL_STYLE)
    has_caption = (style & WS_CAPTION) == WS_CAPTION
    foreground = user32.GetForegroundWindow() == hwnd
    state = _notification_state() if foreground else None
    mode = classify_mode(
        (win.x, win.y, win.w, win.h), _monitor_rect(hwnd), has_caption, state
    )
    return WindowState(
        found=True,
        hwnd=hwnd,
        x=win.x,
        y=win.y,
        w=win.w,
        h=win.h,
        mode=mode,
        foreground=foreground,
        app_option=hint,
    )


def _is_blank(img) -> bool:
    """True for an all-black (or nearly uniform) frame, as exclusive fullscreen gives."""
    small = img.convert("L").resize((64, 36))
    lo, hi = small.getextrema()
    return hi < 12 or hi - lo < 4


def _cursor_in(win: WindowState) -> tuple[int, int] | None:
    from ctypes import wintypes

    pt = wintypes.POINT()
    if not ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
        return None
    cx, cy = pt.x - win.x, pt.y - win.y
    if 0 <= cx < win.w and 0 <= cy < win.h:
        return cx, cy
    return None


def _grab_mss(win: WindowState):
    import mss
    from PIL import Image

    with mss.MSS() as sct:
        shot = sct.grab({"left": win.x, "top": win.y, "width": win.w, "height": win.h})
        return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def _grab_printwindow(win: WindowState):
    from civ_mcp import game_launcher

    return game_launcher._capture_window_win32(win.hwnd)


@dataclass
class Screenshot:
    data: bytes
    mime: str
    width: int
    height: int
    method: str
    cursor: tuple[int, int] | None


def capture(
    *,
    max_edge: int = 1280,
    jpeg_quality: int = 80,
    mark_cursor: bool = True,
    win: WindowState | None = None,
) -> tuple[Screenshot | None, str]:
    """Capture the game window. Returns (screenshot or None, reason)."""
    win = win or detect_window()
    if not win.found or win.hwnd is None:
        return None, "没有找到文明6窗口"
    img = None
    method = ""
    for name, grab in (("mss", _grab_mss), ("printwindow", _grab_printwindow)):
        try:
            candidate = grab(win)
        except Exception as exc:
            log.debug("capture via %s failed: %s", name, exc)
            continue
        if candidate is not None and not _is_blank(candidate):
            img, method = candidate, name
            break
    if img is None:
        reason = (
            "截图是黑屏（独占全屏下常见，建议改成无边框全屏）"
            if win.mode == "exclusive"
            else "截图失败"
        )
        return None, reason
    cursor = _cursor_in(win) if mark_cursor else None
    img = img.convert("RGB")
    scale = 1.0
    if max(img.size) > max_edge:
        scale = max_edge / max(img.size)
        img = img.resize(
            (max(1, int(img.width * scale)), max(1, int(img.height * scale)))
        )
    if cursor is not None:
        from PIL import ImageDraw

        x, y = int(cursor[0] * scale), int(cursor[1] * scale)
        draw = ImageDraw.Draw(img)
        r = max(8, img.width // 120)
        draw.ellipse((x - r, y - r, x + r, y + r), outline=(255, 40, 40), width=3)
        draw.line((x - 2 * r, y, x - r, y), fill=(255, 40, 40), width=3)
        draw.line((x + r, y, x + 2 * r, y), fill=(255, 40, 40), width=3)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
    return Screenshot(
        buf.getvalue(), "image/jpeg", img.width, img.height, method, cursor
    ), ""
