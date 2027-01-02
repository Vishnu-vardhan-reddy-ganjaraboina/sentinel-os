"""Provider-neutral voice and accessibility contracts."""

from sentinel.voice.accessibility import normalize_transcript, to_speech_text
from sentinel.voice.interfaces import (
    SpeechOutput,
    SpeechRecognizer,
    SpeechResult,
    SpeechSynthesizer,
)
from sentinel.voice.providers import Pyttsx3Output, Pyttsx3Synthesizer, VoskRecognizer
from sentinel.voice.router import VoiceRouter
from sentinel.voice.session import VoiceSession

__all__ = [
    "SpeechOutput",
    "SpeechRecognizer",
    "SpeechResult",
    "SpeechSynthesizer",
    "VoskRecognizer",
    "Pyttsx3Synthesizer",
    "Pyttsx3Output",
    "VoiceRouter",
    "VoiceSession",
    "normalize_transcript",
    "to_speech_text",
]
