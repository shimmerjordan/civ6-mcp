"""What the mentor is doing while it prepares an answer, in a few short steps.

The caption over the game shows them as one line under the question and the
control panel as small chips on the answer: recognising the speech, reading
the game, looking at the screen, which model is asked (and which one takes
over when it fails), and how long the first words took. While the model is
asked, the line counts the seconds and says how long that model usually
takes; a note says what holds it up (a command-line model still starting),
and after a while a hint says the talk key interrupts. When the model streams
its reasoning, its latest sentence is shown as one short line until the
answer starts. Deliberately terse: the player glances at it while playing.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

GIST_MAX = 30  # characters of the model's reasoning shown at a time
GIST_EVERY_S = 0.4  # the reasoning line changes at most this often
_REASONING_KEEP = 2000  # characters of reasoning kept to find the latest sentence
SHOW_SECONDS_AFTER_S = 1.0  # a running step shows its seconds once it took this long
HINT_AFTER_S = 10.0  # the interrupt hint shows once the model was asked this long
HINT = "想太久可以按说话键打断，直接重新问"

_SENTENCE_END = re.compile(r"[。！？!?；;\n]|\.(?=\s)")
_MARKUP = re.compile(r"[*#`>_~|]+")


@dataclass
class Step:
    id: str  # stt | context | vision | model
    text: str
    state: str = "run"  # run | done | skip | fail
    detail: str = ""  # longer reason, shown on hover in the panel

    def to_dict(self, text: str | None = None) -> dict[str, str]:
        out = {
            "id": self.id,
            "text": self.text if text is None else text,
            "state": self.state,
        }
        if self.detail:
            out["detail"] = self.detail
        return out


def model_label(backend_name: str) -> str:
    """Short model name: ``siliconflow:deepseek-ai/DeepSeek-V3`` -> ``DeepSeek-V3``."""
    provider, _, model = backend_name.partition(":")
    return model.rsplit("/", 1)[-1].strip() or provider


def latest_sentence(text: str) -> str:
    """The last finished sentence of ``text``, cleaned of markdown, cut to GIST_MAX."""
    ends = [m.end() for m in _SENTENCE_END.finditer(text)]
    if not ends:
        return ""
    start = ends[-2] if len(ends) > 1 else 0
    sentence = _MARKUP.sub("", text[start : ends[-1]])
    sentence = " ".join(sentence.split()).strip("。！？!?；;.：: ")
    if len(sentence) > GIST_MAX:
        sentence = sentence[:GIST_MAX].rstrip("，,、 ") + "…"
    return sentence


class TypicalTimes:
    """How long each model usually takes to its first words, kept between runs.

    A moving average per key (the backend and the effort it was asked with),
    so the caption can say "usually 20 s" while the player waits.
    """

    ALPHA = 0.3
    MAX_KEYS = 64

    def __init__(self, path: Path | None = None):
        self.path = path
        self._values: dict[str, float] = {}
        if path is not None:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._values = {
                        str(k): float(v)
                        for k, v in raw.items()
                        if isinstance(v, (int, float)) and 0 < v < 3600
                    }
            except (OSError, ValueError):
                pass

    @staticmethod
    def key(backend: str, effort: str | None) -> str:
        return f"{backend}|{effort or ''}"

    def get(self, key: str) -> float | None:
        return self._values.get(key)

    def update(self, key: str, seconds: float) -> None:
        if not (0 < seconds < 3600):
            return
        old = self._values.pop(key, None)  # re-inserted last: the newest keys are kept
        self._values[key] = (
            seconds if old is None else old + self.ALPHA * (seconds - old)
        )
        while len(self._values) > self.MAX_KEYS:
            self._values.pop(next(iter(self._values)))
        if self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(
                    json.dumps(
                        {k: round(v, 2) for k, v in self._values.items()},
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
            except OSError:
                log.debug("could not save typical times", exc_info=True)


class StepTrail:
    """The steps of one answer; calls ``on_change`` whenever they change."""

    def __init__(
        self,
        on_change: Callable[[StepTrail], None] | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        typical: Callable[[str], float | None] | None = None,
    ):
        self.steps: list[Step] = []
        self.question = ""  # set once the question is known (after recognition)
        self.gist = ""  # latest sentence of the model's reasoning, while it thinks
        self.note = ""  # what holds the model up (a process still starting)
        self.answering = False  # the first words have arrived
        self.on_change = on_change
        # backend name -> how many seconds it usually takes to its first words
        self.typical = typical
        self.first_words_s: float | None = (
            None  # since the model that answered was asked
        )
        self.slow_start = False  # that model had to start first (not a usual time)
        self.closed = False  # the answer ended (done, failed or cancelled)
        self._clock = clock
        self._reasoning = ""
        self._thought_chars = 0
        self._gist_at = 0.0
        self._started: dict[str, float] = {}
        self._model = ""
        self._backend = ""
        self._attempt_at = 0.0

    # -- steps ------------------------------------------------------------

    def set(self, id: str, text: str, state: str = "run", detail: str = "") -> None:
        for step in self.steps:
            if step.id == id:
                step.text, step.state, step.detail = text, state, detail
                break
        else:
            self.steps.append(Step(id, text, state, detail))
        if state == "run":
            self._started.setdefault(id, self._clock())
        self._changed()

    def elapsed(self, id: str) -> float:
        """Seconds since step ``id`` started (0 if it never did)."""
        started = self._started.get(id)
        return self._clock() - started if started is not None else 0.0

    def state(self, id: str) -> str:
        return next((s.state for s in self.steps if s.id == id), "")

    def tick(self) -> None:
        """A second went by: the running step's seconds move on."""
        if (
            not self.closed
            and not self.answering
            and any(s.state == "run" for s in self.steps)
        ):
            self._changed()

    def close(self) -> None:
        """The answer ended: no more ticks."""
        self.closed = True

    # -- the model --------------------------------------------------------

    def attempt(self, backend_name: str, failed: str = "", error: str = "") -> None:
        """The router asks a model (``ChatRequest.on_attempt``); ``failed`` gave up before."""
        label = model_label(backend_name)
        self._model = label
        self._backend = backend_name
        self._attempt_at = self._clock()
        self._reasoning = ""
        self._thought_chars = 0
        self.gist = ""
        self.note = ""
        self.slow_start = False
        if failed:
            reason = error.removeprefix(f"{failed}: ")[:160]
            self.set(
                "model",
                f"改问 {label}",
                detail=f"{model_label(failed)} 没回应：{reason}",
            )
        else:
            self.set("model", f"问 {label}")

    def status(self, note: str) -> None:
        """What holds the model up (``ChatRequest.on_status``)."""
        if self.answering or not note or note == self.note:
            return
        self.note = note
        self.slow_start = True
        self._changed()

    def reasoning(self, delta: str) -> None:
        """A piece of the model's reasoning (``ChatRequest.on_reasoning``)."""
        if self.answering or not delta:
            return
        self._thought_chars += len(delta)
        self._reasoning = (self._reasoning + delta)[-_REASONING_KEEP:]
        if self.note:
            self.note = ""  # it is thinking, so it has started
        gist = latest_sentence(self._reasoning)
        now = self._clock()
        if gist and gist != self.gist and now - self._gist_at >= GIST_EVERY_S:
            self.gist = gist
            self._gist_at = now
            self._changed()

    def first_words(self) -> None:
        """The answer has started: the model step is done, the reasoning line goes."""
        if self.answering:
            return
        self.answering = True
        self.gist = ""
        self.note = ""
        if self._backend:
            self.first_words_s = self._clock() - self._attempt_at
        seconds = self.elapsed("model")
        label = self._model or "模型"
        self.set("model", f"{label} {seconds:.1f} 秒", "done")

    def failed(self, reason: str) -> None:
        self.gist = ""
        self.note = ""
        self.set("model", "模型没回应", "fail", detail=reason[:300])

    @property
    def backend(self) -> str:
        """The model asked last (the one that answered, once words arrived)."""
        return self._backend

    # -- display ----------------------------------------------------------

    def _step_text(self, step: Step) -> str:
        """A step's text, with its seconds while it runs."""
        if step.state != "run":
            return step.text
        seconds = self.elapsed(step.id)
        if seconds < SHOW_SECONDS_AFTER_S:
            return step.text
        extras: list[str] = []
        if step.id == "model":
            usual = (
                self.typical(self._backend) if self.typical and self._backend else None
            )
            if usual is not None and usual >= 2:
                extras.append(f"通常 {usual:.0f} 秒")
            if self._thought_chars:
                extras.append(f"已想 {self._thought_chars} 字")
        text = f"{step.text} {seconds:.0f} 秒"
        return text + (f"（{'，'.join(extras)}）" if extras else "")

    def hint(self) -> str:
        """The interrupt hint, once the model has kept the player waiting."""
        if self.answering or self.state("model") != "run":
            return ""
        return HINT if self.elapsed("model") >= HINT_AFTER_S else ""

    def line(self) -> str:
        """The steps as one caption line; the running one ends in an ellipsis."""
        return " · ".join(
            self._step_text(s) + ("…" if s.state == "run" else "") for s in self.steps
        )

    def caption(self) -> str:
        """What the caption over the game shows while the mentor thinks."""
        head = f"你：{self.question}" if self.question else "思考中……"
        lines = [head, self.line(), self.note]
        if self.gist:
            lines.append(f"“{self.gist}”")
        lines.append(self.hint())
        return "\n".join(line for line in lines if line)

    def to_list(self) -> list[dict[str, str]]:
        return [s.to_dict(self._step_text(s)) for s in self.steps]

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change(self)
