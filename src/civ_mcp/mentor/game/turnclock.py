"""Multiplayer turn clock from ``net_message_debug.log``.

The game appends to this log during a turn, so it tells us without any mod
when a new turn starts, who has ended their turn, and when the local player
ended theirs. Line formats come from an open-source turn announcer that
reads the same file; they still need confirming on a real Windows log, so
the patterns are deliberately loose.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

_GAME_TURN = re.compile(r"Game\s*Turn\s*[:=]\s*(\d+)")
_TURN_ACTIVE = re.compile(r"Player\s+(\d+)\s+set\s+TurnActive\s+(\d)")
_END_OF_TURN = re.compile(r"Turn\s*Phase\s*:\s*End of Game Turn", re.IGNORECASE)
_LOCAL_COMPLETE = re.compile(
    r"SEND\s*:?\s*PlayerTurnComplete\s*:?\s*ePlayer\s*=\s*(\d+)"
)
_NET_NAME = re.compile(r"m_playerID\((\d+)\).*?NETWORK_NAME=Char\{([^}@]*)")


@dataclass
class TurnEvent:
    kind: str  # turn_started | player_ended | player_resumed | local_ended | all_ended | player_name
    turn: int | None = None
    player: int | None = None
    name: str = ""
    at: float = field(default_factory=time.time)


@dataclass
class TurnState:
    turn: int | None = None
    active: dict[int, bool] = field(default_factory=dict)
    names: dict[int, str] = field(default_factory=dict)
    local_player: int | None = None
    local_ended: bool = False
    turn_started_at: float | None = None
    updated_at: float | None = None

    def waiting_on(self) -> list[int]:
        return sorted(
            p for p, on in self.active.items() if on and p != self.local_player
        )

    def label(self, pid: int) -> str:
        return self.names.get(pid) or f"玩家{pid}"


class TurnClock:
    """Feed log lines; get turn events and an up-to-date :class:`TurnState`."""

    def __init__(self, local_player: int | None = None):
        self.state = TurnState(local_player=local_player)

    def feed(self, line: str) -> list[TurnEvent]:
        events: list[TurnEvent] = []
        st = self.state
        now = time.time()

        m = _GAME_TURN.search(line)
        if m:
            turn = int(m.group(1))
            if st.turn != turn:
                st.turn = turn
                st.local_ended = False
                st.turn_started_at = now
                events.append(TurnEvent("turn_started", turn=turn))

        m = _TURN_ACTIVE.search(line)
        if m:
            pid, flag = int(m.group(1)), m.group(2) == "1"
            previous = st.active.get(pid)
            st.active[pid] = flag
            if previous is not flag:
                events.append(
                    TurnEvent(
                        "player_resumed" if flag else "player_ended",
                        turn=st.turn,
                        player=pid,
                    )
                )
                if not flag and st.active and not any(st.active.values()):
                    events.append(TurnEvent("all_ended", turn=st.turn))

        m = _LOCAL_COMPLETE.search(line)
        if m:
            pid = int(m.group(1))
            if st.local_player is None:
                st.local_player = pid
            if pid == st.local_player and not st.local_ended:
                st.local_ended = True
                events.append(TurnEvent("local_ended", turn=st.turn, player=pid))

        if _END_OF_TURN.search(line):
            events.append(TurnEvent("all_ended", turn=st.turn))

        m = _NET_NAME.search(line)
        if m:
            pid, name = int(m.group(1)), m.group(2).strip()
            if name and st.names.get(pid) != name:
                st.names[pid] = name
                events.append(TurnEvent("player_name", player=pid, name=name))

        if events:
            st.updated_at = now
        return _dedupe_all_ended(events)


def _dedupe_all_ended(events: list[TurnEvent]) -> list[TurnEvent]:
    out: list[TurnEvent] = []
    seen_all = False
    for e in events:
        if e.kind == "all_ended":
            if seen_all:
                continue
            seen_all = True
        out.append(e)
    return out
