"""Split streamed model text into speakable chunks.

The first chunk is cut early (at a comma once it has a few characters) so
synthesis can start while the model is still writing; later chunks follow
sentence ends. Text is also cleaned of markup the model should not have
produced but sometimes does.
"""

from __future__ import annotations

import re

STRONG_BREAKS = frozenset("。！？!?；;…\n")
WEAK_BREAKS = frozenset("，,、：:")
CLOSERS = frozenset("”\"’'）)】」』》")

_MD_LINE_PREFIX = re.compile(r"(?m)^\s*(?:#{1,6}\s+|>\s*|[-*•·]\s+|\d{1,2}[.)、]\s+)")
_MD_MARKS = re.compile(r"\*\*|__|`+|~~")
_COORD = re.compile(r"[（(]\s*-?\d{1,3}\s*[,，]\s*-?\d{1,3}\s*[)）]")
_TURN = re.compile(r"(?<![A-Za-z])T(\d{1,3})(?![A-Za-z0-9])")
_EMOJI = re.compile("[\U0001f000-\U0001faff☀-➿️]")
_SPACES = re.compile(r"[ \t　]+")
_HAS_WORD = re.compile(r"[\w一-鿿]")


def clean_for_speech(text: str) -> str:
    """Remove markup, emoji and map coordinates; keep the words."""
    t = _MD_LINE_PREFIX.sub("", text)
    t = _MD_MARKS.sub("", t)
    t = _COORD.sub("", t)
    t = _TURN.sub(r"第\1回合", t)
    t = _EMOJI.sub("", t)
    t = t.replace("\r", " ").replace("\n", " ")
    t = _SPACES.sub(" ", t).strip()
    if not _HAS_WORD.search(t):
        return ""
    return t


def _visible_len(text: str) -> int:
    return len(_HAS_WORD.findall(text))


class SentenceChunker:
    def __init__(
        self, *, first_min_chars: int = 6, min_chars: int = 10, max_chars: int = 60
    ):
        self.first_min_chars = first_min_chars
        self.min_chars = min_chars
        self.max_chars = max_chars
        self._buf = ""
        self.emitted = 0

    def feed(self, delta: str) -> list[str]:
        self._buf += delta
        out: list[str] = []
        while True:
            cut = self._find_cut()
            if cut is None:
                break
            chunk, self._buf = self._buf[:cut], self._buf[cut:]
            cleaned = clean_for_speech(chunk)
            if cleaned:
                out.append(cleaned)
                self.emitted += 1
        return out

    def flush(self) -> list[str]:
        rest, self._buf = self._buf, ""
        cleaned = clean_for_speech(rest)
        if cleaned:
            self.emitted += 1
            return [cleaned]
        return []

    def _extend_closers(self, j: int) -> int:
        while j < len(self._buf) and self._buf[j] in CLOSERS:
            j += 1
        return j

    def _is_number_separator(self, i: int) -> bool:
        ch = self._buf[i]
        if ch not in ",:":
            return False
        before = self._buf[i - 1] if i > 0 else ""
        after = self._buf[i + 1] if i + 1 < len(self._buf) else ""
        return before.isdigit() and (after.isdigit() or after == "")

    def _find_cut(self) -> int | None:
        first = self.emitted == 0
        strong_min = 2 if first else self.min_chars
        last_weak: int | None = None
        for i, ch in enumerate(self._buf):
            if ch in STRONG_BREAKS:
                j = self._extend_closers(i + 1)
                if j == len(self._buf) and ch not in "\n" and i + 1 == len(self._buf):
                    # A trailing "…" or "!" may still grow ("……", "!?"); wait for one more char.
                    if ch in "…!?！？":
                        return None
                if _visible_len(self._buf[:j]) >= strong_min:
                    return j
            elif ch in WEAK_BREAKS and not self._is_number_separator(i):
                j = self._extend_closers(i + 1)
                last_weak = j
                if first and _visible_len(self._buf[:j]) >= self.first_min_chars:
                    return j
            if _visible_len(self._buf[: i + 1]) >= self.max_chars:
                return last_weak if last_weak else i + 1
        return None
