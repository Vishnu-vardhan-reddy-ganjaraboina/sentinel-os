"""Bounded framing and versioned message validation for desktop IPC.

This module does not create sockets, authenticate peers, or provide
confidentiality. Those properties belong to the platform transport.
"""

from __future__ import annotations

import json
import struct
from collections.abc import Mapping
from typing import Any

_HEADER = struct.Struct("!I")
PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 1_048_576
MAX_REQUEST_ID_LENGTH = 128
_MESSAGE_TYPES = frozenset({"request", "response", "event"})
_ENVELOPE_KEYS = frozenset({"version", "request_id", "type", "payload"})


class IPCFrameError(ValueError):
    """Raised when an IPC frame or message envelope is malformed."""


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise IPCFrameError("JSON frame contains a duplicate object key.")
        result[key] = value
    return result


def _reject_non_finite(value: str) -> None:
    raise IPCFrameError(f"JSON frame contains invalid numeric constant: {value}.")


def validate_message(message: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and copy one protocol-v1 envelope with an object payload."""
    if not isinstance(message, Mapping):
        raise IPCFrameError("IPC message must be an object.")
    if set(message) != _ENVELOPE_KEYS:
        raise IPCFrameError("IPC message has missing or unknown envelope fields.")
    version = message["version"]
    if type(version) is not int or version != PROTOCOL_VERSION:
        raise IPCFrameError("Unsupported IPC protocol version.")
    request_id = message["request_id"]
    if (
        not isinstance(request_id, str)
        or not request_id
        or len(request_id) > MAX_REQUEST_ID_LENGTH
        or not request_id.isascii()
        or any(ord(char) < 33 or ord(char) > 126 for char in request_id)
    ):
        raise IPCFrameError("IPC request_id is invalid.")
    message_type = message["type"]
    if not isinstance(message_type, str) or message_type not in _MESSAGE_TYPES:
        raise IPCFrameError("IPC message type is unsupported.")
    payload = message["payload"]
    if not isinstance(payload, dict):
        raise IPCFrameError("IPC message payload must be an object.")
    try:
        json.dumps(payload, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, UnicodeEncodeError, RecursionError) as exc:
        raise IPCFrameError("IPC payload must contain strict JSON values.") from exc
    return {
        "version": PROTOCOL_VERSION,
        "request_id": request_id,
        "type": message_type,
        "payload": payload.copy(),
    }


def encode_frame(message: Mapping[str, Any]) -> bytes:
    """Validate and encode one length-prefixed UTF-8 JSON envelope."""
    envelope = validate_message(message)
    try:
        payload = json.dumps(
            envelope,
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
    """Decode exactly one complete frame and validate its protocol envelope."""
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
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise IPCFrameError("IPC frame does not contain valid UTF-8 JSON.") from exc
    if not isinstance(decoded, dict):
        raise IPCFrameError("IPC frame payload must be a JSON object.")
    return validate_message(decoded)


def _receive_exact(stream: Any, size: int) -> bytes:
    """Read exactly size bytes from a socket-like stream or raise IPCFrameError."""
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = stream.recv(remaining)
        if not chunk:
            raise IPCFrameError("IPC stream closed before the frame was complete.")
        if not isinstance(chunk, bytes) or len(chunk) > remaining:
            raise IPCFrameError("IPC stream returned an invalid read result.")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def receive_frame(stream: Any) -> dict[str, Any]:
    """Read one bounded frame from a socket-like byte stream."""
    header = _receive_exact(stream, _HEADER.size)
    (length,) = _HEADER.unpack(header)
    if length == 0 or length > MAX_FRAME_BYTES:
        raise IPCFrameError("Declared IPC frame size is outside the permitted range.")
    payload = _receive_exact(stream, length)
    return decode_frame(header + payload)


def send_frame(stream: Any, message: Mapping[str, Any]) -> None:
    """Write one complete encoded frame to a socket-like byte stream."""
    frame = encode_frame(message)
    try:
        stream.sendall(frame)
    except (AttributeError, OSError) as exc:
        raise IPCFrameError("IPC stream failed while sending a frame.") from exc
