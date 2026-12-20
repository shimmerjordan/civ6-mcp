"""Cloud recognition with OpenAI's transcription endpoint (one upload per utterance)."""

from __future__ import annotations

from typing import Any

from civ_mcp.mentor.stt.base import pcm16_to_wav


class OpenAISTT:
    name = "openai"

    def __init__(
        self,
        client: Any,
        *,
        model: str = "gpt-transcribe",
        language: str = "zh",
        keywords: list[str] | None = None,
    ):
        self.client = client
        self.model = model
        self.language = language
        self.keywords = keywords or []

    def warmup(self) -> None:
        return None

    async def transcribe(self, pcm16: bytes, sample_rate: int) -> str:
        params: dict[str, Any] = {
            "file": ("speech.wav", pcm16_to_wav(pcm16, sample_rate), "audio/wav"),
            "model": self.model,
        }
        if self.language:
            params["language"] = self.language
        if self.keywords:
            params["keywords"] = self.keywords[:100]
        result = await self.client.audio.transcriptions.create(**params)
        text = getattr(result, "text", result)
        return str(text or "").strip()
