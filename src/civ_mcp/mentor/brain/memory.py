"""What the mentor remembers of the conversation.

The last few exchanges are kept word for word. Older ones are folded into a
short summary, one line each: the question and the answer's first sentence
(answers start with their conclusion, see prompts.py). Follow-ups keep
working and the prompt stays small, without asking a model to summarise:
that would cost time, money and, with a command-line model, its warm
process, which the next question needs.

An exchange the player interrupted is kept as well, marked as such, so
"what I asked just now" still works and a detail added by interrupting is
answered together with the question it belongs to.

The memory is saved in the data folder, so restarting the mentor (changing a
setting does) forgets nothing. It is dropped when it is old or when the turn
goes back a long way (another game, or an old save).
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from civ_mcp.mentor.llm.base import ChatMessage

log = logging.getLogger(__name__)

KEEP_EXCHANGES = 6  # exchanges kept word for word
KEEP_CHARS = 2400  # ... and at most this many characters of them
MIN_KEEP = 2  # the newest exchanges are never folded, however long
SUMMARY_LINES = 16  # folded exchanges remembered
MAX_AGE_S = 12 * 3600.0  # a saved memory older than this is not loaded
NEW_GAME_TURNS = 5  # the turn went back more than this: another game
INTERRUPTED_EMPTY = "（玩家打断了，还没回答）"
INTERRUPTED_MARK = "……（玩家打断了，没说完）"

_FIRST_SENTENCE = re.compile(r"^(.+?[。！？!?])")


def first_sentence(text: str, limit: int = 80) -> str:
    text = " ".join(text.split())
    m = _FIRST_SENTENCE.match(text)
    out = m.group(1) if m else text
    return out if len(out) <= limit else out[: limit - 1].rstrip("，,、 ") + "…"


@dataclass
class Exchange:
    question: str
    answer: str
    turn: int | None = None
    interrupted: bool = False
    at: float = field(default_factory=time.time)

    def chars(self) -> int:
        return len(self.question) + len(self.answer)

    def reply_text(self) -> str:
        """The mentor's side as the model sees it."""
        if not self.interrupted:
            return self.answer
        return (
            self.answer.rstrip() + INTERRUPTED_MARK
            if self.answer.strip()
            else INTERRUPTED_EMPTY
        )

    def summary_line(self) -> str:
        when = f"第{self.turn}回合 " if self.turn is not None else ""
        if self.answer.strip():
            reply = first_sentence(self.answer)
        else:
            reply = "（没回答）"
        mark = "（被打断）" if self.interrupted else ""
        return f"{when}问：{first_sentence(self.question, 60)}｜答：{reply}{mark}"


class ConversationMemory:
    def __init__(
        self,
        path: Path | None = None,
        *,
        keep: int = KEEP_EXCHANGES,
        keep_chars: int = KEEP_CHARS,
        summary_lines: int = SUMMARY_LINES,
        max_age_s: float = MAX_AGE_S,
    ):
        self.path = path
        self.keep = keep
        self.keep_chars = keep_chars
        self.summary_lines = summary_lines
        self.max_age_s = max_age_s
        self.exchanges: list[Exchange] = []
        self.summary: list[str] = []
        self.last_turn: int | None = None
        self.load()

    # -- compatibility with the old Conversation -----------------------------

    @property
    def pairs(self) -> list[tuple[str, str]]:
        """The exchanges kept word for word, as (question, answer)."""
        return [(e.question, e.answer) for e in self.exchanges]

    # -- changes ---------------------------------------------------------------

    def add(
        self,
        question: str,
        answer: str,
        *,
        turn: int | None = None,
        interrupted: bool = False,
    ) -> None:
        question = question.strip()
        if not question or (not answer.strip() and not interrupted):
            return
        self.note_turn(turn)
        self.exchanges.append(Exchange(question, answer.strip(), turn, interrupted))
        if turn is not None:
            self.last_turn = turn
        self.compact()
        self.save()

    def note_turn(self, turn: int | None) -> None:
        """Forget everything when the turn went back a long way (another game)."""
        if (
            turn is not None
            and self.last_turn is not None
            and turn + NEW_GAME_TURNS < self.last_turn
        ):
            log.info(
                "turn %s after %s: another game, memory cleared", turn, self.last_turn
            )
            self.clear()

    def compact(self) -> bool:
        """Fold the oldest exchanges into the summary until the rest fits."""
        folded = False
        while len(self.exchanges) > MIN_KEEP and (
            len(self.exchanges) > self.keep
            or sum(e.chars() for e in self.exchanges) > self.keep_chars
        ):
            self.summary.append(self.exchanges.pop(0).summary_line())
            folded = True
        if len(self.summary) > self.summary_lines:
            del self.summary[: len(self.summary) - self.summary_lines]
        return folded

    def clear(self) -> None:
        self.exchanges.clear()
        self.summary.clear()
        self.last_turn = None
        self.save()

    # -- for the model ------------------------------------------------------------

    def summary_text(self) -> str:
        if not self.summary:
            return ""
        return "【更早的对话（摘要）】\n" + "\n".join(self.summary)

    def messages(self) -> list[ChatMessage]:
        """The summary (as context) and the recent exchanges, oldest first."""
        out: list[ChatMessage] = []
        summary = self.summary_text()
        if summary:
            out.append(ChatMessage("developer", summary))
        for e in self.exchanges:
            out.append(ChatMessage("user", e.question))
            out.append(ChatMessage("assistant", e.reply_text()))
        return out

    def stats(self) -> dict[str, int]:
        return {"recent": len(self.exchanges), "summarized": len(self.summary)}

    # -- saved between runs ---------------------------------------------------------

    def save(self) -> None:
        if self.path is None:
            return
        data: dict[str, Any] = {
            "version": 1,
            "saved_at": time.time(),
            "last_turn": self.last_turn,
            "exchanges": [asdict(e) for e in self.exchanges],
            "summary": list(self.summary),
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            log.debug("could not save the conversation memory", exc_info=True)

    def load(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict) or data.get("version") != 1:
            return
        saved_at = data.get("saved_at")
        if (
            not isinstance(saved_at, (int, float))
            or time.time() - saved_at > self.max_age_s
        ):
            return
        for raw in data.get("exchanges") or []:
            if not isinstance(raw, dict):
                continue
            q, a = raw.get("question"), raw.get("answer")
            if not isinstance(q, str) or not isinstance(a, str):
                continue
            turn = raw.get("turn")
            self.exchanges.append(
                Exchange(
                    q,
                    a,
                    turn if isinstance(turn, int) else None,
                    bool(raw.get("interrupted")),
                    float(raw.get("at") or saved_at),
                )
            )
        self.summary = [s for s in data.get("summary") or [] if isinstance(s, str)]
        turn = data.get("last_turn")
        self.last_turn = turn if isinstance(turn, int) else None
        self.compact()
