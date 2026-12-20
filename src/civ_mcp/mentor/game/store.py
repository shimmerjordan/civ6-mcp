"""Latest known game state for the mentor.

Two log files feed it, both written by the game on this PC:

* ``Lua.log`` carries the observer mod's frames (``observer_proto``); each
  finished query is parsed and narrated with the same code the MCP tools use.
* ``net_message_debug.log`` gives the multiplayer turn clock without any mod
  (``turnclock``).

``GameStore.ingest_*`` only touch memory, so the async loop can read the
files in a worker thread and hand the lines over.
"""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from civ_mcp import lua as lq
from civ_mcp import narrate as nr
from civ_mcp.mentor.game.observer_proto import (
    FocusUpdate,
    Heartbeat,
    LegacySnapshot,
    ObserverDecoder,
    ObserverEvent,
    QueryResult,
)
from civ_mcp.mentor.game.tailer import FileTailer
from civ_mcp.mentor.game.turnclock import TurnClock, TurnEvent

log = logging.getLogger(__name__)

CURSOR_MAX_AGE_S = 180.0  # where the mouse rested longer ago than this is not mentioned


def _render_cities(lines: list[str]) -> str:
    cities, distances = lq.parse_cities_response(lines)
    return nr.narrate_cities(cities, distances)


def _render_resources(lines: list[str]) -> str:
    stockpiles, owned, nearby, luxuries = lq.parse_empire_resources_response(lines)
    return nr.narrate_empire_resources(stockpiles, owned, nearby, luxuries)


RENDERERS: dict[str, Callable[[list[str]], str]] = {
    "overview": lambda lines: nr.narrate_overview(lq.parse_overview_response(lines)),
    "notifications": lambda lines: nr.narrate_notifications(
        lq.parse_notifications_response(lines)
    ),
    "cities": _render_cities,
    "units": lambda lines: nr.narrate_units(lq.parse_units_response(lines)),
    "trade_routes": lambda lines: nr.narrate_trade_routes(
        lq.parse_trade_routes_response(lines)
    ),
    "policies": lambda lines: nr.narrate_policies(lq.parse_policies_response(lines)),
    "governors": lambda lines: nr.narrate_governors(lq.parse_governors_response(lines)),
    "diplomacy": lambda lines: nr.narrate_diplomacy(lq.parse_diplomacy_response(lines)),
    "resources": _render_resources,
    "great_people": lambda lines: nr.narrate_great_people(
        lq.parse_great_people_response(lines)
    ),
    "religion": lambda lines: nr.narrate_religion_status(
        lq.parse_religion_status_response(lines)
    ),
    "city_states": lambda lines: nr.narrate_city_states(
        lq.parse_city_states_response(lines)
    ),
}

# Order and Chinese headings used when the briefing is assembled.
SECTION_TITLES: dict[str, str] = {
    "overview": "总览",
    "notifications": "待处理通知",
    "cities": "城市",
    "units": "单位",
    "diplomacy": "外交",
    "trade_routes": "商路",
    "policies": "政体与政策",
    "governors": "总督",
    "great_people": "伟人",
    "religion": "宗教",
    "resources": "资源",
    "city_states": "城邦",
}


def render_section(name: str, lines: list[str]) -> str:
    renderer = RENDERERS.get(name)
    if renderer is None:
        return "\n".join(lines)
    return renderer(lines)


@dataclass
class Section:
    name: str
    text: str
    turn: int | None
    updated_at: float
    complete: bool = True


@dataclass
class StoreEvent:
    """Something the mentor may react to."""

    # local_turn_begin | local_turn_end | game_turn | war | peace | focus | turn_clock
    # | section | analyze_request (the in-game panel's 请导师分析本回合)
    # | depth (the in-game panel's thinking-depth buttons)
    kind: str
    data: dict[str, Any] = field(default_factory=dict)
    at: float = field(default_factory=time.time)


