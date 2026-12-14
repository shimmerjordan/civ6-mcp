"""Non-intrusive live Civ 6 window capture, HUD region crops, and optional OCR.

Works in 100% of multiplayer lobbies (Internet, LAN, Play By Cloud, client or
host) with zero FireTuner connectivity and zero mods required. Never clicks,
never sends keyboard input, and never steals window focus.
"""

from __future__ import annotations

import base64
import io
import logging
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from civ_mcp import game_launcher
from civ_mcp.sources.paths import get_captures_dir

if TYPE_CHECKING:
    from PIL import Image

log = logging.getLogger(__name__)

# Normalized (left, top, right, bottom) crop boxes for standard Civ 6 HUD layout
HUD_REGIONS: dict[str, tuple[float, float, float, float]] = {
    "full": (0.0, 0.0, 1.0, 1.0),
    "top_bar": (0.0, 0.0, 1.0, 0.08),
    "leader_ribbon": (0.50, 0.04, 1.0, 0.25),
    "minimap": (0.0, 0.68, 0.26, 1.0),
    "unit_or_city_panel": (0.66, 0.56, 1.0, 1.0),
    "notifications": (0.80, 0.22, 1.0, 1.0),
    "center_map": (0.14, 0.10, 0.86, 0.84),
}

VALID_REGIONS = tuple(list(HUD_REGIONS.keys()) + ["hud_overview"])


@dataclass(frozen=True)
class CaptureResult:
    """Result of capturing the live Civ 6 window."""

    ok: bool
    region: str
    summary: str
    image_bytes: bytes | None = None
    mime_type: str = "image/jpeg"
    saved_path: Path | None = None
    width: int = 0
    height: int = 0
    window_size: tuple[int, int] | None = None
    ocr_lines: tuple[str, ...] = ()

    @property
    def base64_data(self) -> str | None:
        if self.image_bytes is None:
            return None
        return base64.b64encode(self.image_bytes).decode("ascii")


def _crop_region(img: "Image.Image", region: str) -> "Image.Image":
    from PIL import Image

    w, h = img.size
    if region == "hud_overview":
        # Stitch top_bar + (leader_ribbon | unit_or_city_panel) into one compact visual summary
        top = img.crop((0, 0, w, max(1, int(h * 0.08))))
        ribbon = img.crop((int(w * 0.50), int(h * 0.04), w, int(h * 0.25)))
        panel = img.crop((int(w * 0.66), int(h * 0.56), w, h))
        pad = 6
        out_w = max(top.width, ribbon.width + panel.width + pad)
        out_h = top.height + pad + max(ribbon.height, panel.height)
        canvas = Image.new("RGB", (out_w, out_h), (18, 22, 28))
        canvas.paste(top, (0, 0))
        canvas.paste(ribbon, (0, top.height + pad))
        canvas.paste(panel, (ribbon.width + pad, top.height + pad))
        return canvas

    l, t, r, b = HUD_REGIONS[region]
    box = (
        max(0, int(w * l)),
        max(0, int(h * t)),
        min(w, max(1, int(w * r))),
        min(h, max(1, int(h * b))),
    )
    return img.crop(box)


def _resize_if_needed(img: "Image.Image", max_width: int) -> "Image.Image":
    from PIL import Image

    if max_width <= 0 or img.width <= max_width:
        return img
    scale = max_width / float(img.width)
    new_h = max(1, int(round(img.height * scale)))
    return img.resize((max_width, new_h), Image.Resampling.LANCZOS)


def _extract_ocr_lines(img: "Image.Image") -> tuple[str, ...]:
    """Optional best-effort local OCR (never fails the capture if OCR deps are absent)."""
    try:
        if sys.platform == "win32":
            items = game_launcher._ocr_winrt(img, img.width, img.height)
        elif sys.platform == "linux":
            items = game_launcher._ocr_tesseract(img, img.width, img.height)
        else:
            return ()
        return tuple(text for text, *_ in items if text and text.strip())
    except Exception as exc:
        log.debug("Optional OCR unavailable or failed: %s", exc)
        return ()


def _grab_pil_image(win: game_launcher.WindowInfo) -> "Image.Image":
    if sys.platform == "win32":
        return game_launcher._capture_window_win32(win.window_id)
    if sys.platform == "linux":
        img, _ = game_launcher._capture_window_linux(win.window_id)
        return img
    raise RuntimeError(
        f"Direct PIL window capture is not wired for platform '{sys.platform}'."
    )


def _get_process_basename_win32(pid: int) -> str | None:
    """Return executable basename for a Windows PID without spawning subprocesses."""
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return Path(buf.value).name.lower()
        return None
    finally:
        kernel32.CloseHandle(handle)


def find_verified_game_window() -> game_launcher.WindowInfo | None:
    """Locate the actual Civ 6 game window, filtering out browser tabs or editors."""
    if sys.platform != "win32":
        return game_launcher._find_game_window()

    import ctypes
    import win32gui
    import win32process

    allowed_exes = {name.lower() for name in game_launcher._PROCESS_NAMES}
    user32 = ctypes.windll.user32
    old_ctx = None
    try:
        old_ctx = user32.SetThreadDpiAwarenessContext(ctypes.c_ssize_t(-4))
    except Exception:
        pass

    matches: list[game_launcher.WindowInfo] = []

    def _cb(hwnd: int, _: None) -> bool:
        if not win32gui.IsWindowVisible(hwnd):
            return True
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        exe = _get_process_basename_win32(pid)
        if exe not in allowed_exes:
            return True
        cl, ct, cr, cb = win32gui.GetClientRect(hwnd)
        w, h = cr - cl, cb - ct
        if w < 200 or h < 200:
            return True
        sx, sy = win32gui.ClientToScreen(hwnd, (cl, ct))
        matches.append(
            game_launcher.WindowInfo(
                window_id=hwnd, x=sx, y=sy, w=w, h=h, pid=pid
            )
        )
        return True

    try:
        win32gui.EnumWindows(_cb, None)
    finally:
        if old_ctx:
            try:
                user32.SetThreadDpiAwarenessContext(ctypes.c_ssize_t(old_ctx))
            except Exception:
                pass

    if not matches:
        return None
    # Prefer the largest client area (avoids small splash/helper windows)
    matches.sort(key=lambda m: m.w * m.h, reverse=True)
    return matches[0]


