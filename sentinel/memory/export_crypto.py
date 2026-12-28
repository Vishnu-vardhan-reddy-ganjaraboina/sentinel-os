from __future__ import annotations

import base64
import json
import re
import secrets
from typing import Final

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

_FORMAT: Final = "sentinel-owner-memory"
_VERSION: Final = 2
_ALGORITHM: Final = "fernet"
_KDF: Final = "pbkdf2-hmac-sha256"
_ITERATIONS: Final = 900_000
_SALT_BYTES: Final = 16
_MAX_PASSPHRASE_BYTES: Final = 1024
_MAX_PLAINTEXT_BYTES: Final = 64 * 1024 * 1024
_MAX_ENVELOPE_BYTES: Final = 96 * 1024 * 1024
_ENVELOPE_KEYS: Final = frozenset(
    {"format", "version", "algorithm", "kdf", "salt", "iterations", "ciphertext"}
)
_B64_PATTERN: Final = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")


def _reject_duplicate_keys(
    pairs: list[tuple[str, object]],
) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Encrypted owner export contains duplicate JSON keys.")
        result[key] = value
    return result


def _passphrase_bytes(passphrase: str) -> bytes:
    if not isinstance(passphrase, str):
        raise TypeError("Export passphrase must be a string.")

    try:
        encoded = passphrase.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise ValueError("Export passphrase is not valid UTF-8.") from exc

    if not encoded or len(encoded) > _MAX_PASSPHRASE_BYTES:
        raise ValueError("Export passphrase length is invalid.")

    return encoded


def _derive_key(passphrase: bytes, salt: bytes) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=_ITERATIONS,
    )
    return base64.urlsafe_b64encode(kdf.derive(passphrase))


def encrypt_owner_export(plaintext: bytes, passphrase: str) -> bytes:
    """Encrypt a validated owner-export document into a portable envelope."""
    if not isinstance(plaintext, bytes):
        raise TypeError("Owner export plaintext must be bytes.")
    if len(plaintext) > _MAX_PLAINTEXT_BYTES:
        raise ValueError("Owner memory export exceeds the plaintext size limit.")

    password = _passphrase_bytes(passphrase)
    salt = secrets.token_bytes(_SALT_BYTES)
    key = _derive_key(password, salt)
    ciphertext = Fernet(key).encrypt(plaintext)

    envelope = {
        "format": _FORMAT,
        "version": _VERSION,
        "algorithm": _ALGORITHM,
        "kdf": _KDF,
        "salt": base64.urlsafe_b64encode(salt).decode("ascii"),
        "iterations": _ITERATIONS,
        "ciphertext": ciphertext.decode("ascii"),
    }
    raw = json.dumps(
        envelope,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")

    if len(raw) > _MAX_ENVELOPE_BYTES:
        raise ValueError("Encrypted owner export exceeds the file size limit.")

    return raw


def decrypt_owner_export(envelope_bytes: bytes, passphrase: str) -> bytes:
    """Authenticate and decrypt a strict version-2 owner-export envelope."""
    if not isinstance(envelope_bytes, bytes):
        raise TypeError("Encrypted owner export must be bytes.")
    if not envelope_bytes or len(envelope_bytes) > _MAX_ENVELOPE_BYTES:
        raise ValueError("Encrypted owner export size is invalid.")

    password = _passphrase_bytes(passphrase)

    try:
        envelope = json.loads(
            envelope_bytes.decode("utf-8", errors="strict"),
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Encrypted owner export envelope is invalid.") from exc

    if not isinstance(envelope, dict) or set(envelope) != _ENVELOPE_KEYS:
        raise ValueError("Encrypted owner export envelope is invalid.")

    if (
        envelope["format"] != _FORMAT
        or type(envelope["version"]) is not int
        or envelope["version"] != _VERSION
        or envelope["algorithm"] != _ALGORITHM
        or envelope["kdf"] != _KDF
        or type(envelope["iterations"]) is not int
        or envelope["iterations"] != _ITERATIONS
    ):
        raise ValueError("Encrypted owner export parameters are unsupported.")

    salt_text = envelope["salt"]
    ciphertext_text = envelope["ciphertext"]
    if not isinstance(salt_text, str) or not isinstance(ciphertext_text, str):
        raise ValueError("Encrypted owner export envelope is invalid.")

    if not _B64_PATTERN.fullmatch(salt_text):
        raise ValueError("Encrypted owner export salt is invalid.")
    if not _B64_PATTERN.fullmatch(ciphertext_text):
        raise ValueError("Encrypted owner export ciphertext is invalid.")

    try:
        salt = base64.b64decode(
            salt_text.encode("ascii") + b"=" * (-len(salt_text) % 4),
            altchars=b"-_",
            validate=True,
        )
        ciphertext_token = ciphertext_text.encode("ascii")
        ciphertext_token += b"=" * (-len(ciphertext_token) % 4)
        base64.b64decode(
            ciphertext_token,
            altchars=b"-_",
            validate=True,
        )
    except (ValueError, UnicodeEncodeError) as exc:
        raise ValueError("Encrypted owner export encoding is invalid.") from exc

    if len(salt) != _SALT_BYTES or not ciphertext_token:
        raise ValueError("Encrypted owner export envelope is invalid.")

    try:
        plaintext = Fernet(_derive_key(password, salt)).decrypt(ciphertext_token)
    except InvalidToken as exc:
        raise ValueError("Owner memory export authentication failed.") from exc

    if len(plaintext) > _MAX_PLAINTEXT_BYTES:
        raise ValueError("Owner memory export exceeds the plaintext size limit.")

    return plaintext
