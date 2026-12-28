"""Secure local storage for Sentinel Ed25519 signing identities."""

from __future__ import annotations

import base64
import binascii
import ctypes
import hashlib
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
)

_SERVICE_NAME = "sentinel-os-sync-signing-v1"


_provisioning_lock = threading.RLock()


@contextmanager
def _provisioning_guard(service_name: str, device_id: str) -> Iterator[None]:
    """Serialize provisioning across cooperating processes on Windows."""
    if os.name != "nt":
        with _provisioning_lock:
            yield
        return

    ctypes_api = cast(Any, ctypes)
    win_dll = cast(Callable[..., Any], ctypes_api.WinDLL)
    kernel32 = win_dll("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = (
        ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p
    )
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = (
        ctypes.c_void_p, ctypes.c_uint32
    )
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.ReleaseMutex.argtypes = (ctypes.c_void_p,)
    kernel32.ReleaseMutex.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel32.CloseHandle.restype = ctypes.c_int

    identity = service_name.encode("utf-8") + b"\0" + device_id.encode("utf-8")
    digest = hashlib.sha256(identity).hexdigest()
    name = f"Local\\SentinelOS-Sync-Provision-{digest}"

    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        raise RuntimeError("Signing identity provisioning lock is unavailable.")

    acquired = False
    try:
        result = kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)
        if result not in (0x00000000, 0x00000080):
            raise RuntimeError("Signing identity provisioning lock failed.")
        acquired = True
        yield
    finally:
        try:
            if acquired and not kernel32.ReleaseMutex(handle):
                raise RuntimeError("Signing identity provisioning lock release failed.")
        finally:
            kernel32.CloseHandle(handle)



class CredentialStore(Protocol):
    """Minimal OS credential-store interface."""

    def get_password(self, service: str, username: str) -> str | None: ...

    def set_password(self, service: str, username: str, password: str) -> None: ...


@dataclass(frozen=True, slots=True)
class SigningIdentity:
    """An in-memory signing identity; private key is excluded from repr."""

    private_key: Ed25519PrivateKey = field(repr=False, compare=False)
    public_key: bytes
    fingerprint: str


class SigningKeyProvider:
    """Store Ed25519 private keys in an injected OS credential store."""

    def __init__(
        self,
        credential_store: CredentialStore,
        device_id: str,
        service_name: str = _SERVICE_NAME,
    ) -> None:
        if not isinstance(device_id, str) or not device_id.strip():
            raise ValueError("device_id must be a non-empty string.")
        if not isinstance(service_name, str) or not service_name.strip():
            raise ValueError("service_name must be a non-empty string.")
        if not callable(getattr(credential_store, "get_password", None)):
            raise TypeError("Credential store must provide get_password.")
        if not callable(getattr(credential_store, "set_password", None)):
            raise TypeError("Credential store must provide set_password.")

        self._store = credential_store
        self._device_id = device_id
        self._service_name = service_name

    @property
    def device_id(self) -> str:
        '''Return the device identifier bound to this credential.'''
        return self._device_id

    @classmethod
    def from_windows_vault(cls, device_id: str) -> SigningKeyProvider:
        """Create a provider only when Windows Credential Vault is active."""
        import keyring
        from keyring.backends.Windows import WinVaultKeyring

        backend = keyring.get_keyring()
        if type(backend) is not WinVaultKeyring:
            raise RuntimeError(
                "Windows Credential Vault is not the active keyring backend."
            )
        if getattr(backend, "priority", 0) <= 0:
            raise RuntimeError("Windows Credential Vault backend is unavailable.")

        return cls(backend, device_id)

    @staticmethod
    def _fingerprint(public_key: bytes) -> str:
        return hashlib.sha256(public_key).hexdigest()

    @staticmethod
    def _serialize_private_key(private_key: Ed25519PrivateKey) -> str:
        raw = private_key.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )
        return base64.b64encode(raw).decode("ascii")

    def _get_credential(self) -> str | None:
        try:
            return self._store.get_password(self._service_name, self._device_id)
        except Exception:
            raise RuntimeError("Credential store operation failed.") from None

    def _set_credential(self, encoded: str) -> None:
        try:
            self._store.set_password(
                self._service_name, self._device_id, encoded
            )
        except Exception:
            raise RuntimeError("Credential store operation failed.") from None

    def _identity_from_secret(
        self,
        encoded_secret: str,
        expected_fingerprint: str | None = None,
    ) -> SigningIdentity:
        if not isinstance(encoded_secret, str):
            raise RuntimeError("Stored signing key is malformed.")
        try:
            raw = base64.b64decode(encoded_secret, validate=True)
        except (ValueError, binascii.Error):
            raise RuntimeError("Stored signing key is malformed.") from None

        if len(raw) != 32:
            raise RuntimeError("Stored Ed25519 private key has an invalid length.")

        try:
            private_key = Ed25519PrivateKey.from_private_bytes(raw)
        except ValueError:
            raise RuntimeError("Stored Ed25519 private key is invalid.") from None

        public_key = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        fingerprint = self._fingerprint(public_key)

        if (
            expected_fingerprint is not None
            and fingerprint != expected_fingerprint
        ):
            raise RuntimeError("Signing-key fingerprint verification failed.")

        return SigningIdentity(
            private_key=private_key,
            public_key=public_key,
            fingerprint=fingerprint,
        )

    def create_identity(self) -> SigningIdentity:
        """Create an identity only when no credential currently exists."""
        with _provisioning_guard(self._service_name, self._device_id):
            existing = self._get_credential()
            if existing is not None:
                raise FileExistsError(
                    "A signing identity already exists for this device."
                )

            private_key = Ed25519PrivateKey.generate()
            encoded = self._serialize_private_key(private_key)
            self._set_credential(encoded)

            recovered = self._get_credential()
            if recovered is None or recovered != encoded:
                raise RuntimeError("Signing-key credential verification failed.")

            return self._identity_from_secret(recovered)

    def load_identity(
        self,
        expected_fingerprint: str | None = None,
    ) -> SigningIdentity:
        """Load an existing identity; never create or replace a missing key."""
        encoded = self._get_credential()
        if encoded is None:
            raise FileNotFoundError(
                "No signing identity exists for this device."
            )

        return self._identity_from_secret(encoded, expected_fingerprint)
