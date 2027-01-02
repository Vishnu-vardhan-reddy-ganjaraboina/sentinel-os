"""Bounded, provider-neutral voice interaction service."""

from __future__ import annotations

import math

from sentinel.voice.accessibility import normalize_transcript, to_speech_text
from sentinel.voice.interfaces import SpeechResult
from sentinel.voice.router import VoiceRouter


class VoiceSession:
    """Apply input/output limits and accessibility normalization around providers.

    This class does not capture microphones or infer languages. A trusted
    platform adapter supplies encoded audio and an explicit locale.
    """

    def __init__(
        self,
        router: VoiceRouter,
        *,
        max_audio_bytes: int = 10 * 1024 * 1024,
        max_transcript_chars: int = 8_000,
        max_speech_chars: int = 8_000,
    ) -> None:
        if not isinstance(router, VoiceRouter):
            raise TypeError("router must be a VoiceRouter")
        for name, value in (
            ("max_audio_bytes", max_audio_bytes),
            ("max_transcript_chars", max_transcript_chars),
            ("max_speech_chars", max_speech_chars),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        self._router = router
        self.max_audio_bytes = max_audio_bytes
        self.max_transcript_chars = max_transcript_chars
        self.max_speech_chars = max_speech_chars

    def transcribe(self, audio: bytes, *, language: str) -> SpeechResult:
        """Transcribe bounded audio and normalize its text and confidence."""
        if not isinstance(audio, bytes) or not audio:
            raise ValueError("audio must be non-empty bytes")
        if len(audio) > self.max_audio_bytes:
            raise ValueError("audio exceeds the configured byte limit")
        result = self._router.transcribe(audio, language=language)
        if not isinstance(result, SpeechResult):
            raise TypeError("voice router returned an invalid speech result")
        if result.confidence is not None and (
            isinstance(result.confidence, bool)
            or not isinstance(result.confidence, (int, float))
            or not math.isfinite(result.confidence)
            or not 0 <= result.confidence <= 1
        ):
            raise ValueError("speech confidence must be between 0 and 1")
        return SpeechResult(
            normalize_transcript(
                result.text,
                max_chars=self.max_transcript_chars,
            ),
            result.language or language,
            result.confidence,
        )

    def speak(self, text: str, *, language: str) -> None:
        """Speak normalized, bounded text through the selected output."""
        normalized = to_speech_text(text)
        if not normalized:
            raise ValueError("speech text must contain readable content")
        if len(normalized) > self.max_speech_chars:
            raise ValueError("speech text exceeds the configured character limit")
        self._router.speak(normalized, language=language)

    def synthesize(self, text: str, *, language: str) -> bytes:
        """Synthesize normalized, bounded text and validate provider output."""
        normalized = to_speech_text(text)
        if not normalized:
            raise ValueError("speech text must contain readable content")
        if len(normalized) > self.max_speech_chars:
            raise ValueError("speech text exceeds the configured character limit")
        audio = self._router.synthesize(normalized, language=language)
        if not isinstance(audio, bytes) or not audio:
            raise ValueError("speech provider returned empty or invalid audio")
        if len(audio) > self.max_audio_bytes:
            raise ValueError("synthesized audio exceeds the configured byte limit")
        return audio
