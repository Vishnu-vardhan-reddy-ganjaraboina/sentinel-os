from __future__ import annotations

import json

import pytest

from sentinel.memory.export_crypto import (
    decrypt_owner_export,
    encrypt_owner_export,
)


def test_owner_export_encryption_round_trip_and_randomized_salts():
    plaintext = b'{"format":"sentinel-owner-memory","version":1,"records":[]}'
    first = encrypt_owner_export(plaintext, "correct horse battery staple")
    second = encrypt_owner_export(plaintext, "correct horse battery staple")

    assert first != second
    assert decrypt_owner_export(
        first, "correct horse battery staple"
    ) == plaintext
    assert decrypt_owner_export(
        second, "correct horse battery staple"
    ) == plaintext


def test_owner_export_decryption_rejects_wrong_passphrase_and_tampering():
    envelope = encrypt_owner_export(b"private memory export", "a strong passphrase")

    with pytest.raises(ValueError, match="authentication failed"):
        decrypt_owner_export(envelope, "incorrect passphrase")

    document = json.loads(envelope)
    ciphertext = document["ciphertext"]
    document["ciphertext"] = ("A" if ciphertext[0] != "A" else "B") + ciphertext[1:]
    tampered = json.dumps(document, separators=(",", ":")).encode()

    with pytest.raises(ValueError, match="authentication failed"):
        decrypt_owner_export(tampered, "a strong passphrase")


@pytest.mark.parametrize(
    "envelope",
    [
        b"",
        b"not-json",
        b'{"format":"sentinel-owner-memory","format":"sentinel-owner-memory"}',
        b'{"format":"sentinel-owner-memory","version":2}',
    ],
)
def test_owner_export_decryption_rejects_malformed_envelopes(envelope):
    with pytest.raises(ValueError):
        decrypt_owner_export(envelope, "a strong passphrase")


@pytest.mark.parametrize("passphrase", ["", "x" * 1025])
def test_owner_export_rejects_invalid_passphrase_length(passphrase):
    with pytest.raises(ValueError, match="passphrase length"):
        encrypt_owner_export(b"payload", passphrase)


def test_owner_export_rejects_non_bytes_plaintext():
    with pytest.raises(TypeError, match="plaintext must be bytes"):
        encrypt_owner_export("not bytes", "a strong passphrase")  # type: ignore[arg-type]
