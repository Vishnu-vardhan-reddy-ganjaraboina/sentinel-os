"""SQLite-backed trusted-peer and replay-protected sync runtime."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import re
from collections.abc import Mapping
from threading import RLock
from typing import Any

from sentinel.kernel.service import Service
from sentinel.storage.runtime import StorageRuntimeService
from sentinel.sync.crypto import load_public_key, sign_message, verify_message
from sentinel.sync.models import SyncMessage

_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_KEY_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,255}\Z")
_PREFIX = "sync:v1:"


def _plain_json(value: Any, depth: int = 0) -> Any:
    """Convert immutable message payload values to bounded JSON values."""
    if depth > 32:
        raise ValueError("Sync payload nesting exceeds the maximum depth.")

    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("Sync payload object keys must be strings.")
            result[key] = _plain_json(item, depth + 1)
        return result

    if isinstance(value, tuple):
        return [_plain_json(item, depth + 1) for item in value]

    if value is None or isinstance(value, (str, bool, int)):
        return value

    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Sync payload contains a non-finite number.")
        return value

    raise ValueError("Sync payload contains an unsupported value.")


class SyncRuntimeService(Service):
    """Persist trusted peers and apply signed updates with replay protection.

    This service has no network transport or hardware authentication.
    Peer trust must be established by a local trusted caller.
    """

    def __init__(
        self,
        *,
        storage: StorageRuntimeService,
        device_id: str,
    ) -> None:
        super().__init__("sync", dependencies=("storage",))

        if not isinstance(storage, StorageRuntimeService):
            raise TypeError("storage must be a StorageRuntimeService.")
        if not isinstance(device_id, str) or not _ID_PATTERN.fullmatch(device_id):
            raise ValueError("Invalid local device ID.")

        self._storage_runtime = storage
        self._device_id = device_id
        self._lock = RLock()
        self._initialized = False

    @property
    def device_id(self) -> str:
        return self._device_id

    def initialize(self) -> None:
        """Require initialized SQLite storage with working transactions."""
        with self._lock:
            if self._initialized:
                return

            health = self._storage_runtime.health()
            if health.get("healthy") is not True:
                raise RuntimeError("Storage must be initialized before sync.")
            if health.get("backend") != "sqlite":
                raise RuntimeError("Sync requires the SQLite storage backend.")

            with self._storage_runtime.storage.atomic():
                pass

            self._initialized = True

    def shutdown(self) -> None:
        """Release active state without deleting persisted data."""
        with self._lock:
            self._initialized = False

    def health(self) -> Mapping[str, Any]:
        return {
            "healthy": self._initialized,
            "device_id": self._device_id,
            "transport": "not_configured",
            "hardware_authentication": False,
        }

    def trust_peer(
        self,
        peer_id: str,
        public_key: bytes,
        expected_fingerprint: str,
    ) -> str:
        """Trust a peer only after independent fingerprint verification."""
        self._require_initialized()
        self._validate_id(peer_id, "peer ID")

        if peer_id == self._device_id:
            raise ValueError("A device cannot trust itself as a peer.")
        if not isinstance(public_key, bytes) or len(public_key) != 32:
            raise ValueError("An Ed25519 public key must contain 32 bytes.")
        if (
            not isinstance(expected_fingerprint, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_fingerprint)
        ):
            raise ValueError(
                "Expected fingerprint must be 64 lowercase hex characters."
            )

        load_public_key(public_key)
        fingerprint = hashlib.sha256(public_key).hexdigest()
        if not hmac.compare_digest(fingerprint, expected_fingerprint):
            raise PermissionError("Peer fingerprint verification failed.")

        record = {
            "peer_id": peer_id,
            "public_key": base64.b64encode(public_key).decode("ascii"),
            "fingerprint": fingerprint,
        }

        with self._lock:
            self._require_initialized()
            with self._storage_runtime.storage.atomic():
                self._storage_runtime.storage.save(
                    self._peer_storage_key(peer_id),
                    record,
                )

        return fingerprint

    def untrust_peer(self, peer_id: str) -> None:
        """Remove trust but retain the replay counter permanently."""
        self._require_initialized()
        self._validate_id(peer_id, "peer ID")

        with self._lock:
            self._require_initialized()
            manager = self._storage_runtime.storage
            peer_key = self._peer_storage_key(peer_id)

            with manager.atomic():
                if manager.exists(peer_key):
                    manager.delete(peer_key)

    def list_trusted_peers(self) -> tuple[str, ...]:
        """Return sorted trusted peer identifiers."""
        self._require_initialized()
        prefix = f"{_PREFIX}peer:"
        with self._lock:
            self._require_initialized()
            keys = self._storage_runtime.storage.keys()
            return tuple(
                sorted(key[len(prefix):] for key in keys if key.startswith(prefix))
            )

    def apply_message(self, message: SyncMessage) -> None:
        """Verify and atomically apply one signed key/value update."""
        self._require_initialized()
        if not isinstance(message, SyncMessage):
            raise TypeError("message must be a SyncMessage.")
        if message.recipient_id != self._device_id:
            raise PermissionError("Sync message is addressed to another device.")

        self._validate_id(message.sender_id, "sender ID")
        payload = _plain_json(message.payload)
        if not isinstance(payload, dict) or set(payload) != {"key", "value"}:
            raise ValueError(
                "Sync payload must contain exactly 'key' and 'value'."
            )

        data_key = payload["key"]
        if not isinstance(data_key, str) or not _KEY_PATTERN.fullmatch(data_key):
            raise ValueError("Invalid synchronized data key.")
        if data_key.startswith(_PREFIX):
            raise ValueError("Reserved sync storage keys cannot be overwritten.")

        encoded_value = json.dumps(
            payload["value"],
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        if len(encoded_value.encode("utf-8")) > 65536:
            raise ValueError("Synchronized value exceeds 65536 bytes.")

        with self._lock:
            self._require_initialized()
            manager = self._storage_runtime.storage
            peer_key = self._peer_storage_key(message.sender_id)

            if not manager.exists(peer_key):
                raise PermissionError("Message sender is not a trusted peer.")

            peer_record = manager.load(peer_key)
            try:
                encoded_key = peer_record["public_key"]
                public_key_bytes = base64.b64decode(
                    encoded_key,
                    validate=True,
                )
                public_key = load_public_key(public_key_bytes)
            except (KeyError, TypeError, ValueError, binascii.Error) as exc:
                raise PermissionError("Trusted peer record is invalid.") from exc

            if not verify_message(message, public_key):
                raise PermissionError("Sync message signature is invalid.")

            sequence_key = self._incoming_storage_key(message.sender_id)
            with manager.atomic():
                last_sequence = (
                    manager.load(sequence_key)
                    if manager.exists(sequence_key)
                    else 0
                )
                if (
                    isinstance(last_sequence, bool)
                    or not isinstance(last_sequence, int)
                    or message.sequence != last_sequence + 1
                ):
                    raise ValueError(
                        "Sync sequence is replayed or out of order."
                    )

                manager.save(
                    self._data_storage_key(data_key),
                    payload["value"],
                )
                manager.save(sequence_key, message.sequence)

    def create_message(
        self,
        recipient_id: str,
        payload: Mapping[str, Any],
        private_key: Any,
    ) -> SyncMessage:
        """Create and sign the next persistent outbound message for a trusted peer."""
        self._require_initialized()
        self._validate_id(recipient_id, "recipient ID")
        if recipient_id == self._device_id:
            raise ValueError("A device cannot send a sync message to itself.")
        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a mapping.")

        plain_payload = _plain_json(payload)
        if (
            not isinstance(plain_payload, dict)
            or set(plain_payload) != {"key", "value"}
        ):
            raise ValueError("Sync payload must contain exactly 'key' and 'value'.")

        data_key = plain_payload["key"]
        if not isinstance(data_key, str) or not _KEY_PATTERN.fullmatch(data_key):
            raise ValueError("Invalid synchronized data key.")
        if data_key.startswith(_PREFIX):
            raise ValueError("Reserved sync storage keys cannot be synchronized.")

        encoded_value = json.dumps(
            plain_payload["value"],
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        if len(encoded_value.encode("utf-8")) > 65536:
            raise ValueError("Synchronized value exceeds 65536 bytes.")

        with self._lock:
            self._require_initialized()
            manager = self._storage_runtime.storage
            if not manager.exists(self._peer_storage_key(recipient_id)):
                raise PermissionError("Recipient is not a trusted peer.")

            sequence_key = self._outgoing_storage_key(recipient_id)
            with manager.atomic():
                last_sequence = (
                    manager.load(sequence_key)
                    if manager.exists(sequence_key)
                    else 0
                )
                if (
                    isinstance(last_sequence, bool)
                    or not isinstance(last_sequence, int)
                    or last_sequence < 0
                ):
                    raise RuntimeError("Stored outbound sequence is invalid.")

                message = SyncMessage(
                    sender_id=self._device_id,
                    recipient_id=recipient_id,
                    sequence=last_sequence + 1,
                    payload=plain_payload,
                )
                signed = sign_message(message, private_key)
                manager.save(sequence_key, signed.sequence)
                return signed

    def get_synced_value(self, key: str) -> Any:
        """Read a value from the sync-owned data namespace."""
        self._require_initialized()
        if not isinstance(key, str) or not _KEY_PATTERN.fullmatch(key):
            raise ValueError("Invalid synchronized data key.")

        storage_key = self._data_storage_key(key)
        with self._lock:
            self._require_initialized()
            manager = self._storage_runtime.storage
            if not manager.exists(storage_key):
                raise KeyError(key)
            return manager.load(storage_key)

    def _require_initialized(self) -> None:
        if not self._initialized:
            raise RuntimeError("Sync service is not initialized.")

    @staticmethod
    def _validate_id(value: str, label: str) -> None:
        if not isinstance(value, str) or not _ID_PATTERN.fullmatch(value):
            raise ValueError(f"Invalid {label}.")

    @staticmethod
    def _peer_storage_key(peer_id: str) -> str:
        return f"{_PREFIX}peer:{peer_id}"

    @staticmethod
    def _incoming_storage_key(peer_id: str) -> str:
        return f"{_PREFIX}incoming:{peer_id}"

    @staticmethod
    def _outgoing_storage_key(peer_id: str) -> str:
        return f"{_PREFIX}outgoing:{peer_id}"

    @staticmethod
    def _data_storage_key(key: str) -> str:
        return f"{_PREFIX}data:{key}"