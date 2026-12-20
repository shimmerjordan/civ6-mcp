"""Caption strip over the game, near the bottom of the screen.

A borderless tkinter window on its own thread. It is made click-through and
non-activating (the game keeps keyboard and mouse focus), and it is excluded
from screen capture, so the screenshots sent to the model show the game
only. Over an exclusive-fullscreen game no ordinary window can stay on top,
so the mentor suspends the HUD there and only speaks.
"""

from __future__ import annotations

import ctypes
import gc
import logging
import queue
import sys
import threading
import time
from typing import Any

log = logging.getLogger(__name__)

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOPMOST = 0x00000008
WDA_EXCLUDEFROMCAPTURE = 0x00000011

_KEY = "#010203"  # transparent colour key
_COLOURS = {
    "listening": "#8EC9FF",  # key down, waiting for a voice
    "hearing": "#7CFC9A",  # a voice is coming in
    "thinking": "#FFD866",
    "answer": "#FFFFFF",
    "error": "#FF7A7A",
    "idle": "#BBBBBB",
}
_HIDE_AFTER_S = {"error": 6.0, "idle": 3.0}  # "answer": reading_seconds()
READ_MIN_S = 6.0
READ_MAX_S = 90.0
AFTER_SPEECH_S = 6.0  # an answer stays at least this long after the voice stops


def reading_seconds(text: str, chars_per_s: float = 5.0) -> float:
    """How long a caption stays up: long enough to read it while playing."""
    n = sum(1 for ch in text if not ch.isspace())
    return max(READ_MIN_S, min(READ_MAX_S, 3.0 + n / max(1.0, chars_per_s)))


def hide_at(
    state: str,
    text: str,
    now: float,
    *,
    chars_per_s: float = 5.0,
    speaking: bool = False,
) -> float:
    """When a caption shown at ``now`` goes away; 0 = not by itself."""
    if state == "answer":
        return 0.0 if speaking else now + reading_seconds(text, chars_per_s)
    delay = _HIDE_AFTER_S.get(state)
    return now + delay if delay else 0.0


def _raise_topmost(hwnd: int) -> None:
    from ctypes import wintypes

    fn = ctypes.windll.user32.SetWindowPos
    fn.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    fn.restype = wintypes.BOOL
    # HWND_TOPMOST with SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE
    fn(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)


def _make_click_through(hwnd: int) -> None:
    user32 = ctypes.windll.user32
    style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    style |= (
        WS_EX_LAYERED
        | WS_EX_TRANSPARENT
        | WS_EX_TOOLWINDOW
        | WS_EX_NOACTIVATE
        | WS_EX_TOPMOST
    )
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
    try:
        user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
    except Exception:
        log.debug("SetWindowDisplayAffinity unavailable")


