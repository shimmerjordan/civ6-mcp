"""Microphone capture with pre-roll.

The input stream stays open so the last few hundred milliseconds before the
key press are already buffered: the first syllable is never cut off.
Audio is 16 kHz mono 16-bit PCM, the format the recognisers expect.

While the key is held, a simple level detector tells "key down, waiting"
from "someone is talking", so the caption and the panel can show the
difference. It never decides what gets recognised, except that a recording
of pure silence (a muted or wrong microphone) is not sent at all.
"""

from __future__ import annotations

import logging
import math
import threading
from collections import deque

log = logging.getLogger(__name__)

SAMPLE_RATE = 16000
BYTES_PER_SAMPLE = 2

SPEECH_MIN_RMS = 0.006  # about -44 dBFS: anything quieter is not a voice
SPEECH_OVER_FLOOR = 3.0  # ... and a voice is this many times the background noise
SPEECH_BLOCKS = 4  # ... for this many blocks in a row (80 ms): longer than a key click
SILENCE_RMS = 0.002  # about -54 dBFS: a recording never louder than this is silence


class SegmentBuffer:
    """Ring buffer for pre-roll plus the active recording (no audio I/O).

    ``voiced`` turns true once the recording hears a voice, ``peak_rms`` is
    the loudest block of the recording (pre-roll included); both keep their
    value after :meth:`end` until the next :meth:`begin`.
    """

    def __init__(
        self,
        *,
        sample_rate: int = SAMPLE_RATE,
        block_ms: int = 20,
        preroll_ms: int = 300,
        max_seconds: int = 30,
    ):
        self.sample_rate = sample_rate
        self.block_bytes = int(sample_rate * block_ms / 1000) * BYTES_PER_SAMPLE
        self._ring: deque[bytes] = deque(
            maxlen=max(1, math.ceil(preroll_ms / block_ms))
        )
        self._segment: list[bytes] = []
        self._max_bytes = max_seconds * sample_rate * BYTES_PER_SAMPLE
        self._segment_bytes = 0
        self._recording = False
        self._lock = threading.Lock()
        self.last_rms = 0.0
        self.noise_floor = 0.0
        self.voiced = False
        self.peak_rms = 0.0
        self._loud_blocks = 0

    @property
    def recording(self) -> bool:
        return self._recording

    def speech_threshold(self) -> float:
        return max(SPEECH_MIN_RMS, self.noise_floor * SPEECH_OVER_FLOOR)

    def push(self, block: bytes) -> None:
        rms = _rms_int16(block)
        with self._lock:
            self.last_rms = rms
            self._ring.append(block)
            if not self._recording:
                self._track_noise(rms)
                return
            if self._segment_bytes < self._max_bytes:
                self._segment.append(block)
                self._segment_bytes += len(block)
            self.peak_rms = max(self.peak_rms, rms)
            if not self.voiced:
                if rms >= self.speech_threshold():
                    self._loud_blocks += 1
                    self.voiced = self._loud_blocks >= SPEECH_BLOCKS
                else:
                    self._loud_blocks = 0

    def _track_noise(self, rms: float) -> None:
        """Background level between recordings: follows quiet quickly, loud sounds slowly."""
        if self.noise_floor <= 0.0:
            self.noise_floor = rms
        elif rms < self.noise_floor:
            self.noise_floor = self.noise_floor * 0.7 + rms * 0.3
        else:
            self.noise_floor = self.noise_floor * 0.995 + rms * 0.005

    def begin(self) -> None:
        with self._lock:
            self._segment = list(self._ring)
            self._segment_bytes = sum(len(b) for b in self._segment)
            self._recording = True
            self.voiced = False
            self._loud_blocks = 0
            self.peak_rms = max((_rms_int16(b) for b in self._segment), default=0.0)

    def end(self) -> bytes:
        with self._lock:
            self._recording = False
            data = b"".join(self._segment)
            self._segment = []
            self._segment_bytes = 0
        return data

    def cancel(self) -> None:
        self.end()


def _rms_int16(block: bytes) -> float:
    if not block:
        return 0.0
    import array

    samples = array.array("h")
    samples.frombytes(block[: len(block) - len(block) % 2])
    if not samples:
        return 0.0
    total = 0
    for s in samples[:: max(1, len(samples) // 160)]:
        total += s * s
    count = len(samples[:: max(1, len(samples) // 160)])
    return math.sqrt(total / count) / 32768.0


def duration_ms(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> float:
    return len(pcm) / BYTES_PER_SAMPLE / sample_rate * 1000.0


class MicRecorder:
    """Always-on microphone stream feeding a :class:`SegmentBuffer`."""

    def __init__(
        self,
        *,
        device: int | None = None,
        preroll_ms: int = 300,
        max_seconds: int = 30,
        block_ms: int = 20,
    ):
        self.buffer = SegmentBuffer(
            preroll_ms=preroll_ms, max_seconds=max_seconds, block_ms=block_ms
        )
        self.device = device
        self.block_ms = block_ms
        self._stream = None
        self.overflows = 0

    def start(self) -> None:
        import sounddevice as sd

        if self._stream is not None:
            return

        def _callback(indata, frames, time_info, status) -> None:  # PortAudio thread
            if status and status.input_overflow:
                self.overflows += 1
            self.buffer.push(bytes(indata))

        self._stream = sd.RawInputStream(
            samplerate=SAMPLE_RATE,
            blocksize=int(SAMPLE_RATE * self.block_ms / 1000),
            device=self.device,
            channels=1,
            dtype="int16",
            callback=_callback,
        )
        self._stream.start()

    def begin_segment(self) -> None:
        self.buffer.begin()

    def end_segment(self) -> bytes:
        return self.buffer.end()

    @property
    def level(self) -> float:
        return self.buffer.last_rms

    @property
    def voiced(self) -> bool:
        """The recording (current or last) has heard a voice."""
        return self.buffer.voiced

    @property
    def silent(self) -> bool:
        """The recording (current or last) never rose above silence."""
        return self.buffer.peak_rms < SILENCE_RMS

    def close(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            finally:
                self._stream = None
