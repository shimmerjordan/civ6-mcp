"""edge-tts: free Microsoft neural voices over the Edge read-aloud endpoint.

This is an unofficial endpoint that occasionally changes; the fallback engine
takes over when it fails. Audio arrives as 24 kHz mono MP3 and is decoded in
process with miniaudio (no ffmpeg needed).
"""

from __future__ import annotations

import asyncio
import logging
import time

log = logging.getLogger(__name__)

SAMPLE_RATE = 24000


def decode_mp3(data: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    import miniaudio

    decoded = miniaudio.decode(
        data,
        output_format=miniaudio.SampleFormat.SIGNED16,
        nchannels=1,
        sample_rate=sample_rate,
    )
    return decoded.samples.tobytes()


class EdgeTTS:
    name = "edge"
    sample_rate = SAMPLE_RATE

    def __init__(
        self,
        voice: str = "zh-CN-XiaoxiaoNeural",
        *,
        rate: str = "+10%",
        proxy: str = "",
    ):
        self.voice = voice
        self.rate = rate
        self.proxy = proxy or None
        self.last_first_byte_ms: float | None = None

    async def fetch_mp3(self, text: str) -> bytes:
        import edge_tts

        started = time.perf_counter()
        self.last_first_byte_ms = None
        communicate = edge_tts.Communicate(
            text,
            self.voice,
            rate=self.rate,
            proxy=self.proxy,
            connect_timeout=5,
            receive_timeout=10,
            max_retries=1,
        )
        mp3 = bytearray()
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                if self.last_first_byte_ms is None:
                    self.last_first_byte_ms = (time.perf_counter() - started) * 1000.0
                mp3 += chunk["data"]
        if not mp3:
            raise RuntimeError("edge-tts returned no audio")
        return bytes(mp3)

    async def synthesize(self, text: str) -> bytes:
        mp3 = await self.fetch_mp3(text)
        return await asyncio.to_thread(decode_mp3, mp3, self.sample_rate)
