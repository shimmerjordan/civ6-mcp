"""Per-utterance latency tracing.

Every spoken answer gets one trace with monotonic timestamps for each stage.
Traces are appended to a JSONL file and kept in memory for the HUD and
``civ-mentor bench`` statistics.
"""

from __future__ import annotations

import json
import logging
import statistics
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# Stage names, in the order they normally happen.
KEY_DOWN = "key_down"
KEY_UP = "key_up"
STT_DONE = "stt_done"
LLM_REQUEST = "llm_request"
LLM_FIRST_TOKEN = "llm_first_token"
FIRST_CLAUSE = "first_clause"
TTS_FIRST_AUDIO = "tts_first_audio"
PLAYBACK_START = "playback_start"
DONE = "done"


@dataclass
class UtteranceTrace:
    kind: str = "question"
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    marks: dict[str, float] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    def mark(self, stage: str, at: float | None = None) -> None:
        if stage not in self.marks:
            self.marks[stage] = time.perf_counter() if at is None else at

    def ms(self, start: str, end: str) -> float | None:
        a, b = self.marks.get(start), self.marks.get(end)
        if a is None or b is None:
            return None
        return round((b - a) * 1000.0, 1)

    def summary(self) -> dict[str, Any]:
        origin = KEY_UP if KEY_UP in self.marks else LLM_REQUEST
        return {
            "id": self.id,
            "kind": self.kind,
            "stt_ms": self.ms(KEY_UP, STT_DONE),
            "llm_first_token_ms": self.ms(LLM_REQUEST, LLM_FIRST_TOKEN),
            "first_clause_ms": self.ms(LLM_FIRST_TOKEN, FIRST_CLAUSE),
            "tts_first_audio_ms": self.ms(FIRST_CLAUSE, TTS_FIRST_AUDIO),
            "to_audio_ms": self.ms(origin, PLAYBACK_START),
            "total_ms": self.ms(origin, DONE),
            **self.meta,
        }


class TraceLog:
    """Keeps recent traces in memory and appends finished ones to a JSONL file."""

    def __init__(self, path: Path | None, keep: int = 200):
        self.path = path
        self._recent: deque[dict[str, Any]] = deque(maxlen=keep)
        self._lock = threading.Lock()

    def finish(self, trace: UtteranceTrace) -> dict[str, Any]:
        trace.mark(DONE)
        row = trace.summary()
        row["ts"] = time.time()
        with self._lock:
            self._recent.append(row)
        if self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            except OSError as exc:
                log.debug("trace write failed: %s", exc)
        return row

    def recent(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._recent)

    def percentiles(
        self, key: str = "to_audio_ms", kind: str | None = "question"
    ) -> dict[str, float]:
        values = [
            r[key]
            for r in self.recent()
            if r.get(key) is not None and (kind is None or r.get("kind") == kind)
        ]
        if not values:
            return {}
        values.sort()
        p95_index = max(0, min(len(values) - 1, round(0.95 * (len(values) - 1))))
        return {
            "n": float(len(values)),
            "p50": float(statistics.median(values)),
            "p95": float(values[p95_index]),
        }
