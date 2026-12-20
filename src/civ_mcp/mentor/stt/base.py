"""Common interface for speech recognisers."""

from __future__ import annotations

import io
import logging
import wave
from typing import Protocol

log = logging.getLogger(__name__)


class SpeechToText(Protocol):
    name: str

    async def transcribe(self, pcm16: bytes, sample_rate: int) -> str:
        """Return the recognised text for mono 16-bit PCM."""
        ...

    def warmup(self) -> None:
        """Load models ahead of the first question (may be slow)."""
        ...


def pcm16_to_wav(pcm16: bytes, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm16)
    return buf.getvalue()


class FallbackSTT:
    """Try engines in order; the next one runs only if the previous raised."""

    def __init__(self, engines: list[SpeechToText]):
        if not engines:
            raise ValueError("FallbackSTT needs at least one engine")
        self.engines = engines
        self.name = "+".join(e.name for e in engines)
        self.last_engine: str | None = None
        self.warmup_errors: dict[str, BaseException] = {}

    async def transcribe(self, pcm16: bytes, sample_rate: int) -> str:
        errors: list[str] = []
        for engine in self.engines:
            try:
                text = await engine.transcribe(pcm16, sample_rate)
                self.last_engine = engine.name
                return text
            except Exception as exc:
                log.warning("STT engine %s failed: %s", engine.name, exc)
                errors.append(f"{engine.name}: {exc}")
        raise RuntimeError("All speech recognisers failed: " + "; ".join(errors))

    def warmup(self) -> None:
        """Load every engine; failures are kept in ``warmup_errors``.

        Raises the first error when no engine could be loaded at all.
        """
        self.warmup_errors = {}
        for engine in self.engines:
            try:
                engine.warmup()
            except Exception as exc:
                log.warning("STT warmup failed for %s: %s", engine.name, exc)
                self.warmup_errors[engine.name] = exc
        if len(self.warmup_errors) == len(self.engines):
            raise next(iter(self.warmup_errors.values()))