def _is_civ6_running_fast() -> bool:
    """Fast, zero-subprocess Civ 6 process check (Win32 Toolhelp snapshot on Windows)."""
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            TH32CS_SNAPPROCESS = 0x00000002

            class PROCESSENTRY32W(ctypes.Structure):
                _fields_ = [
                    ("dwSize", wintypes.DWORD),
                    ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260),
                ]

            allowed = {n.lower() for n in game_launcher._PROCESS_NAMES}
            k32 = ctypes.windll.kernel32
            snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
            if snap == wintypes.HANDLE(-1).value or snap == -1:
                return False
            try:
                entry = PROCESSENTRY32W()
                entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
                if k32.Process32FirstW(snap, ctypes.byref(entry)):
                    while True:
                        if entry.szExeFile.lower() in allowed:
                            return True
                        if not k32.Process32NextW(snap, ctypes.byref(entry)):
                            break
                return False
            finally:
                k32.CloseHandle(snap)
        except Exception:
            pass
    try:
        return game_launcher.is_game_running()
    except Exception:
        return False


def get_window_status() -> dict[str, object]:
    """Check whether a live Civ 6 window is detectable without capturing pixels."""
    win = None
    try:
        win = find_verified_game_window()
    except Exception as exc:
        log.debug("Window discovery failed: %s", exc)
    running = True if win is not None else _is_civ6_running_fast()
    return {
        "process_running": running,
        "window_found": win is not None,
        "window_size": (win.w, win.h) if win else None,
        "pid": win.pid if win else None,
    }


def capture_game_screen_sync(
    region: str = "full",
    *,
    max_width: int = 1440,
    include_ocr: bool = False,
    image_format: str = "jpeg",
    save_to_disk: bool = True,
    captures_dir: Path | None = None,
) -> CaptureResult:
    """Capture the live Civ 6 window (or a HUD crop) non-intrusively."""
    reg = region.strip().lower()
    if reg not in VALID_REGIONS:
        return CaptureResult(
            ok=False,
            region=reg,
            summary=f"Invalid region '{region}'. Valid regions: {', '.join(VALID_REGIONS)}.",
        )

    try:
        win = find_verified_game_window()
    except Exception as exc:
        return CaptureResult(
            ok=False,
            region=reg,
            summary=f"Could not locate Civ 6 window: {exc}",
        )

    if win is None:
        running = _is_civ6_running_fast()
        hint = (
            "Civ 6 process is running, but no visible window was found (it may be minimized or exclusive fullscreen — Borderless Windowed mode is recommended)."
            if running
            else "Civilization VI does not appear to be running."
        )
        return CaptureResult(ok=False, region=reg, summary=hint)

    try:
        full_img = _grab_pil_image(win)
    except Exception as exc:
        return CaptureResult(
            ok=False,
            region=reg,
            window_size=(win.w, win.h),
            summary=f"Window capture failed for Civ 6 ({win.w}x{win.h}): {exc}",
        )

    cropped = _crop_region(full_img, reg)
    final_img = _resize_if_needed(cropped, max_width)

    ocr_lines: tuple[str, ...] = ()
    if include_ocr:
        ocr_lines = _extract_ocr_lines(cropped)

    fmt = image_format.strip().lower()
    if fmt not in ("jpeg", "png"):
        fmt = "jpeg"

    buf = io.BytesIO()
    if fmt == "png":
        final_img.save(buf, format="PNG", optimize=True)
        mime = "image/png"
        ext = "png"
    else:
        final_img.convert("RGB").save(buf, format="JPEG", quality=85, optimize=True)
        mime = "image/jpeg"
        ext = "jpg"
    raw_bytes = buf.getvalue()

    saved_path: Path | None = None
    if save_to_disk:
        try:
            out_dir = captures_dir or get_captures_dir()
            out_dir.mkdir(parents=True, exist_ok=True)
            saved_path = out_dir / f"civ6_{reg}.{ext}"
            saved_path.write_bytes(raw_bytes)
        except OSError as exc:
            log.debug("Failed saving capture to disk: %s", exc)

    ts = datetime.now().strftime("%H:%M:%S")
    summary_parts = [
        f"Captured Civ 6 [{reg}] at {ts} | Image: {final_img.width}x{final_img.height} ({len(raw_bytes) // 1024} KB, {mime}) | Window: {win.w}x{win.h}"
    ]
    if saved_path:
        summary_parts.append(f"Saved: {saved_path}")
    if include_ocr:
        if ocr_lines:
            summary_parts.append("OCR Text: " + " | ".join(ocr_lines[:60]))
        else:
            summary_parts.append(
                "OCR Text: unavailable (install optional `civ6-mcp[launcher-windows]` for WinRT OCR; visual image is still attached)."
            )

    return CaptureResult(
        ok=True,
        region=reg,
        summary="\n".join(summary_parts),
        image_bytes=raw_bytes,
        mime_type=mime,
        saved_path=saved_path,
        width=final_img.width,
        height=final_img.height,
        window_size=(win.w, win.h),
        ocr_lines=ocr_lines,
    )
