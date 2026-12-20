"""Small Windows helpers for the control panel and the engine process.

Everything degrades to a no-op (or a clear error) off Windows, so the rest of
the mentor stays importable and testable anywhere.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_CONSOLE = 0x00000010
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

_job_handles: list[object] = []  # keep job handles alive for the life of the process


def kill_children_with_me() -> bool:
    """Put this process in a job that kills every process it starts when it exits.

    The engine uses it so warm Qoder processes never outlive it, even if it
    crashes or is killed. Processes started with CREATE_BREAKAWAY_FROM_JOB
    (for example a login console) are exempt.
    """
    if not IS_WINDOWS:
        return False
    try:
        import win32api
        import win32job

        job = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(
            job, win32job.JobObjectExtendedLimitInformation
        )
        info["BasicLimitInformation"]["LimitFlags"] |= (
            win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | win32job.JOB_OBJECT_LIMIT_BREAKAWAY_OK
        )
        win32job.SetInformationJobObject(
            job, win32job.JobObjectExtendedLimitInformation, info
        )
        win32job.AssignProcessToJobObject(job, win32api.GetCurrentProcess())
    except Exception as exc:  # nested jobs need Windows 8+; never fatal
        log.info("could not create a kill-on-close job: %s", exc)
        return False
    _job_handles.append(job)
    return True


def assign_to_kill_job(pid: int) -> bool:
    """Make ``pid`` (and what it starts later) die when this process exits."""
    if not IS_WINDOWS:
        return False
    try:
        import win32api
        import win32con
        import win32job

        job = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(
            job, win32job.JobObjectExtendedLimitInformation
        )
        info["BasicLimitInformation"]["LimitFlags"] |= (
            win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | win32job.JOB_OBJECT_LIMIT_BREAKAWAY_OK
        )
        win32job.SetInformationJobObject(
            job, win32job.JobObjectExtendedLimitInformation, info
        )
        handle = win32api.OpenProcess(
            win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid
        )
        win32job.AssignProcessToJobObject(job, handle)
    except Exception as exc:
        log.info("could not attach process %s to a job: %s", pid, exc)
        return False
    _job_handles.append(job)
    return True


class SingleInstance:
    """A named mutex: only one control panel at a time."""

    def __init__(self, name: str):
        self.name = name
        self.handle = None
        self.already_running = False
        if not IS_WINDOWS:
            return
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        self.handle = kernel32.CreateMutexW(None, False, name)
        self.already_running = ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS


def bring_window_to_front(title: str) -> bool:
    """Restore and focus a top-level window whose title contains ``title``."""
    if not IS_WINDOWS:
        return False
    try:
        import win32con
        import win32gui

        found: list[int] = []

        def _cb(hwnd: int, _: object) -> bool:
            if win32gui.IsWindowVisible(hwnd) and title in win32gui.GetWindowText(hwnd):
                found.append(hwnd)
            return True

        win32gui.EnumWindows(_cb, None)
        if not found:
            return False
        win32gui.ShowWindow(found[0], win32con.SW_RESTORE)
        win32gui.SetForegroundWindow(found[0])
        return True
    except Exception:
        return False


def find_own_window(title: str) -> int | None:
    """A visible top-level window of *this* process whose title is ``title``."""
    if not IS_WINDOWS:
        return None
    try:
        import win32gui
        import win32process

        found: list[int] = []
        me = os.getpid()

        def _cb(hwnd: int, _: object) -> bool:
            if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd) == title:
                if win32process.GetWindowThreadProcessId(hwnd)[1] == me:
                    found.append(hwnd)
            return True

        win32gui.EnumWindows(_cb, None)
        return found[0] if found else None
    except Exception:
        return None


def capture_own_window(title: str, path: Path) -> bool:
    """Save a PNG of this process's own window (PrintWindow, so nothing else on screen is captured)."""
    hwnd = find_own_window(title)
    if hwnd is None:
        return False
    import ctypes

    import win32gui
    import win32ui
    from PIL import Image

    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    width, height = right - left, bottom - top
    hwnd_dc = win32gui.GetWindowDC(hwnd)
    mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
    save_dc = mfc_dc.CreateCompatibleDC()
    bitmap = win32ui.CreateBitmap()
    try:
        bitmap.CreateCompatibleBitmap(mfc_dc, width, height)
        save_dc.SelectObject(bitmap)
        ok = ctypes.windll.user32.PrintWindow(
            hwnd, save_dc.GetSafeHdc(), 2
        )  # PW_RENDERFULLCONTENT
        info = bitmap.GetInfo()
        image = Image.frombuffer(
            "RGB",
            (info["bmWidth"], info["bmHeight"]),
            bitmap.GetBitmapBits(True),
            "raw",
            "BGRX",
            0,
            1,
        )
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        image.save(path)
        return bool(ok)
    finally:
        win32gui.DeleteObject(bitmap.GetHandle())
        save_dc.DeleteDC()
        mfc_dc.DeleteDC()
        win32gui.ReleaseDC(hwnd, hwnd_dc)


