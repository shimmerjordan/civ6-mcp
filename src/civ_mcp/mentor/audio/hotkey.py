"""Global push-to-talk hotkey.

Polls ``GetAsyncKeyState`` from a background thread instead of installing a
low-level hook: it works the same in windowed, borderless and exclusive
fullscreen, never slows down input for the game, and can watch mouse side
buttons. The trade-off is that the key is not swallowed, so pick a key the
game does not use (right Alt or a mouse side button by default).
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections.abc import Callable, Iterable

log = logging.getLogger(__name__)

_NAMED_KEYS: dict[str, int] = {
    "lbutton": 0x01,
    "rbutton": 0x02,
    "mbutton": 0x04,
    "xbutton1": 0x05,
    "xbutton2": 0x06,
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "alt": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "insert": 0x2D,
    "delete": 0x2E,
    "lwin": 0x5B,
    "rwin": 0x5C,
    "apps": 0x5D,
    "numpad0": 0x60,
    "multiply": 0x6A,
    "add": 0x6B,
    "subtract": 0x6D,
    "decimal": 0x6E,
    "divide": 0x6F,
    "numlock": 0x90,
    "scrolllock": 0x91,
    "lshift": 0xA0,
    "rshift": 0xA1,
    "lctrl": 0xA2,
    "rctrl": 0xA3,
    "lalt": 0xA4,
    "ralt": 0xA5,
    "semicolon": 0xBA,
    "equals": 0xBB,
    "comma": 0xBC,
    "minus": 0xBD,
    "period": 0xBE,
    "slash": 0xBF,
    "grave": 0xC0,
    "lbracket": 0xDB,
    "backslash": 0xDC,
    "rbracket": 0xDD,
    "quote": 0xDE,
}
_ALIASES = {
    "control": "ctrl",
    "escape": "esc",
    "return": "enter",
    "backquote": "grave",
    "`": "grave",
    "mouse4": "xbutton1",
    "mouse5": "xbutton2",
    "rightalt": "ralt",
    "altgr": "ralt",
    "rightctrl": "rctrl",
}


def key_code(name: str) -> int:
    """Virtual-key code for one key name (``ralt``, ``f8``, ``a``, ``xbutton2`` ...)."""
    key = name.strip().lower()
    key = _ALIASES.get(key, key)
    if key in _NAMED_KEYS:
        return _NAMED_KEYS[key]
    if len(key) == 1 and ("a" <= key <= "z" or "0" <= key <= "9"):
        return ord(key.upper())
    if key.startswith("f") and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        return 0x70 + int(key[1:]) - 1
    if key.startswith("numpad") and key[6:].isdigit() and 0 <= int(key[6:]) <= 9:
        return 0x60 + int(key[6:])
    raise ValueError(f"Unknown key name: {name!r}")


KEY_LABELS = {
    "ralt": "右 Alt",
    "lalt": "左 Alt",
    "alt": "Alt",
    "rctrl": "右 Ctrl",
    "lctrl": "左 Ctrl",
    "ctrl": "Ctrl",
    "rshift": "右 Shift",
    "lshift": "左 Shift",
    "shift": "Shift",
    "space": "空格",
    "xbutton1": "鼠标侧键 1",
    "xbutton2": "鼠标侧键 2",
    "mbutton": "鼠标中键",
    "capslock": "Caps Lock",
    "tab": "Tab",
    "grave": "`",
    "lwin": "左 Win",
    "rwin": "右 Win",
    "enter": "回车",
    "esc": "Esc",
}


def describe_combo(spec: str) -> str:
    """``"ctrl+space"`` -> ``"Ctrl + 空格"``, ``"xbutton2"`` -> ``"鼠标侧键 2"``."""
    parts = [p for p in spec.replace(" ", "").split("+") if p]
    names = (_ALIASES.get(p.lower(), p.lower()) for p in parts)
    return " + ".join(KEY_LABELS.get(n, n.upper()) for n in names)


def parse_combo(spec: str) -> tuple[int, ...]:
    """Parse ``"ctrl+space"`` into a tuple of virtual-key codes."""
    parts = [p for p in spec.replace(" ", "").split("+") if p]
    if not parts:
        raise ValueError("Empty hotkey")
    return tuple(key_code(p) for p in parts)


def _win_key_down(vk: int) -> bool:
    import ctypes

    return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)


class PushToTalkPoller:
    """Watches one or more key combos and reports press/release edges.

    Callbacks run on the polling thread; callers that live on an asyncio loop
    should wrap them with ``loop.call_soon_threadsafe``.
    """

    def __init__(
        self,
        combos: Iterable[str],
        on_press: Callable[[], None],
        on_release: Callable[[], None],
        *,
        poll_ms: int = 10,
        key_down: Callable[[int], bool] | None = None,
    ):
        self.combos = [parse_combo(c) for c in combos]
        if not self.combos:
            raise ValueError("At least one push-to-talk key is required")
        if key_down is None and sys.platform != "win32":
            raise NotImplementedError(
                "The push-to-talk hotkey is only implemented on Windows"
            )
        self._key_down = key_down or _win_key_down
        self._on_press = on_press
        self._on_release = on_release
        self._interval = max(2, poll_ms) / 1000.0
        self._pressed = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def pressed(self) -> bool:
        return self._pressed

    def is_active(self) -> bool:
        return any(all(self._key_down(vk) for vk in combo) for combo in self.combos)

    def poll_once(self) -> None:
        active = self.is_active()
        if active and not self._pressed:
            self._pressed = True
            self._safe(self._on_press)
        elif not active and self._pressed:
            self._pressed = False
            self._safe(self._on_release)

    def _safe(self, fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception:
            log.exception("push-to-talk callback failed")

    def _run(self) -> None:
        while not self._stop.is_set():
            self.poll_once()
            time.sleep(self._interval)

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="ptt-hotkey", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
