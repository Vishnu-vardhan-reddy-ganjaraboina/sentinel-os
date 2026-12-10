"""Tests for synchronization message envelopes and Ed25519 signatures."""

from dataclasses import FrozenInstanceError
from typing import Any, cast

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sentinel.sync.crypto import (
    load_public_key,
    public_key_bytes,
    sign_message,
    verify_message,
)
from sentinel.sync.models import SyncMessage


def attempt_nested_mutation(value: Any) -> None:
    cast(Any, value)["value"] = "blocked"


def attempt_frozen_attribute_mutation(value: Any) -> None:
    value.sequence = 2


def make_message(**overrides: object) -> SyncMessage:
    values: dict[str, object] = {
        "sender_id": "device-a",
        "recipient_id": "device-b",
        "sequence": 1,
        "payload": {"records": {"theme": "dark"}, "items": [1, 2]},
    }
    values.update(overrides)
    return SyncMessage(**values)  # type: ignore[arg-type]


def test_signature_round_trip_and_public_key_serialization() -> None:
    private_key = Ed25519PrivateKey.generate()
    message = make_message()

    signed = sign_message(message, private_key)
    restored_key = load_public_key(public_key_bytes(private_key.public_key()))

    assert len(signed.signature) == 64
    assert verify_message(signed, restored_key)


def test_signature_is_bound_to_recipient_and_payload() -> None:
    private_key = Ed25519PrivateKey.generate()
    signed = sign_message(make_message(), private_key)

    changed_recipient = sign_message(
        make_message(recipient_id="device-c"),
        private_key,
    )
    assert verify_message(signed, private_key.public_key())
    assert not verify_message(
        make_message(recipient_id="device-c", signature=signed.signature),
        private_key.public_key(),
    )
    assert changed_recipient.recipient_id == "device-c"


def test_unsigned_message_is_not_verified() -> None:
    message = make_message()
    private_key = Ed25519PrivateKey.generate()

    assert not verify_message(message, private_key.public_key())


def test_wrong_key_does_not_verify() -> None:
    signed = sign_message(make_message(), Ed25519PrivateKey.generate())

    assert not verify_message(
        signed,
        Ed25519PrivateKey.generate().public_key(),
    )


def test_payload_is_detached_and_immutable() -> None:
    source: dict[str, Any] = {"nested": {"value": "original"}, "items": [1, 2]}
    message = make_message(payload=source)
    source["nested"]["value"] = "changed"

    assert message.payload["nested"]["value"] == "original"
    with pytest.raises(TypeError):
        attempt_nested_mutation(message.payload["nested"])
    with pytest.raises(FrozenInstanceError):
        attempt_frozen_attribute_mutation(message)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("sender_id", ""),
        ("sender_id", "../device"),
        ("recipient_id", "bad device"),
        ("sequence", 0),
        ("sequence", -1),
        ("sequence", True),
        ("protocol_version", 2),
        ("signature", b"short"),
        ("payload", {"bad": float("nan")}),
    ],
)
def test_invalid_message_fields_are_rejected(
    field: str,
    value: object,
) -> None:
    with pytest.raises((TypeError, ValueError)):
        make_message(**{field: value})


def test_envelope_serialization_round_trip() -> None:
    private_key = Ed25519PrivateKey.generate()
    signed = sign_message(make_message(), private_key)

    restored = SyncMessage.from_dict(signed.to_dict())

    assert restored == signed
    assert verify_message(restored, private_key.public_key())


def test_envelope_rejects_unexpected_fields() -> None:
    data = sign_message(
        make_message(),
        Ed25519PrivateKey.generate(),
    ).to_dict()
    data["extra"] = "not allowed"

    with pytest.raises(ValueError, match="fields"):
        SyncMessage.from_dict(data)


def test_canonical_bytes_are_independent_of_mapping_order() -> None:
    first = make_message(payload={"a": 1, "b": {"x": 2, "y": 3}})
    second = make_message(payload={"b": {"y": 3, "x": 2}, "a": 1})

    assert first.canonical_bytes() == second.canonical_bytes()

def test_payload_nesting_depth_is_bounded() -> None:
    nested: Any = "leaf"
    for _ in range(65):
        nested = {"nested": nested}

    with pytest.raises(ValueError, match="nesting depth"):
        make_message(payload={"data": nested})


def test_payload_node_count_is_bounded() -> None:
    with pytest.raises(ValueError, match="node count"):
        make_message(payload={"items": [None] * 100_001})

def test_envelope_accepts_empty_signature() -> None:
    message = make_message()
    restored = SyncMessage.from_dict(message.to_dict())

    assert restored.signature == b""
    assert restored == message


@pytest.mark.parametrize(
    ("signature_value", "error"),
    [
        ("AAAA", "encode"),
        ("A" * 100, "encode"),
        ("!" * 88, "valid base64"),
    ],
)
def test_envelope_rejects_invalid_signature_encoding(
    signature_value: str,
    error: str,
) -> None:
    data = make_message().to_dict()
    data["signature"] = signature_value

    with pytest.raises(ValueError, match=error):
        SyncMessage.from_dict(data)

