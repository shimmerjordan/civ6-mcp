"""Interruptible PCM playback.

The output stream stays open (silence when idle) so speech starts without
device start-up delay, and ``stop()`` cuts the voice within one audio block.
Audio is mono 16-bit PCM at 24 kHz, the rate edge-tts and SAPI produce here.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from dataclasses import dataclass, field

SAMPLE_RATE = 24000
BYTES_PER_SAMPLE = 2


@dataclass
class _Item:
    data: bytearray
    tag: object
    total: int
    pos: int = 0


@dataclass
class PlaybackProgress:
    started: list[object] = field(default_factory=list)
    finished: list[object] = field(default_factory=list)


class PcmQueue:
    """Thread-safe queue of tagged PCM clips with progress tracking (no audio I/O)."""

    def __init__(self, volume: float = 1.0):
        self._items: deque[_Item] = deque()
        self._lock = threading.Lock()
        self.volume = volume
        self.progress = PlaybackProgress()
        self.first_audio_at: float | None = None
        self._idle = threading.Event()
        self._idle.set()

    def enqueue(self, pcm: bytes, tag: object = None) -> None:
        if not pcm:
            return
        data = bytearray(pcm[: len(pcm) - len(pcm) % 2])
        if self.volume != 1.0:
            data = _scale(data, self.volume)
        with self._lock:
            self._items.append(_Item(data=data, tag=tag, total=len(data)))
            self._idle.clear()

    def read(self, nbytes: int) -> bytes:
        out = bytearray()
        with self._lock:
            while len(out) < nbytes and self._items:
                item = self._items[0]
                if item.pos == 0:
                    self.progress.started.append(item.tag)
                    if self.first_audio_at is None:
                        self.first_audio_at = time.perf_counter()
                take = min(nbytes - len(out), item.total - item.pos)
                out += item.data[item.pos : item.pos + take]
                item.pos += take
                if item.pos >= item.total:
                    self.progress.finished.append(item.tag)
                    self._items.popleft()
            if not self._items:
                self._idle.set()
        if len(out) < nbytes:
            out += bytes(nbytes - len(out))
        return bytes(out)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._idle.set()

    def reset_progress(self) -> None:
        with self._lock:
            self.progress = PlaybackProgress()
            self.first_audio_at = None

    @property
    def busy(self) -> bool:
        return not self._idle.is_set()

    def wait_idle(self, timeout: float | None = None) -> bool:
        return self._idle.wait(timeout)


def _scale(data: bytearray, volume: float) -> bytearray:
    import array

    samples = array.array("h")
    samples.frombytes(bytes(data))
    for i, s in enumerate(samples):
        v = int(s * volume)
        samples[i] = 32767 if v > 32767 else (-32768 if v < -32768 else v)
    return bytearray(samples.tobytes())


class AudioPlayer:
    """Always-open output stream that plays whatever is in its :class:`PcmQueue`.

    The queue outlives the stream: closing it and starting it on another
    device (Windows' default changed) carries on with the speech in the
    queue. :meth:`fail` is for a stream that cannot be opened again: it drops
    the queue, so nothing waits for audio that will never play.
    """

    def __init__(
        self, *, device: int | None = None, volume: float = 1.0, block_ms: int = 20
    ):
        self.queue = PcmQueue(volume=volume)
        self.device = device
        self.block_frames = int(SAMPLE_RATE * block_ms / 1000)
        self._stream = None
        self.failed = False

    def start(self) -> None:
        import sounddevice as sd

        if self._stream is not None:
            return
        self.failed = False

        def _callback(outdata, frames, time_info, status) -> None:  # PortAudio thread
            outdata[:] = self.queue.read(frames * BYTES_PER_SAMPLE)

        self._stream = sd.RawOutputStream(
            samplerate=SAMPLE_RATE,
            blocksize=self.block_frames,
            device=self.device,
            channels=1,
            dtype="int16",
            callback=_callback,
        )
        self._stream.start()

    def enqueue(self, pcm: bytes, tag: object = None) -> None:
        if not self.failed:
            self.queue.enqueue(pcm, tag)

    def stop(self) -> None:
        self.queue.clear()

    def fail(self) -> None:
        """The device is gone for good: drop queued and future audio."""
        self.failed = True
        self.queue.clear()

    @property
    def busy(self) -> bool:
        return self.queue.busy

    async def wait_idle(self, poll_s: float = 0.02) -> None:
        while self.queue.busy:
            await asyncio.sleep(poll_s)

    def close(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            finally:
                self._stream = None
