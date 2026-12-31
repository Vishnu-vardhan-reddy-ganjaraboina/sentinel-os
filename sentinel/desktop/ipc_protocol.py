"""Bounded framing primitives for the future local desktop IPC transport.

This module only encodes and decodes frames. It does not create sockets,
authenticate peers, or provide confidentiality.
"""

from __future__ import annotations

import json
import struct
from collections.abc import Mapping
from typing import Any

_HEADER = struct.Struct("!I")
MAX_FRAME_BYTES = 1_048_576


class IPCFrameError(ValueError):
    """Raised when an IPC frame is malformed or exceeds configured limits."""


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise IPCFrameError("JSON frame contains a duplicate object key.")
        result[key] = value
    return result


def _reject_non_finite(value: str) -> None:
    raise IPCFrameError(f"JSON frame contains invalid numeric constant: {value}.")


def encode_frame(message: Mapping[str, Any]) -> bytes:
    """Encode one JSON object as a four-byte-length-prefixed UTF-8 frame."""
    if not isinstance(message, Mapping):
        raise TypeError("message must be a mapping.")
    try:
        payload = json.dumps(
            dict(message),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise IPCFrameError("Message cannot be encoded as strict JSON.") from exc
    if not payload or len(payload) > MAX_FRAME_BYTES:
        raise IPCFrameError("Encoded IPC frame is outside the permitted size.")
    return _HEADER.pack(len(payload)) + payload


def decode_frame(frame: bytes) -> dict[str, Any]:
    """Decode exactly one complete frame; reject truncation and trailing bytes."""
    if not isinstance(frame, bytes):
        raise TypeError("frame must be bytes.")
    if len(frame) < _HEADER.size:
        raise IPCFrameError("IPC frame is missing its length header.")
    (length,) = _HEADER.unpack(frame[:_HEADER.size])
    if length == 0 or length > MAX_FRAME_BYTES:
        raise IPCFrameError("Declared IPC frame size is outside the permitted range.")
    if len(frame) != _HEADER.size + length:
        raise IPCFrameError("IPC frame length does not match its payload.")
    try:
        decoded = json.loads(
            frame[_HEADER.size:].decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise IPCFrameError("IPC frame does not contain valid UTF-8 JSON.") from exc
    if not isinstance(decoded, dict):
        raise IPCFrameError("IPC frame payload must be a JSON object.")
    return decoded
