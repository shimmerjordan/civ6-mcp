"""What the mentor is doing while it prepares an answer, in a few short steps.

The caption over the game shows them as one line under the question and the
control panel as small chips on the answer: recognising the speech, reading
the game, looking at the screen, which model is asked (and which one takes
over when it fails), and how long the first words took. When the model
streams its reasoning, its latest sentence is shown as one short line until
the answer starts. Deliberately terse: the player glances at it while playing.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass

GIST_MAX = 30  # characters of the model's reasoning shown at a time
GIST_EVERY_S = 0.4  # the reasoning line changes at most this often
_REASONING_KEEP = 2000  # characters of reasoning kept to find the latest sentence

_SENTENCE_END = re.compile(r"[。！？!?；;\n]|\.(?=\s)")
_MARKUP = re.compile(r"[*#`>_~|]+")


@dataclass
class Step:
    id: str  # stt | context | vision | model
    text: str
    state: str = "run"  # run | done | skip | fail
    detail: str = ""  # longer reason, shown on hover in the panel

    def to_dict(self) -> dict[str, str]:
        out = {"id": self.id, "text": self.text, "state": self.state}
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


class StepTrail:
    """The steps of one answer; calls ``on_change`` whenever they change."""

    def __init__(
        self,
        on_change: Callable[[StepTrail], None] | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.steps: list[Step] = []
        self.question = ""  # set once the question is known (after recognition)
        self.gist = ""  # latest sentence of the model's reasoning, while it thinks
        self.answering = False  # the first words have arrived
        self.on_change = on_change
        self._clock = clock
        self._reasoning = ""
        self._gist_at = 0.0
        self._started: dict[str, float] = {}
        self._model = ""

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

    # -- the model --------------------------------------------------------

    def attempt(self, backend_name: str, failed: str = "", error: str = "") -> None:
        """The router asks a model (``ChatRequest.on_attempt``); ``failed`` gave up before."""
        label = model_label(backend_name)
        if failed:
            reason = error.removeprefix(f"{failed}: ")[:160]
            self.set(
                "model",
                f"改问 {label}",
                detail=f"{model_label(failed)} 没回应：{reason}",
            )
        else:
            self.set("model", f"问 {label}")
        self._model = label
        self._reasoning = ""
        self.gist = ""

    def reasoning(self, delta: str) -> None:
        """A piece of the model's reasoning (``ChatRequest.on_reasoning``)."""
        if self.answering or not delta:
            return
        self._reasoning = (self._reasoning + delta)[-_REASONING_KEEP:]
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
        seconds = self.elapsed("model")
        label = self._model or "模型"
        self.set("model", f"{label} {seconds:.1f} 秒", "done")

    def failed(self, reason: str) -> None:
        self.gist = ""
        self.set("model", "模型没回应", "fail", detail=reason[:300])

    # -- display ----------------------------------------------------------

    def line(self) -> str:
        """The steps as one caption line; the running one ends in an ellipsis."""
        return " · ".join(
            s.text + ("…" if s.state == "run" else "") for s in self.steps
        )

    def caption(self) -> str:
        """What the caption over the game shows while the mentor thinks."""
        head = f"你：{self.question}" if self.question else "思考中……"
        lines = [head, self.line()]
        if self.gist:
            lines.append(f"“{self.gist}”")
        return "\n".join(line for line in lines if line)

    def to_list(self) -> list[dict[str, str]]:
        return [s.to_dict() for s in self.steps]

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change(self)