class GameStore:
    def __init__(self, *, local_player: int | None = None, max_events: int = 200):
        self.decoder = ObserverDecoder()
        self.clock = TurnClock(local_player)
        self.sections: dict[str, Section] = {}
        self.errors: dict[str, str] = {}
        self.heartbeat: dict[str, Any] = {}
        self.heartbeat_at: float | None = None
        self.focus: dict[str, Any] = {}
        self.focus_at: float | None = None
        self.cursor: dict[str, Any] = {}  # the map tile the mouse last rested on
        self.cursor_at: float | None = None
        self.players: dict[int, dict[str, Any]] = {}
        self.local_player: int | None = local_player
        self.legacy: dict[str, Any] | None = None
        self.legacy_at: float | None = None
        self.events: deque[StoreEvent] = deque(maxlen=max_events)

    # -- ingestion ---------------------------------------------------------

    def ingest_lua_lines(self, lines: list[str]) -> list[StoreEvent]:
        out: list[StoreEvent] = []
        for item in self.decoder.feed_many(lines):
            out.extend(self._apply(item))
        self.events.extend(out)
        return out

    def ingest_net_lines(self, lines: list[str]) -> list[StoreEvent]:
        out: list[StoreEvent] = []
        for line in lines:
            for ev in self.clock.feed(line):
                out.append(self._from_turn_event(ev))
        self.events.extend(out)
        return out

    def _from_turn_event(self, ev: TurnEvent) -> StoreEvent:
        if ev.kind == "player_name" and ev.player is not None:
            self.players.setdefault(ev.player, {})["name"] = ev.name
        return StoreEvent(
            "turn_clock",
            {"event": ev.kind, "turn": ev.turn, "player": ev.player, "name": ev.name},
        )

    def _apply(self, item: Any) -> list[StoreEvent]:
        if isinstance(item, QueryResult):
            return self._apply_query(item)
        if isinstance(item, Heartbeat):
            self.heartbeat = item.data
            self.heartbeat_at = item.received_at
            player = item.data.get("player")
            if isinstance(player, int) and player >= 0:
                self.local_player = player
                if self.clock.state.local_player is None:
                    self.clock.state.local_player = player
            return []
        if isinstance(item, FocusUpdate):
            if item.name == "cursor":  # changes all the time: no event
                self.cursor = item.data
                self.cursor_at = item.received_at
                return []
            self.focus = item.data
            self.focus_at = item.received_at
            return [StoreEvent("focus", dict(item.data))]
        if isinstance(item, ObserverEvent):
            return self._apply_event(item)
        if isinstance(item, LegacySnapshot):
            self.legacy = item.data
            self.legacy_at = item.received_at
            return []
        return []

    def _apply_query(self, res: QueryResult) -> list[StoreEvent]:
        if res.error:
            self.errors[res.name] = res.error
            return []
        try:
            text = render_section(res.name, res.lines)
        except (
            Exception
        ) as exc:  # a parser choking on odd output must not stop the loop
            self.errors[res.name] = f"parse: {exc}"
            log.debug("could not render %s: %s", res.name, exc)
            return []
        self.errors.pop(res.name, None)
        self.sections[res.name] = Section(
            name=res.name,
            text=text,
            turn=res.turn,
            updated_at=res.received_at,
            complete=res.complete,
        )
        return [
            StoreEvent(
                "section", {"name": res.name, "turn": res.turn, "reason": res.reason}
            )
        ]

    def _apply_event(self, ev: ObserverEvent) -> list[StoreEvent]:
        data = ev.data
        if ev.name == "players":
            me = data.get("me")
            if isinstance(me, int) and me >= 0:
                self.local_player = me
            for entry in data.get("players") or []:
                if isinstance(entry, dict) and isinstance(entry.get("id"), int):
                    self.players.setdefault(entry["id"], {}).update(entry)
            return []
        kind = {
            "turn_begin": "local_turn_begin",
            "turn_end": "local_turn_end",
            "game_turn": "game_turn",
            "war": "war",
            "peace": "peace",
            "analyze_request": "analyze_request",
            "depth": "depth",
        }.get(ev.name)
        if kind is None:
            return []
        return [StoreEvent(kind, dict(data), at=ev.received_at)]

    # -- views ---------------------------------------------------------------

    @property
    def turn(self) -> int | None:
        hb_turn = self.heartbeat.get("turn") if self.heartbeat else None
        if isinstance(hb_turn, int) and hb_turn >= 0:
            return hb_turn
        ov = self.sections.get("overview")
        if ov and ov.turn is not None:
            return ov.turn
        return self.clock.state.turn

    def observer_alive(self, max_age_s: float = 20.0) -> bool:
        return (
            self.heartbeat_at is not None
            and time.time() - self.heartbeat_at <= max_age_s
        )

    def player_label(self, pid: int) -> str:
        info = self.players.get(pid, {})
        name = info.get("name") or self.clock.state.names.get(pid)
        civ = info.get("civ")
        if name and civ:
            return f"{name}（{civ}）"
        return name or civ or f"玩家{pid}"

    def waiting_on(self) -> list[int]:
        raw = self.heartbeat.get("waiting") if self.observer_alive() else None
        if raw not in (None, ""):
            ids = [
                int(x) for x in str(raw).split(",") if x.strip().lstrip("-").isdigit()
            ]
            return [i for i in ids if i != self.local_player]
        return self.clock.state.waiting_on()

    def local_turn_active(self) -> bool | None:
        if self.observer_alive():
            return bool(self.heartbeat.get("active"))
        if self.clock.state.turn is None:
            return None
        return not self.clock.state.local_ended

    def status_line(self) -> str:
        parts: list[str] = []
        turn = self.turn
        parts.append(f"第{turn}回合" if turn is not None else "回合未知")
        active = self.local_turn_active()
        if active is True:
            parts.append("你的回合进行中")
        elif active is False:
            parts.append("你已结束回合")
        waiting = self.waiting_on()
        if waiting:
            parts.append(
                "还在操作：" + "、".join(self.player_label(p) for p in waiting)
            )
        if self.observer_alive():
            age = time.time() - (self.heartbeat_at or 0)
            parts.append(f"数据：观察者Mod（{age:.0f}秒前）")
        elif self.sections:
            parts.append("数据：观察者Mod（已断开，使用最后一次数据）")
        elif self.clock.state.turn is not None:
            parts.append("数据：联机日志回合钟（无Mod）")
        else:
            parts.append("数据：暂无")
        return " | ".join(parts)

    def focus_line(self) -> str:
        f = self.focus
        if not f or f.get("kind") in (None, "none"):
            return ""
        if f.get("kind") == "unit":
            extra = f"，剩余建造次数{f['charges']}" if f.get("charges") else ""
            return (
                f"玩家当前选中单位：{f.get('name') or f.get('type')}（{f.get('type')}），位置({f.get('x')},{f.get('y')})，"
                f"生命{f.get('hp')}，移动力{f.get('moves')}/{f.get('max_moves')}{extra}"
            )
        if f.get("kind") == "city":
            prod = f.get("producing") or "无"
            return f"玩家当前选中城市：{f.get('name')}，人口{f.get('pop')}，位置({f.get('x')},{f.get('y')})，正在生产{prod}"
        return "玩家当前选中：" + json.dumps(f, ensure_ascii=False)

    def knows_cursor(self, max_age_s: float = CURSOR_MAX_AGE_S) -> bool:
        """Whether the mod said recently which tile the mouse rests on."""
        return (
            bool(self.cursor)
            and self.cursor_at is not None
            and time.time() - self.cursor_at <= max_age_s
            and self.observer_alive()
        )

    def cursor_line(self, max_age_s: float = CURSOR_MAX_AGE_S) -> str:
        """The tile under the mouse, as the player sees it (fog of war respected by the mod)."""
        c = self.cursor
        if not c or self.cursor_at is None:
            return ""
        age = time.time() - self.cursor_at
        if age > max_age_s:
            return ""
        when = f"（{age:.0f}秒前停在这里）"
        where = f"({c.get('x')},{c.get('y')})"
        if not c.get("seen", True):
            return f"玩家光标所在地块：{where}，还没探索过{when}"
        land = str(c.get("terrain") or "")
        if c.get("hills"):
            land += "丘陵"
        parts = [p for p in (land, str(c.get("feature") or "")) if p]
        if c.get("river"):
            parts.append("河边")
        if c.get("coast"):
            parts.append("沿海")
        labelled = (
            ("resource", "资源"),
            ("improvement", "改良"),
            ("district", "区域"),
            ("wonder", "奇观"),
            ("owner", "属于"),
            ("city", "所属城市"),
            ("yields", "产出"),
        )
        for key, label in labelled:
            value = c.get(key)
            if value not in (None, "", 0):
                parts.append(f"{label} {value}")
        if c.get("pillaged"):
            parts.append("已被掠夺")
        units = c.get("units")
        if isinstance(units, list) and units:
            parts.append("单位：" + "、".join(str(u) for u in units))
        if c.get("visible") is False:
            parts.append("目前不在视野内（是最后看到的样子）")
        return f"玩家光标所在地块：{where} " + "，".join(parts) + when

    def section_block(
        self, name: str, *, now: float | None = None, with_age: bool = True
    ) -> str:
        """One section with its heading; without its age the heading stays the same."""
        sec = self.sections.get(name)
        if sec is None:
            return ""
        now = now or time.time()
        age = now - sec.updated_at
        notes = [f"{age:.0f}秒前"] if with_age else []
        if sec.turn is not None and self.turn is not None and sec.turn < self.turn:
            notes.append(f"第{sec.turn}回合的数据")
        if not sec.complete:
            notes.append("日志有缺行，可能不完整")
        title = SECTION_TITLES.get(name, name)
        head = f"【{title}】" + (f"（{'，'.join(notes)}）" if notes else "")
        return f"{head}\n{sec.text.strip()}"


class LogFeeds:
    """The two log files, read incrementally."""

    def __init__(self, logs_dir: Path):
        self.logs_dir = Path(logs_dir)
        self.lua = FileTailer(self.logs_dir / "Lua.log")
        self.net = FileTailer(self.logs_dir / "net_message_debug.log")

    def read(self) -> tuple[list[str], list[str]]:
        """Blocking file reads; call from a worker thread."""
        return self.lua.poll(), self.net.poll()
