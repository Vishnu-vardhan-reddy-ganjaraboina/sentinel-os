from __future__ import annotations

import io
import sys
import types
import wave

import pytest

from sentinel.voice.providers import VoskRecognizer


def _wav_bytes(*, frames: int = 16_000, sample_rate: int = 16_000) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(b"\x00\x00" * frames)
    return output.getvalue()


def test_vosk_rejects_audio_over_byte_limit_before_model_load(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_calls: list[str] = []
    fake_vosk = types.SimpleNamespace(
        Model=lambda path: model_calls.append(path),
        KaldiRecognizer=lambda *args: pytest.fail("recognizer must not be created"),
    )
    monkeypatch.setitem(sys.modules, "vosk", fake_vosk)
    recognizer = VoskRecognizer(tmp_path, max_audio_bytes=32)

    with pytest.raises(ValueError, match="byte limit"):
        recognizer.transcribe(b"x" * 33)

    assert model_calls == []


def test_vosk_rejects_audio_over_duration_before_model_load(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_calls: list[str] = []
    fake_vosk = types.SimpleNamespace(
        Model=lambda path: model_calls.append(path),
        KaldiRecognizer=lambda *args: pytest.fail("recognizer must not be created"),
    )
    monkeypatch.setitem(sys.modules, "vosk", fake_vosk)
    recognizer = VoskRecognizer(tmp_path, max_duration_seconds=1)

    with pytest.raises(ValueError, match="duration limit"):
        recognizer.transcribe(_wav_bytes(frames=32_000))

    assert model_calls == []


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"max_audio_bytes": 0}, "max_audio_bytes"),
        ({"max_audio_bytes": True}, "max_audio_bytes"),
        ({"max_duration_seconds": 0}, "max_duration_seconds"),
        ({"max_duration_seconds": True}, "max_duration_seconds"),
    ],
)
def test_vosk_rejects_invalid_audio_limits(tmp_path, kwargs, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        VoskRecognizer(tmp_path, **kwargs)
