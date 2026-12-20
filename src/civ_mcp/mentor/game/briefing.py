"""Turn the store into the text the model reads before answering.

Mod data first (fresh, structured, read from the running game by the
observer mod); without it, the old observer mod's snapshot; without that,
the external tier: the multiplayer advisor's briefing built from the game's
CSV logs and autosaves (no mod, no FireTuner).

The text comes in two parts. The slow-changing sections (diplomacy,
policies, governors, ...) go without their age, so they read the same from
one question to the next: they open the prompt, and the model provider can
reuse its work on that start (prompt caching). What changes all the time
(status, selection, mouse, cities, units, ages) comes after the
conversation. Every build also says where its data came from, so the
answer can tell the player.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path

from civ_mcp.mentor.game.store import SECTION_TITLES, GameStore

log = logging.getLogger(__name__)

# Sections a quick spoken answer needs most come first; the rest are cut
# first when the briefing is over its size limit.
PRIORITY = (
    "overview",
    "notifications",
    "cities",
    "units",
    "diplomacy",
    "trade_routes",
    "policies",
    "governors",
    "great_people",
    "religion",
    "resources",
    "city_states",
)
# Sections that change within a turn; the others change at most once a turn.
LIVE_SECTIONS = ("overview", "notifications", "cities", "units")

STABLE_HEAD = "对局背景（只含玩家自己能看到的信息，变化较慢）："
LIVE_HEAD = "实时局势（只含玩家自己能看到的信息）："


@dataclass
class GameContext:
    """What the model reads about the game, and where it came from."""

    stable: str  # slow-changing sections without ages ("" when there are none)
    live: str  # status, selection, mouse, the main sections with their ages
    source: str  # mod | mod_stale | legacy | external | none
    label: str  # the source in words, for the player

    def stable_message(self) -> str:
        return f"{STABLE_HEAD}\n{self.stable}" if self.stable else ""

    def live_message(self, *, extra_source: str = "", notes: str = "") -> str:
        """The live part with its source; ``extra_source``: a screenshot was added."""
        label = self.label + (f"，加上{extra_source}" if extra_source else "")
        body = self.live + (f"\n\n{notes}" if notes else "")
        return f"{LIVE_HEAD}\n数据来源：{label}\n{body}"

    @property
    def text(self) -> str:
        return "\n\n".join(p for p in (self.stable_message(), self.live_message()) if p)


def source_label(store: GameStore, source: str) -> str:
    """Where the data came from, as the player is told."""
    turn = store.turn
    if source == "mod":
        return (
            f"Mod 实时读取的游戏数据（第 {turn} 回合）"
            if turn is not None
            else "Mod 实时读取的游戏数据"
        )
    if source == "mod_stale":
        newest = max((s.updated_at for s in store.sections.values()), default=0.0)
        minutes = int((time.time() - newest) // 60)
        when = "不到 1 分钟前" if minutes < 1 else f"{minutes} 分钟前"
        return f"Mod 最后一次读到的数据（{when}，可能过时）"
    if source == "legacy":
        return "旧版观察 Mod 的快照"
    if source == "external":
        return "游戏日志和自动存档（可能晚一回合）"
    return "没有对局数据"


def _fit(
    blocks: list[tuple[str, str]], max_chars: int
) -> tuple[list[tuple[str, str]], list[str]]:
    """Keep (name, text) blocks in order while they fit; cut the one that does not."""
    kept: list[tuple[str, str]] = []
    used = 0
    omitted: list[str] = []
    for name, text in blocks:
        if not text:
            continue
        need = len(text) + 2
        if used + need <= max_chars:
            kept.append((name, text))
            used += need
            continue
        room = max_chars - used - 40
        if room > 400:
            cut = text[:room]
            cut = cut[: cut.rfind("\n")] if "\n" in cut[200:] else cut
            kept.append((name, cut + "\n…（后略）"))
            used = max_chars
        else:
            omitted.append(SECTION_TITLES.get(name, name))
    return kept, omitted


def fit_blocks(blocks: list[tuple[str, str]], max_chars: int) -> str:
    """Join (name, text) blocks in order, cutting what does not fit."""
    kept, omitted = _fit(blocks, max_chars)
    out = [text for _, text in kept]
    if omitted:
        out.append("（篇幅所限省略：" + "、".join(omitted) + "）")
    return "\n\n".join(out)


class BriefingBuilder:
    def __init__(
        self,
        store: GameStore,
        *,
        logs_dir: Path | None = None,
        scope: str = "fair",
        external_refresh_s: float = 15.0,
    ):
        self.store = store
        self.logs_dir = logs_dir
        self.scope = scope
        self.external_refresh_s = external_refresh_s
        self._external: tuple[float, str] | None = None
        self._external_lock = asyncio.Lock()
        # What the last build read: mod | mod_stale | legacy (old mod) |
        # external (logs and saves) | none. Shown in the answer's steps.
        self.last_source = "none"

    def has_live_data(self) -> bool:
        return bool(self.store.sections) or self.store.legacy is not None

    async def external_briefing(self) -> str:
        """Advisor briefing from logs and saves, cached for a few seconds."""
        async with self._external_lock:
            now = time.monotonic()
            if self._external and now - self._external[0] < self.external_refresh_s:
                return self._external[1]
            text = await asyncio.to_thread(self._external_sync)
            self._external = (now, text)
            return text

    def _external_sync(self) -> str:
        from civ_mcp.sources.advisor import build_advisor_briefing

        try:
            text = asyncio.run(
                build_advisor_briefing(
                    conn=None,
                    scope=self.scope,
                    logs_dir=self.logs_dir,
                    skip_tuner=True,
                )
            )
        except Exception as exc:
            log.debug("external briefing failed: %s", exc)
            return ""
        # With nothing to read the advisor returns a setup guide, not game data.
        return "" if text.startswith("No Civ 6 data sources found") else text

    async def build(
        self, *, max_chars: int = 12000, include_external: bool = True
    ) -> str:
        """Everything in one text (the panel's 看数据, the turn reminder)."""
        ctx = await self.build_context(
            max_chars=max_chars, include_external=include_external
        )
        return ctx.text

    async def build_context(
        self, *, max_chars: int = 12000, include_external: bool = True
    ) -> GameContext:
        store = self.store
        head = [f"【实时状态】{store.status_line()}"]
        for line in (store.focus_line(), store.cursor_line()):
            if line:
                head.append(line)
        status = ("status", "\n".join(head))
        stable: list[tuple[str, str]] = []
        live: list[tuple[str, str]] = [status]
        source = "none"
        if store.sections:
            source = "mod" if store.observer_alive() else "mod_stale"
            now = time.time()
            blocks: list[tuple[str, str]] = [status]
            for name in PRIORITY:
                with_age = name in LIVE_SECTIONS
                blocks.append(
                    (name, store.section_block(name, now=now, with_age=with_age))
                )
            errors = {k: v for k, v in store.errors.items() if k not in store.sections}
            kept, omitted = _fit(blocks, max_chars)
            notes = []
            if errors:
                notes.append(
                    "（以下数据暂时读不到："
                    + "、".join(SECTION_TITLES.get(k, k) for k in errors)
                    + "）"
                )
            if omitted:
                notes.append("（篇幅所限省略：" + "、".join(omitted) + "）")
            stable = [
                (n, t) for n, t in kept if n not in LIVE_SECTIONS and n != "status"
            ]
            live = [(n, t) for n, t in kept if n in LIVE_SECTIONS or n == "status"]
            live += [("notes", n) for n in notes]
        elif store.legacy is not None:
            source = "legacy"
            live.append(
                (
                    "legacy",
                    "【观察者Mod v1 快照】\n"
                    + json.dumps(store.legacy, ensure_ascii=False),
                )
            )
            live = [(n, t) for n, t in _fit(live, max_chars)[0]]
        elif include_external:
            ext = await self.external_briefing()
            if ext:
                source = "external"
                # Rebuilt from the files at most every few seconds and mostly the
                # same within a turn: it opens the prompt like the slow sections.
                room = max(0, max_chars - len(status[1]) - 2)
                stable = [
                    (n, t)
                    for n, t in _fit(
                        [
                            (
                                "external",
                                "【外置档（游戏日志与自动存档，可能滞后一回合）】\n"
                                + ext,
                            )
                        ],
                        room,
                    )[0]
                ]
            else:
                live.append(
                    (
                        "external",
                        "（目前读不到任何对局数据：没有观察者Mod输出，也没有可用的日志或存档。）",
                    )
                )
        self.last_source = source
        return GameContext(
            stable="\n\n".join(t for _, t in stable),
            live="\n\n".join(t for _, t in live),
            source=source,
            label=source_label(store, source),
        )
