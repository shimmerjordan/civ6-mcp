"""Local recognition with SenseVoice through sherpa-onnx (CPU, free, offline).

Model files: ``model.int8.onnx`` (or ``model.onnx``) and ``tokens.txt`` in one
directory; ``civ-mentor models sensevoice`` downloads them.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path

log = logging.getLogger(__name__)

MODEL_NAMES = ("model.int8.onnx", "model.onnx")


def find_model_files(model_dir: Path) -> tuple[Path, Path] | None:
    tokens = model_dir / "tokens.txt"
    if not tokens.exists():
        return None
    for name in MODEL_NAMES:
        model = model_dir / name
        if model.exists():
            return model, tokens
    return None


class SenseVoiceSTT:
    name = "sensevoice"
    local = True  # runs on this PC; the microphone test only uses local recognisers

    def __init__(
        self,
        model_dir: Path,
        *,
        num_threads: int = 2,
        language: str = "zh",
        use_itn: bool = True,
    ):
        self.model_dir = Path(model_dir)
        self.num_threads = num_threads
        self.language = language
        self.use_itn = use_itn
        self._recognizer = None
        self._lock = threading.Lock()

    def available(self) -> bool:
        return find_model_files(self.model_dir) is not None

    def _load(self):
        with self._lock:
            if self._recognizer is not None:
                return self._recognizer
            files = find_model_files(self.model_dir)
            if files is None:
                raise FileNotFoundError(
                    f"SenseVoice model not found in {self.model_dir} (run: civ-mentor models sensevoice)"
                )
            import sherpa_onnx

            model, tokens = files
            self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(model),
                tokens=str(tokens),
                num_threads=self.num_threads,
                language=self.language
                if self.language in ("zh", "en", "ja", "ko", "yue")
                else "",
                use_itn=self.use_itn,
            )
            return self._recognizer

    def warmup(self) -> None:
        self._load()

    def transcribe_sync(self, pcm16: bytes, sample_rate: int) -> str:
        import numpy as np

        recognizer = self._load()
        samples = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32) / 32768.0
        stream = recognizer.create_stream()
        stream.accept_waveform(sample_rate, samples)
        recognizer.decode_stream(stream)
        return (stream.result.text or "").strip()

    async def transcribe(self, pcm16: bytes, sample_rate: int) -> str:
        return await asyncio.to_thread(self.transcribe_sync, pcm16, sample_rate)
