"""Turn the store into the text the model reads before answering.

Mod data first (fresh, structured); without it, the old observer mod's
snapshot; without that, the external tier: the multiplayer advisor's
briefing built from the game's CSV logs and autosaves (no mod, no FireTuner).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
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


def fit_blocks(blocks: list[tuple[str, str]], max_chars: int) -> str:
    """Join (name, text) blocks in order, cutting what does not fit."""
    out: list[str] = []
    used = 0
    omitted: list[str] = []
    for name, text in blocks:
        if not text:
            continue
        need = len(text) + 2
        if used + need <= max_chars:
            out.append(text)
            used += need
            continue
        room = max_chars - used - 40
        if room > 400:
            cut = text[:room]
            cut = cut[: cut.rfind("\n")] if "\n" in cut[200:] else cut
            out.append(cut + "\n…（后略）")
            used = max_chars
        else:
            omitted.append(SECTION_TITLES.get(name, name))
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
        # What the last build read: mod | legacy (old mod) | external (logs and
        # saves) | none. Shown in the answer's steps.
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
        store = self.store
        head = [f"【实时状态】{store.status_line()}"]
        focus = store.focus_line()
        if focus:
            head.append(focus)
        errors = {k: v for k, v in store.errors.items() if k not in store.sections}
        blocks: list[tuple[str, str]] = [("status", "\n".join(head))]
        self.last_source = "none"
        if store.sections:
            self.last_source = "mod"
            now = time.time()
            for name in PRIORITY:
                blocks.append((name, store.section_block(name, now=now)))
            if errors:
                blocks.append(
                    (
                        "errors",
                        "（以下数据暂时读不到："
                        + "、".join(SECTION_TITLES.get(k, k) for k in errors)
                        + "）",
                    )
                )
        elif store.legacy is not None:
            self.last_source = "legacy"
            blocks.append(
                (
                    "legacy",
                    "【观察者Mod v1 快照】\n"
                    + json.dumps(store.legacy, ensure_ascii=False),
                )
            )
        elif include_external:
            ext = await self.external_briefing()
            if ext:
                self.last_source = "external"
                blocks.append(
                    (
                        "external",
                        "【外置档（游戏日志与自动存档，可能滞后一回合）】\n" + ext,
                    )
                )
            else:
                blocks.append(
                    (
                        "external",
                        "（目前读不到任何对局数据：没有观察者Mod输出，也没有可用的日志或存档。）",
                    )
                )
        return fit_blocks(blocks, max_chars)
