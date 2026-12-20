"""Common interface for speech synthesisers and the fallback wrapper."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Protocol

log = logging.getLogger(__name__)


class TextToSpeech(Protocol):
    name: str
    sample_rate: int

    async def synthesize(self, text: str) -> bytes:
        """Return mono 16-bit PCM at ``sample_rate`` for ``text``."""
        ...


class FallbackTTS:
    """Use the first engine; on failure use the next one.

    An engine that fails ``demote_after`` times in a row is skipped for
    ``demote_seconds`` (for example when edge-tts is blocked), so later
    sentences do not each pay the failure timeout.
    """

    def __init__(
        self,
        engines: list[TextToSpeech],
        *,
        timeout_s: float = 8.0,
        demote_after: int = 2,
        demote_seconds: float = 600.0,
    ):
        if not engines:
            raise ValueError("FallbackTTS needs at least one engine")
        rates = {e.sample_rate for e in engines}
        if len(rates) != 1:
            raise ValueError(
                f"All TTS engines must share one sample rate, got {sorted(rates)}"
            )
        self.engines = engines
        self.sample_rate = engines[0].sample_rate
        self.name = "+".join(e.name for e in engines)
        self.timeout_s = timeout_s
        self.demote_after = demote_after
        self.demote_seconds = demote_seconds
        self._failures: dict[str, int] = {}
        self._demoted_until: dict[str, float] = {}
        self.last_engine: str | None = None

    def _usable(self, engine: TextToSpeech) -> bool:
        return time.monotonic() >= self._demoted_until.get(engine.name, 0.0)

    async def warmup(self, text: str = "好", timeout_s: float = 25.0) -> None:
        """Pay the first request's set-up cost (imports, DNS, TLS) before the first real answer.

        Measured 2026-12-20: edge-tts takes ~5.7 s the first time and ~1 s after,
        so the warm-up gets a longer timeout than a sentence and never counts as a failure.
        """
        engine = next((e for e in self.engines if self._usable(e)), self.engines[0])
        try:
            await asyncio.wait_for(engine.synthesize(text), timeout=timeout_s)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.info("TTS warm-up of %s failed: %r", engine.name, exc)

    async def synthesize(self, text: str) -> bytes:
        candidates = [e for e in self.engines if self._usable(e)] or self.engines
        errors: list[str] = []
        for engine in candidates:
            try:
                pcm = await asyncio.wait_for(
                    engine.synthesize(text), timeout=self.timeout_s
                )
                self._failures[engine.name] = 0
                self.last_engine = engine.name
                return pcm
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                count = self._failures.get(engine.name, 0) + 1
                self._failures[engine.name] = count
                if count >= self.demote_after:
                    self._demoted_until[engine.name] = (
                        time.monotonic() + self.demote_seconds
                    )
                    log.warning(
                        "TTS engine %s demoted for %.0fs after %d failures",
                        engine.name,
                        self.demote_seconds,
                        count,
                    )
                log.warning(
                    "TTS engine %s failed: %s", engine.name, str(exc) or repr(exc)
                )
                errors.append(f"{engine.name}: {exc!r}")
        raise RuntimeError("All speech synthesisers failed: " + "; ".join(errors))
