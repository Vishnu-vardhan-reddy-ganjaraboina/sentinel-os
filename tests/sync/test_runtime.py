"""Tests for persistent trusted peers and replay-protected sync."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sentinel.storage.runtime import StorageRuntimeService
from sentinel.sync.crypto import public_key_bytes, sign_message, verify_message
from sentinel.sync.models import SyncMessage
from sentinel.sync.runtime import SyncRuntimeService


def make_service(database: Path, device_id: str = "device-b") -> tuple[
    StorageRuntimeService,
    SyncRuntimeService,
]:
    storage = StorageRuntimeService(
        backend="sqlite",
        database=database,
    )
    storage.initialize()

    sync = SyncRuntimeService(
        storage=storage,
        device_id=device_id,
    )
    sync.initialize()
    return storage, sync


def make_signed_message(
    private_key: Ed25519PrivateKey,
    *,
    sequence: int = 1,
    payload: dict[str, Any] | None = None,
    sender_id: str = "device-a",
    recipient_id: str = "device-b",
) -> SyncMessage:
    message = SyncMessage(
        sender_id=sender_id,
        recipient_id=recipient_id,
        sequence=sequence,
        payload=payload or {"key": "profile.theme", "value": "dark"},
    )
    return sign_message(message, private_key)


def trust(
    sync: SyncRuntimeService,
    private_key: Ed25519PrivateKey,
    peer_id: str = "device-a",
) -> str:
    public_key = public_key_bytes(private_key.public_key())
    fingerprint = hashlib.sha256(public_key).hexdigest()
    return sync.trust_peer(peer_id, public_key, fingerprint)


def test_sync_requires_initialized_sqlite_storage(tmp_path: Path) -> None:
    storage = StorageRuntimeService(backend="memory")
    sync = SyncRuntimeService(storage=storage, device_id="device-b")

    with pytest.raises(RuntimeError, match="initialized"):
        sync.initialize()


def test_sync_rejects_non_sqlite_storage() -> None:
    storage = StorageRuntimeService(backend="memory")
    storage.initialize()
    sync = SyncRuntimeService(storage=storage, device_id="device-b")

    try:
        with pytest.raises(RuntimeError, match="SQLite"):
            sync.initialize()
    finally:
        storage.shutdown()


def test_peer_trust_requires_matching_fingerprint(tmp_path: Path) -> None:
    storage, sync = make_service(tmp_path / "sync.db")
    private_key = Ed25519PrivateKey.generate()
    public_key = public_key_bytes(private_key.public_key())

    try:
        with pytest.raises(PermissionError, match="fingerprint"):
            sync.trust_peer("device-a", public_key, "0" * 64)

        assert sync.list_trusted_peers() == ()
    finally:
        sync.shutdown()
        storage.shutdown()


def test_peer_trust_persists_across_service_restart(tmp_path: Path) -> None:
    database = tmp_path / "sync.db"
    first_storage, first_sync = make_service(database)
    private_key = Ed25519PrivateKey.generate()

    try:
        fingerprint = trust(first_sync, private_key)
        assert len(fingerprint) == 64
        assert first_sync.list_trusted_peers() == ("device-a",)
    finally:
        first_sync.shutdown()
        first_storage.shutdown()

    second_storage, second_sync = make_service(database)
    try:
        assert second_sync.list_trusted_peers() == ("device-a",)
    finally:
        second_sync.shutdown()
        second_storage.shutdown()


def test_valid_signed_message_is_applied(tmp_path: Path) -> None:
    storage, sync = make_service(tmp_path / "sync.db")
    private_key = Ed25519PrivateKey.generate()

    try:
        trust(sync, private_key)
        message = make_signed_message(private_key)

        sync.apply_message(message)

        assert sync.get_synced_value("profile.theme") == "dark"
        assert storage.storage.load("sync:v1:incoming:device-a") == 1
    finally:
        sync.shutdown()
        storage.shutdown()


def test_untrusted_sender_is_rejected(tmp_path: Path) -> None:
    storage, sync = make_service(tmp_path / "sync.db")
    private_key = Ed25519PrivateKey.generate()

    try:
        message = make_signed_message(private_key)

        with pytest.raises(PermissionError, match="trusted"):
            sync.apply_message(message)

        assert not storage.storage.exists("sync:v1:data:profile.theme")
    finally:
        sync.shutdown()
        storage.shutdown()


def test_invalid_signature_is_rejected(tmp_path: Path) -> None:
    storage, sync = make_service(tmp_path / "sync.db")
    trusted_key = Ed25519PrivateKey.generate()
    attacker_key = Ed25519PrivateKey.generate()

    try:
        trust(sync, trusted_key)
        message = make_signed_message(attacker_key)

        with pytest.raises(PermissionError, match="signature"):
            sync.apply_message(message)

        assert not storage.storage.exists("sync:v1:data:profile.theme")
    finally:
        sync.shutdown()
        storage.shutdown()


@pytest.mark.parametrize("sequence", [1, 3])
def test_replay_and_out_of_order_messages_are_rejected(
    tmp_path: Path,
    sequence: int,
) -> None:
    storage, sync = make_service(tmp_path / "sync.db")
    private_key = Ed25519PrivateKey.generate()

    try:
        trust(sync, private_key)
        sync.apply_message(make_signed_message(private_key, sequence=1))

        with pytest.raises(ValueError, match="replayed or out of order"):
            sync.apply_message(
                make_signed_message(
                    private_key,
                    sequence=sequence,
                    payload={"key": "profile.theme", "value": "light"},
                )
            )

        assert sync.get_synced_value("profile.theme") == "dark"
        assert storage.storage.load("sync:v1:incoming:device-a") == 1
    finally:
        sync.shutdown()
        storage.shutdown()


def test_untrust_and_retrust_do_not_reset_replay_counter(
    tmp_path: Path,
) -> None:
    storage, sync = make_service(tmp_path / "sync.db")
    private_key = Ed25519PrivateKey.generate()

    try:
        trust(sync, private_key)
        sync.apply_message(make_signed_message(private_key, sequence=1))

        sync.untrust_peer("device-a")
        assert sync.list_trusted_peers() == ()
        assert storage.storage.load("sync:v1:incoming:device-a") == 1

        trust(sync, private_key)

        with pytest.raises(ValueError, match="replayed or out of order"):
            sync.apply_message(make_signed_message(private_key, sequence=1))
    finally:
        sync.shutdown()
        storage.shutdown()


def test_failed_sequence_write_rolls_back_data_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage, sync = make_service(tmp_path / "sync.db")
    private_key = Ed25519PrivateKey.generate()

    try:
        trust(sync, private_key)
        manager = storage.storage
        original_save = manager.save

        def failing_save(key: str, value: Any) -> None:
            if key == "sync:v1:incoming:device-a":
                raise RuntimeError("simulated sequence persistence failure")
            original_save(key, value)

        monkeypatch.setattr(manager, "save", failing_save)

        with pytest.raises(RuntimeError, match="simulated sequence"):
            sync.apply_message(make_signed_message(private_key))

        assert not manager.exists("sync:v1:data:profile.theme")
        assert not manager.exists("sync:v1:incoming:device-a")
    finally:
        sync.shutdown()
        storage.shutdown()


def test_wrong_recipient_is_rejected(tmp_path: Path) -> None:
    storage, sync = make_service(tmp_path / "sync.db")
    private_key = Ed25519PrivateKey.generate()

    try:
        trust(sync, private_key)
        message = make_signed_message(
            private_key,
            recipient_id="device-c",
        )

        with pytest.raises(PermissionError, match="another device"):
            sync.apply_message(message)
    finally:
        sync.shutdown()
        storage.shutdown()


def test_operation_waiting_for_lock_rechecks_lifecycle_after_shutdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage, sync = make_service(tmp_path / "sync.db")
    entered = Event()
    resume = Event()
    original_key_builder = sync._data_storage_key

    def pause_before_lock(key: str) -> str:
        entered.set()
        if not resume.wait(timeout=5):
            raise TimeoutError("Test did not release the paused operation.")
        return original_key_builder(key)

    monkeypatch.setattr(sync, "_data_storage_key", pause_before_lock)

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            operation = executor.submit(sync.get_synced_value, "profile.theme")
            assert entered.wait(timeout=5)

            sync.shutdown()
            resume.set()

            with pytest.raises(RuntimeError, match="not initialized"):
                operation.result(timeout=5)
    finally:
        resume.set()
        sync.shutdown()
        storage.shutdown()

def test_outbound_message_requires_trusted_recipient(tmp_path: Path) -> None:
    storage, sync = make_service(tmp_path / "sync.db")
    private_key = Ed25519PrivateKey.generate()

    try:
        with pytest.raises(PermissionError, match="trusted"):
            sync.create_message(
                "device-a",
                {"key": "profile.theme", "value": "dark"},
                private_key,
            )

        assert not storage.storage.exists("sync:v1:outgoing:device-a")
    finally:
        sync.shutdown()
        storage.shutdown()


def test_outbound_message_is_signed_with_expected_envelope(
    tmp_path: Path,
) -> None:
    storage, sync = make_service(tmp_path / "sync.db")
    recipient_key = Ed25519PrivateKey.generate()
    signing_key = Ed25519PrivateKey.generate()

    try:
        trust(sync, recipient_key, peer_id="device-a")

        message = sync.create_message(
            "device-a",
            {"key": "profile.theme", "value": "dark"},
            signing_key,
        )

        assert message.sender_id == "device-b"
        assert message.recipient_id == "device-a"
        assert message.sequence == 1
        assert message.payload == {"key": "profile.theme", "value": "dark"}
        assert verify_message(message, signing_key.public_key())
        assert storage.storage.load("sync:v1:outgoing:device-a") == 1
    finally:
        sync.shutdown()
        storage.shutdown()


def test_outbound_sequence_increments_and_persists_across_restart(
    tmp_path: Path,
) -> None:
    database = tmp_path / "sync.db"
    first_storage, first_sync = make_service(database)
    recipient_key = Ed25519PrivateKey.generate()
    signing_key = Ed25519PrivateKey.generate()

    try:
        trust(first_sync, recipient_key, peer_id="device-a")

        first = first_sync.create_message(
            "device-a",
            {"key": "profile.theme", "value": "dark"},
            signing_key,
        )
        second = first_sync.create_message(
            "device-a",
            {"key": "profile.theme", "value": "light"},
            signing_key,
        )

        assert first.sequence == 1
        assert second.sequence == 2
    finally:
        first_sync.shutdown()
        first_storage.shutdown()

    second_storage, second_sync = make_service(database)
    try:
        third = second_sync.create_message(
            "device-a",
            {"key": "profile.theme", "value": "system"},
            signing_key,
        )

        assert third.sequence == 3
        assert verify_message(third, signing_key.public_key())
        assert second_storage.storage.load("sync:v1:outgoing:device-a") == 3
    finally:
        second_sync.shutdown()
        second_storage.shutdown()


def test_outbound_signing_failure_does_not_consume_sequence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage, sync = make_service(tmp_path / "sync.db")
    recipient_key = Ed25519PrivateKey.generate()
    signing_key = Ed25519PrivateKey.generate()

    try:
        trust(sync, recipient_key, peer_id="device-a")

        def failing_sign_message(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("simulated signing failure")

        monkeypatch.setattr(
            "sentinel.sync.runtime.sign_message",
            failing_sign_message,
        )

        with pytest.raises(RuntimeError, match="simulated signing failure"):
            sync.create_message(
                "device-a",
                {"key": "profile.theme", "value": "dark"},
                signing_key,
            )

        assert not storage.storage.exists("sync:v1:outgoing:device-a")

        monkeypatch.undo()

        message = sync.create_message(
            "device-a",
            {"key": "profile.theme", "value": "dark"},
            signing_key,
        )

        assert message.sequence == 1
        assert verify_message(message, signing_key.public_key())
        assert storage.storage.load("sync:v1:outgoing:device-a") == 1
    finally:
        sync.shutdown()
        storage.shutdown()