def close_own_window(title: str) -> bool:
    hwnd = find_own_window(title)
    if hwnd is None:
        return False
    import win32con
    import win32gui

    win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
    return True


def open_path(path: Path, *, select: bool = False) -> None:
    """Show a folder (or a file, selected) in Explorer."""
    path = Path(path)
    if not IS_WINDOWS:
        raise OSError("opening folders is only supported on Windows")
    if select and path.exists():
        subprocess.Popen(["explorer", "/select,", str(path)])
    else:
        os.startfile(str(path if path.exists() else path.parent))  # type: ignore[attr-defined]


def open_url(url: str) -> None:
    import webbrowser

    webbrowser.open(url)


def open_console(argv: list[str], *, cwd: Path | None = None, title: str = "") -> None:
    """Run a command in its own console window that outlives this process."""
    if not IS_WINDOWS:
        raise OSError("consoles are only supported on Windows")
    cmd = subprocess.list2cmdline(argv)
    script = (
        f"title {title} & {cmd} & echo. & pause" if title else f"{cmd} & echo. & pause"
    )
    try:
        subprocess.Popen(
            ["cmd.exe", "/c", script],
            cwd=str(cwd) if cwd else None,
            creationflags=CREATE_NEW_CONSOLE | CREATE_BREAKAWAY_FROM_JOB,
        )
    except OSError:  # our job (or the terminal's) does not allow breakaway
        subprocess.Popen(
            ["cmd.exe", "/c", script],
            cwd=str(cwd) if cwd else None,
            creationflags=CREATE_NEW_CONSOLE,
        )


def desktop_dir() -> Path:
    if IS_WINDOWS:
        try:
            import ctypes
            from ctypes import wintypes

            buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
            if (
                ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf) == 0
            ):  # CSIDL_DESKTOPDIRECTORY
                return Path(buf.value)
        except Exception:
            pass
    return Path.home() / "Desktop"


def create_shortcut(
    link: Path,
    target: Path,
    *,
    args: str = "",
    workdir: Path | None = None,
    icon: Path | None = None,
    description: str = "",
) -> Path:
    """Write a .lnk file (Windows Script Host)."""
    if not IS_WINDOWS:
        raise OSError("shortcuts are only supported on Windows")
    import pythoncom
    import win32com.client

    def write() -> None:
        # The COM objects live only inside this call, so they are released
        # before CoUninitialize (otherwise: "Win32 exception occurred
        # releasing IUnknown", and sometimes a crash).
        shell = win32com.client.Dispatch("WScript.Shell")
        sc = shell.CreateShortcut(str(link))
        sc.TargetPath = str(target)
        sc.Arguments = args
        sc.WorkingDirectory = str(workdir or target.parent)
        if icon is not None:
            sc.IconLocation = f"{icon},0"
        if description:
            sc.Description = description
        sc.Save()

    pythoncom.CoInitialize()
    try:
        write()
    finally:
        pythoncom.CoUninitialize()
    return link


def read_shortcut(link: Path) -> dict[str, str]:
    """Target, arguments, working directory and icon of a .lnk file."""
    if not IS_WINDOWS:
        raise OSError("shortcuts are only supported on Windows")
    import pythoncom
    import win32com.client

    def read() -> dict[str, str]:
        sc = win32com.client.Dispatch("WScript.Shell").CreateShortcut(str(link))
        return {
            "target": str(sc.TargetPath),
            "args": str(sc.Arguments),
            "workdir": str(sc.WorkingDirectory),
            "icon": str(sc.IconLocation),
        }

    pythoncom.CoInitialize()
    try:
        return read()
    finally:
        pythoncom.CoUninitialize()
