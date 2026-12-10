"""Validated message envelopes for the Sentinel synchronization protocol."""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

_PROTOCOL_VERSION = 1
_MAX_MESSAGE_BYTES = 1_048_576
_MAX_PAYLOAD_DEPTH = 64
_MAX_PAYLOAD_NODES = 100_000
_DEVICE_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_ENVELOPE_FIELDS = {
    "protocol_version",
    "sender_id",
    "recipient_id",
    "sequence",
    "payload",
    "signature",
}


def _validate_device_id(value: object, field: str) -> str:
    if not isinstance(value, str) or not _DEVICE_ID_PATTERN.fullmatch(value):
        raise ValueError(f"{field} must be a valid device identifier.")
    return value


def _freeze_json(
    value: Any,
    *,
    _depth: int = 0,
    _node_count: list[int] | None = None,
) -> Any:
    """Validate JSON values and return a bounded, detached immutable copy."""
    if _depth > _MAX_PAYLOAD_DEPTH:
        raise ValueError("Payload exceeds the maximum nesting depth.")

    if _node_count is None:
        _node_count = [0]
    _node_count[0] += 1
    if _node_count[0] > _MAX_PAYLOAD_NODES:
        raise ValueError("Payload exceeds the maximum node count.")

    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise ValueError("Payload object keys must be strings.")
        return MappingProxyType(
            {
                key: _freeze_json(
                    item,
                    _depth=_depth + 1,
                    _node_count=_node_count,
                )
                for key, item in value.items()
            }
        )
    if isinstance(value, (list, tuple)):
        return tuple(
            _freeze_json(
                item,
                _depth=_depth + 1,
                _node_count=_node_count,
            )
            for item in value
        )
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not __import__("math").isfinite(value):
            raise ValueError("Payload numbers must be finite.")
        return value
    raise ValueError("Payload must contain only JSON-compatible values.")


def _thaw_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class SyncMessage:
    """A signed, recipient-bound synchronization message."""

    sender_id: str
    recipient_id: str
    sequence: int
    payload: Mapping[str, Any]
    signature: bytes = b""
    protocol_version: int = _PROTOCOL_VERSION

    def __post_init__(self) -> None:
        if self.protocol_version != _PROTOCOL_VERSION:
            raise ValueError("Unsupported synchronization protocol version.")
        _validate_device_id(self.sender_id, "sender_id")
        _validate_device_id(self.recipient_id, "recipient_id")
        if (
            isinstance(self.sequence, bool)
            or not isinstance(self.sequence, int)
            or self.sequence < 1
        ):
            raise ValueError("sequence must be a positive integer.")
        if not isinstance(self.payload, Mapping):
            raise ValueError("payload must be a mapping.")
        if not isinstance(self.signature, bytes):
            raise TypeError("signature must be bytes.")
        if len(self.signature) not in (0, 64):
            raise ValueError("signature must be empty or 64 bytes.")

        frozen_payload = _freeze_json(dict(self.payload))
        object.__setattr__(self, "payload", frozen_payload)

        encoded = self.canonical_bytes()
        if len(encoded) + len(self.signature) > _MAX_MESSAGE_BYTES:
            raise ValueError("Synchronization message exceeds the size limit.")

    def unsigned_dict(self) -> dict[str, Any]:
        """Return the exact fields covered by the digital signature."""
        return {
            "protocol_version": self.protocol_version,
            "sender_id": self.sender_id,
            "recipient_id": self.recipient_id,
            "sequence": self.sequence,
            "payload": _thaw_json(self.payload),
        }

    def canonical_bytes(self) -> bytes:
        """Return deterministic UTF-8 JSON bytes for signature operations."""
        try:
            encoded = json.dumps(
                self.unsigned_dict(),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError, UnicodeError) as exc:
            raise ValueError("Message cannot be canonically encoded.") from exc
        if len(encoded) > _MAX_MESSAGE_BYTES:
            raise ValueError("Synchronization message exceeds the size limit.")
        return encoded

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable envelope."""
        return {
            **self.unsigned_dict(),
            "signature": base64.b64encode(self.signature).decode("ascii"),
        }

    @classmethod
    def from_dict(cls, value: object) -> SyncMessage:
        """Parse an envelope while rejecting missing or unexpected fields."""
        if not isinstance(value, dict) or set(value) != _ENVELOPE_FIELDS:
            raise ValueError("Invalid synchronization envelope fields.")
        signature_value = value["signature"]
        if not isinstance(signature_value, str):
            raise ValueError("signature must be base64 text.")
        if len(signature_value) not in (0, 88):
            raise ValueError("signature must encode an empty or 64-byte value.")
        try:
            signature = base64.b64decode(signature_value, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("signature is not valid base64.") from exc
        return cls(
            protocol_version=value["protocol_version"],
            sender_id=value["sender_id"],
            recipient_id=value["recipient_id"],
            sequence=value["sequence"],
            payload=value["payload"],
            signature=signature,
        )
