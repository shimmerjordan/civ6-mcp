"""Wire protocol of the observer mod, version 2, and its decoder.

The mod prints framed lines into ``Lua.log``; the game prefixes each with the
context name, so the decoder looks for the marker anywhere in the line::

    CIV6_MCP_OBS|2|<seq>|<kind>|<name>|<run>|<part>/<total>|<payload>

``seq`` counts frames from 1 each time the mod loads, which reveals dropped
or cut lines. ``kind`` is one of:

* ``hb`` heartbeat, payload ``key=value;key=value``
* ``qb`` / ``ql`` / ``qe`` begin, line and end of one run of a named query;
  ``ql`` payloads are the query's output lines, split into ``part/total``
  pieces so that no log line gets near the game's ~2,000-character cut
* ``ev`` game event and ``fo`` focus, payload JSON: name ``focus`` is the
  selected unit or city, name ``cursor`` the map tile the mouse rests on

Payloads are escaped so they never contain a raw ``|``, newline or ``%``
(``print`` in the game goes through a printf-style formatter): ``~t`` is
``~``, ``~p`` is ``|``, ``~n`` newline, ``~r`` carriage return, ``~c`` ``%``.

Lines from the first observer mod (``CIV6_MCP_OBS|{json}``) are still read
and come out as :class:`LegacySnapshot`.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

MARKER = "CIV6_MCP_OBS|"
VERSION = "2"
END_SENTINEL = "---END---"

_UNESCAPE = {"t": "~", "p": "|", "n": "\n", "r": "\r", "c": "%"}
_ESCAPE = {"~": "~t", "|": "~p", "\n": "~n", "\r": "~r", "%": "~c"}

MAX_OPEN_RUNS = 32


def escape(text: str) -> str:
    """Escape a payload the way the mod does (used by tests and simulators)."""
    return "".join(_ESCAPE.get(ch, ch) for ch in text)


def unescape(text: str) -> str:
    if "~" not in text:
        return text
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "~" and i + 1 < n and text[i + 1] in _UNESCAPE:
            out.append(_UNESCAPE[text[i + 1]])
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def parse_kv(payload: str) -> dict[str, Any]:
    """``a=1;b=x`` -> ``{"a": 1, "b": "x"}`` (integers converted)."""
    out: dict[str, Any] = {}
    for item in payload.split(";"):
        if not item:
            continue
        key, _, value = item.partition("=")
        value = unescape(value)
        try:
            out[key] = int(value)
        except ValueError:
            try:
                out[key] = float(value)
            except ValueError:
                out[key] = value
    return out


@dataclass
class Frame:
    seq: int
    kind: str
    name: str
    run: int
    part: int
    total: int
    payload: str


@dataclass
class QueryResult:
    name: str
    run: int
    lines: list[str]
    turn: int | None = None
    reason: str = ""
    error: str = ""
    elapsed_ms: float | None = None
    complete: bool = True
    received_at: float = field(default_factory=time.time)


@dataclass
class ObserverEvent:
    name: str
    data: dict[str, Any]
    received_at: float = field(default_factory=time.time)


@dataclass
class FocusUpdate:
    data: dict[str, Any]
    received_at: float = field(default_factory=time.time)
    name: str = "focus"  # focus (selected unit or city) | cursor (tile under the mouse)


@dataclass
class Heartbeat:
    data: dict[str, Any]
    received_at: float = field(default_factory=time.time)


@dataclass
class LegacySnapshot:
    data: dict[str, Any]
    received_at: float = field(default_factory=time.time)


Item = QueryResult | ObserverEvent | FocusUpdate | Heartbeat | LegacySnapshot


def parse_frame(line: str) -> Frame | None:
    idx = line.find(MARKER)
    if idx < 0:
        return None
    rest = line[idx + len(MARKER) :].rstrip("\r\n")
    if not rest.startswith(VERSION + "|"):
        return None
    fields = rest.split("|", 6)
    if len(fields) != 7:
        return None
    _ver, seq_s, kind, name, run_s, part_s, payload = fields
    try:
        seq = int(seq_s)
        run = int(run_s)
        part_txt, _, total_txt = part_s.partition("/")
        part, total = int(part_txt), int(total_txt)
    except ValueError:
        return None
    if part < 1 or total < 1 or part > total:
        return None
    return Frame(
        seq=seq, kind=kind, name=name, run=run, part=part, total=total, payload=payload
    )


@dataclass
class _Run:
    name: str
    run: int
    turn: int | None = None
    reason: str = ""
    lines: list[str] = field(default_factory=list)
    pieces: list[str] = field(default_factory=list)
    expected_part: int = 1
    damaged: bool = False


class ObserverDecoder:
    """Feed ``Lua.log`` lines, get complete protocol items back."""

    def __init__(self) -> None:
        self._runs: dict[tuple[str, int], _Run] = {}
        self.last_seq: int | None = None
        self.frames = 0
        self.dropped = 0
        self.restarts = 0
        self.bad_frames = 0
        self.last_frame_at: float | None = None

    def _check_seq(self, seq: int) -> None:
        if self.last_seq is not None:
            if seq <= self.last_seq:
                # The mod was loaded again (new game, reload): forget open runs.
                self.restarts += 1
                self._runs.clear()
            elif seq > self.last_seq + 1:
                missing = seq - self.last_seq - 1
                self.dropped += missing
                for run in self._runs.values():
                    run.damaged = True
        self.last_seq = seq

    def feed(self, line: str) -> list[Item]:
        idx = line.find(MARKER)
        if idx < 0:
            return []
        rest = line[idx + len(MARKER) :].strip()
        if rest.startswith("{"):
            try:
                data = json.loads(rest)
            except json.JSONDecodeError:
                self.bad_frames += 1
                return []
            return [LegacySnapshot(data)] if isinstance(data, dict) else []
        frame = parse_frame(line)
        if frame is None:
            self.bad_frames += 1
            return []
        self.frames += 1
        self.last_frame_at = time.time()
        self._check_seq(frame.seq)
        return self._handle(frame)

    def feed_many(self, lines: list[str]) -> list[Item]:
        out: list[Item] = []
        for line in lines:
            out.extend(self.feed(line))
        return out

    def _handle(self, f: Frame) -> list[Item]:
        if f.kind == "hb":
            return [Heartbeat(parse_kv(f.payload))]
        if f.kind in ("ev", "fo"):
            try:
                data = json.loads(unescape(f.payload)) if f.payload else {}
            except json.JSONDecodeError:
                self.bad_frames += 1
                return []
            if not isinstance(data, dict):
                data = {"value": data}
            if f.kind == "ev":
                return [ObserverEvent(f.name, data)]
            return [FocusUpdate(data, name=f.name)]
        key = (f.name, f.run)
        if f.kind == "qb":
            # A newer run of the same query supersedes an unfinished older one.
            for old in [k for k in self._runs if k[0] == f.name and k[1] != f.run]:
                del self._runs[old]
            meta = parse_kv(f.payload)
            turn = meta.get("turn")
            self._runs[key] = _Run(
                name=f.name,
                run=f.run,
                turn=turn if isinstance(turn, int) else None,
                reason=str(meta.get("reason", "")),
            )
            if len(self._runs) > MAX_OPEN_RUNS:
                oldest = min(self._runs, key=lambda k: k[1])
                del self._runs[oldest]
            return []
        run = self._runs.get(key)
        if run is None:
            # Begin frame lost (or decoder started mid-run): nothing to attach to.
            return []
        if f.kind == "ql":
            if f.part != run.expected_part:
                run.damaged = True
                run.pieces = []
                run.expected_part = 1
                if f.part != 1:
                    return []
            run.pieces.append(f.payload)
            if f.part == f.total:
                text = unescape("".join(run.pieces))
                run.pieces = []
                run.expected_part = 1
                if text != END_SENTINEL:
                    run.lines.append(text)
            else:
                run.expected_part = f.part + 1
            return []
        if f.kind == "qe":
            del self._runs[key]
            meta = parse_kv(f.payload)
            count = meta.get("n")
            complete = not run.damaged and not run.pieces
            if isinstance(count, int) and count != len(run.lines):
                complete = False
            ms = meta.get("ms")
            return [
                QueryResult(
                    name=run.name,
                    run=run.run,
                    lines=run.lines,
                    turn=run.turn,
                    reason=run.reason,
                    error=str(meta.get("err", "")),
                    elapsed_ms=float(ms) if isinstance(ms, (int, float)) else None,
                    complete=complete,
                )
            ]
        self.bad_frames += 1
        return []

    def stats(self) -> dict[str, Any]:
        return {
            "frames": self.frames,
            "dropped": self.dropped,
            "restarts": self.restarts,
            "bad_frames": self.bad_frames,
            "open_runs": len(self._runs),
            "last_frame_at": self.last_frame_at,
        }


def encode_frames(
    seq_start: int,
    kind: str,
    name: str,
    run: int,
    payload: str,
    *,
    chunk_bytes: int = 800,
) -> list[str]:
    """Python twin of the mod's framing (for tests and the replay simulator).

    Splits ``payload`` on UTF-8 character boundaries into pieces of at most
    ``chunk_bytes`` bytes, then escapes each piece.
    """
    raw = payload.encode("utf-8")
    pieces: list[str] = []
    i = 0
    while i < len(raw) or not pieces:
        j = min(i + chunk_bytes, len(raw))
        while j < len(raw) and j > i and (raw[j] & 0xC0) == 0x80:
            j -= 1
        pieces.append(raw[i:j].decode("utf-8"))
        i = j
        if i >= len(raw):
            break
    total = len(pieces)
    return [
        f"{MARKER}{VERSION}|{seq_start + k}|{kind}|{name}|{run}|{k + 1}/{total}|{escape(piece)}"
        for k, piece in enumerate(pieces)
    ]