class Overlay:
    def __init__(
        self,
        *,
        font_size: int = 18,
        width_ratio: float = 0.62,
        bottom_margin: int = 150,
        opacity: float = 0.92,
        read_chars_per_s: float = 5.0,
    ):
        self.font_size = font_size
        self.width_ratio = width_ratio
        self.bottom_margin = bottom_margin
        self.opacity = opacity
        self.read_chars_per_s = read_chars_per_s
        self._queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self.error: str = ""

    def start(self) -> bool:
        if sys.platform != "win32":
            self.error = "HUD is only implemented on Windows"
            return False
        self._thread = threading.Thread(
            target=self._run, name="mentor-hud", daemon=True
        )
        self._thread.start()
        self._ready.wait(timeout=5)
        return not self.error

    # Thread-safe API -------------------------------------------------------

    def show(self, state: str, text: str = "") -> None:
        self._queue.put(("show", (state, text)))

    def suspend(self, hidden: bool) -> None:
        self._queue.put(("suspend", hidden))

    def speaking(self, on: bool) -> None:
        """The answer is being spoken: keep its caption up until the voice stops."""
        self._queue.put(("speaking", on))

    def close(self) -> None:
        self._queue.put(("close", None))
        if self._thread is not None:
            self._thread.join(timeout=2)

    # UI thread ---------------------------------------------------------------

    def _run(self) -> None:
        try:
            import tkinter as tk
        except Exception as exc:
            self.error = f"tkinter unavailable: {exc}"
            self._ready.set()
            return
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass
        try:
            root = tk.Tk()
        except Exception as exc:
            self.error = f"cannot open HUD window: {exc}"
            self._ready.set()
            return
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-alpha", self.opacity)
        root.configure(bg=_KEY)
        root.attributes("-transparentcolor", _KEY)
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        width = int(sw * self.width_ratio)
        label = tk.Label(
            root,
            text="",
            fg=_COLOURS["idle"],
            bg="#101418",
            font=("Microsoft YaHei UI", self.font_size),
            wraplength=width - 40,
            justify="left",
            padx=18,
            pady=10,
        )
        label.pack(fill="both", expand=True)
        # Never withdraw/deiconify: showing a window that way activates it and
        # would pull focus from the game. The window stays mapped and is made
        # invisible with alpha 0 instead (it is click-through either way).
        root.attributes("-alpha", 0.0)
        root.update_idletasks()
        user32 = ctypes.windll.user32
        hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
        _make_click_through(hwnd)

        state: dict[str, Any] = {
            "suspended": False,
            "hide_at": 0.0,
            "visible": False,
            "speaking": False,
            "shown": ("", ""),  # the state and text on screen
            "read_until": 0.0,  # when the answer on screen has been read
        }

        def place() -> None:
            root.update_idletasks()
            h = label.winfo_reqheight()
            x = (sw - width) // 2
            y = max(0, sh - self.bottom_margin - h)
            root.geometry(f"{width}x{h}+{x}+{y}")

        def set_visible(on: bool) -> None:
            if on and not state["suspended"]:
                root.attributes("-alpha", self.opacity)
                try:
                    _raise_topmost(hwnd)
                except Exception:
                    log.debug("could not raise HUD", exc_info=True)
                state["visible"] = True
            elif state["visible"]:
                root.attributes("-alpha", 0.0)
                state["visible"] = False

        def pump() -> None:
            try:
                while True:
                    kind, payload = self._queue.get_nowait()
                    if kind == "close":
                        root.destroy()
                        return
                    if kind == "suspend":
                        state["suspended"] = bool(payload)
                        if state["suspended"]:
                            set_visible(False)
                    elif kind == "speaking":
                        state["speaking"] = bool(payload)
                        st, text = state["shown"]
                        if st == "answer":
                            now = time.monotonic()
                            # Spoken to the end: what is left is reading time, and a
                            # moment to finish the last line.
                            state["hide_at"] = (
                                0.0
                                if state["speaking"]
                                else max(state["read_until"], now + AFTER_SPEECH_S)
                            )
                    elif kind == "show":
                        st, text = payload  # type: ignore[misc]
                        if not text:
                            state["shown"] = ("", "")
                            set_visible(False)
                            continue
                        label.configure(
                            text=str(text)[-600:], fg=_COLOURS.get(st, "#FFFFFF")
                        )
                        place()
                        set_visible(True)
                        now = time.monotonic()
                        state["shown"] = (st, str(text))
                        state["read_until"] = now + reading_seconds(
                            str(text)[-600:], self.read_chars_per_s
                        )
                        state["hide_at"] = hide_at(
                            st,
                            str(text)[-600:],
                            now,
                            chars_per_s=self.read_chars_per_s,
                            speaking=state["speaking"],
                        )
            except queue.Empty:
                pass
            if state["hide_at"] and time.monotonic() >= state["hide_at"]:
                state["hide_at"] = 0.0
                set_visible(False)
            root.after(50, pump)

        self._ready.set()
        root.after(50, pump)
        try:
            root.mainloop()
        except Exception:
            log.exception("HUD stopped")
        finally:
            # Tcl's interpreter must be deleted on the thread that created it.
            # pump refers to itself and so keeps root alive after mainloop;
            # left to the garbage collector, root would be freed later on
            # another thread and Tcl would abort the whole process
            # ("Tcl_AsyncDelete: async handler deleted by the wrong thread").
            try:
                root.destroy()
            except Exception:
                log.debug("HUD already destroyed", exc_info=True)
            # Drop every reference to Tk here; collect what is left on this thread.
            pump = place = set_visible = None  # type: ignore[assignment]
            root = label = None  # type: ignore[assignment]
            gc.collect()
