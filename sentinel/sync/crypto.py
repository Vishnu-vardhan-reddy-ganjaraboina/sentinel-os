"""Ed25519 signing helpers for Sentinel synchronization messages."""

from __future__ import annotations

from dataclasses import replace

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from sentinel.sync.models import SyncMessage

_SIGNATURE_DOMAIN = b"sentinel-sync-v1\x00"


def public_key_bytes(public_key: Ed25519PublicKey) -> bytes:
    """Serialize an Ed25519 public key in its raw 32-byte representation."""
    if not isinstance(public_key, Ed25519PublicKey):
        raise TypeError("public_key must be an Ed25519PublicKey.")
    return public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )


def load_public_key(raw_key: bytes) -> Ed25519PublicKey:
    """Load a raw Ed25519 public key."""
    if not isinstance(raw_key, bytes) or len(raw_key) != 32:
        raise ValueError("An Ed25519 public key must contain exactly 32 bytes.")
    return Ed25519PublicKey.from_public_bytes(raw_key)


def sign_message(
    message: SyncMessage,
    private_key: Ed25519PrivateKey,
) -> SyncMessage:
    """Return a copy of the message signed with the supplied private key."""
    if not isinstance(message, SyncMessage):
        raise TypeError("message must be a SyncMessage.")
    if not isinstance(private_key, Ed25519PrivateKey):
        raise TypeError("private_key must be an Ed25519PrivateKey.")
    signature = private_key.sign(_SIGNATURE_DOMAIN + message.canonical_bytes())
    return replace(message, signature=signature)


def verify_message(
    message: SyncMessage,
    public_key: Ed25519PublicKey,
) -> bool:
    """Verify the message signature; malformed signatures return False."""
    if not isinstance(message, SyncMessage):
        raise TypeError("message must be a SyncMessage.")
    if not isinstance(public_key, Ed25519PublicKey):
        raise TypeError("public_key must be an Ed25519PublicKey.")
    if len(message.signature) != 64:
        return False
    try:
        public_key.verify(
            message.signature,
            _SIGNATURE_DOMAIN + message.canonical_bytes(),
        )
    except InvalidSignature:
        return False
    return True
