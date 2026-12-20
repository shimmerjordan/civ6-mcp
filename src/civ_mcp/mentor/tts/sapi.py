"""Windows built-in speech (SAPI 5): offline last-resort voice.

Synthesises into a memory stream instead of the speakers, so playback,
interruption and volume go through the same player as every other engine.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger(__name__)

SAMPLE_RATE = 24000
SAFT_24KHZ_16BIT_MONO = 26  # SpeechAudioFormatType
ZH_CN_LANGID = "804"


class SapiTTS:
    name = "sapi"
    sample_rate = SAMPLE_RATE

    def __init__(self, voice_hint: str = ""):
        self.voice_hint = voice_hint.lower()
        # COM objects live on one thread for their whole life.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sapi")
        self._voice = None
        self._lock = threading.Lock()
        self.voice_name: str | None = None

    def _ensure_voice(self):
        if self._voice is not None:
            return self._voice
        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        voice = win32com.client.Dispatch("SAPI.SpVoice")
        voices = voice.GetVoices()
        chosen = None
        for i in range(voices.Count):
            token = voices.Item(i)
            desc = str(token.GetDescription())
            try:
                lang = str(token.GetAttribute("Language"))
            except Exception:
                lang = ""
            if self.voice_hint and self.voice_hint in desc.lower():
                chosen = token
                break
            if chosen is None and ZH_CN_LANGID in lang.lower().split(";"):
                chosen = token
        if chosen is not None:
            voice.Voice = chosen
        self.voice_name = str(voice.Voice.GetDescription())
        self._voice = voice
        return voice

    def list_voices(self) -> list[str]:
        def _list() -> list[str]:
            voice = self._ensure_voice()
            voices = voice.GetVoices()
            return [str(voices.Item(i).GetDescription()) for i in range(voices.Count)]

        return self._executor.submit(_list).result(timeout=10)

    def _synth(self, text: str) -> bytes:
        import win32com.client

        voice = self._ensure_voice()
        stream = win32com.client.Dispatch("SAPI.SpMemoryStream")
        stream.Format.Type = SAFT_24KHZ_16BIT_MONO
        voice.AudioOutputStream = stream
        voice.Speak(text, 0)
        data = bytes(stream.GetData())
        voice.AudioOutputStream = None
        return data

    async def synthesize(self, text: str) -> bytes:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._synth, text)
