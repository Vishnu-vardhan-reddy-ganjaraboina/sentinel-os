from __future__ import annotations

import pytest

from sentinel.voice import SpeechResult, VoiceRouter, VoiceSession
from sentinel.voice.interfaces import SpeechOutput, SpeechRecognizer, SpeechSynthesizer


class FakeRecognizer(SpeechRecognizer):
    def __init__(self) -> None:
        self.language: str | None = None

    def transcribe(self, audio: bytes, *, language: str | None = None) -> SpeechResult:
        self.language = language
        return SpeechResult("bonjour")


class FakeSynthesizer(SpeechSynthesizer):
    def __init__(self) -> None:
        self.language: str | None = None

    def synthesize(self, text: str, *, language: str | None = None) -> bytes:
        self.language = language
        return text.encode("utf-8")


class FakeOutput(SpeechOutput):
    def __init__(self) -> None:
        self.spoken: tuple[str, str | None] | None = None

    def speak(self, text: str, *, language: str | None = None) -> None:
        self.spoken = (text, language)


def test_voice_router_uses_exact_and_base_language_routes() -> None:
    recognizer = FakeRecognizer()
    synthesizer = FakeSynthesizer()
    output = FakeOutput()
    router = VoiceRouter(
        recognizers={"fr": recognizer},
        synthesizers={"fr-CA": synthesizer},
        outputs={"fr": output},
        default_language="fr-CA",
    )

    result = router.transcribe(b"audio", language="fr-CA")

    assert result == SpeechResult("bonjour", "fr", None)
    assert recognizer.language == "fr"
    assert router.synthesize("Bonjour", language="fr_ca") == b"Bonjour"
    assert synthesizer.language == "fr-ca"
    router.speak("Bonjour")
    assert output.spoken == ("Bonjour", "fr")


def test_voice_router_requires_supported_explicit_language() -> None:
    router = VoiceRouter(recognizers={"en": FakeRecognizer()})

    with pytest.raises(LookupError, match="language is required"):
        router.transcribe(b"audio")
    with pytest.raises(LookupError, match="No speech recognizer"):
        router.transcribe(b"audio", language="de-DE")


def test_voice_router_rejects_invalid_or_ambiguous_registrations() -> None:
    with pytest.raises(ValueError, match="valid language tag"):
        VoiceRouter(recognizers={"english": FakeRecognizer()})
    with pytest.raises(ValueError, match="duplicate normalized language"):
        VoiceRouter(
            synthesizers={
                "en-US": FakeSynthesizer(),
                "en_us": FakeSynthesizer(),
            }
        )
    with pytest.raises(TypeError, match="invalid type"):
        VoiceRouter(outputs={"en": object()})  # type: ignore[dict-item]



def test_voice_session_bounds_and_normalizes_transcription():
    recognizer = FakeRecognizer()
    session = VoiceSession(
        VoiceRouter(recognizers={"fr": recognizer}),
        max_audio_bytes=4,
        max_transcript_chars=20,
    )

    assert session.transcribe(b"wav!", language="fr") == SpeechResult(
        "bonjour", "fr", None
    )
    with pytest.raises(ValueError, match="byte limit"):
        session.transcribe(b"too-long", language="fr")


def test_voice_session_rejects_invalid_confidence():
    class InvalidConfidenceRecognizer(SpeechRecognizer):
        def transcribe(
            self, audio: bytes, *, language: str | None = None
        ) -> SpeechResult:
            return SpeechResult("hello", language, float("nan"))

    session = VoiceSession(
        VoiceRouter(recognizers={"en": InvalidConfidenceRecognizer()})
    )
    with pytest.raises(ValueError, match="confidence"):
        session.transcribe(b"audio", language="en")


def test_voice_session_speaks_accessible_normalized_text():
    output = FakeOutput()
    session = VoiceSession(VoiceRouter(outputs={"en": output}))

    session.speak("# Hello **world**", language="en")

    assert output.spoken == ("Hello world", "en")


def test_voice_session_rejects_oversized_or_empty_speech():
    output = FakeOutput()
    session = VoiceSession(
        VoiceRouter(outputs={"en": output}),
        max_speech_chars=5,
    )

    with pytest.raises(ValueError, match="character limit"):
        session.speak("hello there", language="en")
    with pytest.raises(ValueError, match="readable content"):
        session.speak("   ", language="en")
