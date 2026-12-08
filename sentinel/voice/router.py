"""Explicit language-based routing for pluggable voice providers."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from types import MappingProxyType

from sentinel.voice.interfaces import (
    SpeechOutput,
    SpeechRecognizer,
    SpeechResult,
    SpeechSynthesizer,
)

_LANGUAGE_TAG = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")


class VoiceRouter:
    """Route voice input and output through explicitly registered locales.

    A regional tag may fall back to its registered base language (``fr-CA``
    to ``fr``). No implicit default is selected unless one is configured.
    Each recognizer should be constructed with the matching local model and
    each synthesis provider with the intended installed voice.
    """

    def __init__(
        self,
        *,
        recognizers: Mapping[str, SpeechRecognizer] | None = None,
        synthesizers: Mapping[str, SpeechSynthesizer] | None = None,
        outputs: Mapping[str, SpeechOutput] | None = None,
        default_language: str | None = None,
    ) -> None:
        self._recognizers = _providers(
            recognizers,
            lambda value: isinstance(value, SpeechRecognizer),
            "recognizer",
        )
        self._synthesizers = _providers(
            synthesizers,
            lambda value: isinstance(value, SpeechSynthesizer),
            "synthesizer",
        )
        self._outputs = _providers(
            outputs,
            lambda value: isinstance(value, SpeechOutput),
            "output",
        )
        self._default_language = (
            _normalize_language(default_language)
            if default_language is not None
            else None
        )

    def transcribe(
        self,
        audio: bytes,
        *,
        language: str | None = None,
    ) -> SpeechResult:
        provider, selected_language = self._select(
            self._recognizers, language, "recognizer"
        )
        result = provider.transcribe(audio, language=selected_language)
        if not isinstance(result, SpeechResult):
            raise TypeError("speech recognizer must return SpeechResult")
        if result.language is not None:
            return result
        return SpeechResult(result.text, selected_language, result.confidence)

    def synthesize(self, text: str, *, language: str | None = None) -> bytes:
        provider, selected_language = self._select(
            self._synthesizers, language, "synthesizer"
        )
        audio = provider.synthesize(text, language=selected_language)
        if not isinstance(audio, bytes):
            raise TypeError("speech synthesizer must return bytes")
        return audio

    def speak(self, text: str, *, language: str | None = None) -> None:
        provider, selected_language = self._select(self._outputs, language, "output")
        provider.speak(text, language=selected_language)

    def _select[ProviderT](
        self,
        providers: Mapping[str, ProviderT],
        requested: str | None,
        provider_kind: str,
    ) -> tuple[ProviderT, str]:
        if requested is None:
            requested = self._default_language
        if requested is None:
            raise LookupError(f"A language is required for speech {provider_kind}.")
        normalized = _normalize_language(requested)
        candidates = [normalized]
        while "-" in candidates[-1]:
            candidates.append(candidates[-1].rsplit("-", 1)[0])
        for candidate in candidates:
            provider = providers.get(candidate)
            if provider is not None:
                return provider, candidate
        raise LookupError(
            f"No speech {provider_kind} is registered for language {normalized!r}."
        )


def _providers[ProviderT](
    values: Mapping[str, ProviderT] | None,
    predicate: Callable[[object], bool],
    label: str,
) -> Mapping[str, ProviderT]:
    if values is None:
        return MappingProxyType({})
    if not isinstance(values, Mapping) or not values:
        raise ValueError(f"{label}s must be a non-empty mapping or None")
    normalized: dict[str, ProviderT] = {}
    for language, provider in values.items():
        key = _normalize_language(language)
        if key in normalized:
            raise ValueError(f"duplicate normalized language {key!r}")
        if not predicate(provider):
            raise TypeError(f"{label} provider for {key!r} has an invalid type")
        normalized[key] = provider
    return MappingProxyType(normalized)


def _normalize_language(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError("language must be a string")
    normalized = value.strip().replace("_", "-")
    if not _LANGUAGE_TAG.fullmatch(normalized):
        raise ValueError("language must be a valid language tag")
    parts = normalized.split("-")
    return "-".join(
        [parts[0].lower(), *(part.lower() for part in parts[1:])]
    )
