import os
from pathlib import Path

import pytest

from sentinel.memory.encrypted_store import EncryptedStorageBackend
from sentinel.storage.backends.sqlite import SQLiteBackend
from sentinel.storage.exceptions import StorageConnectionError


def test_sqlite_maintenance_identity_is_stable_while_connected(tmp_path: Path) -> None:
    backend = SQLiteBackend(tmp_path / "memory.sqlite3")
    try:
        identity = backend.maintenance_identity()
        with backend.maintenance_guard() as guarded:
            assert guarded == identity
            backend.set("guard-test", "ok")
        assert backend.maintenance_identity() == identity
    finally:
        backend.close()


def test_sqlite_maintenance_guard_rejects_changed_path_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = SQLiteBackend(tmp_path / "memory.sqlite3")
    original = backend._filesystem_identity
    try:
        backend.maintenance_identity()
        monkeypatch.setattr(
            backend, "_filesystem_identity",
            lambda: (original()[0], original()[1] + 1),
        )
        with pytest.raises(StorageConnectionError, match="no longer identifies"):
            with backend.maintenance_guard():
                pass
    finally:
        backend.close()


def test_encrypted_backend_forwards_maintenance_guard(tmp_path: Path) -> None:
    backend = SQLiteBackend(tmp_path / "memory.sqlite3")
    wrapped = EncryptedStorageBackend(backend, EncryptedStorageBackend.generate_key())
    try:
        identity = wrapped.maintenance_identity()
        with wrapped.maintenance_guard() as guarded:
            assert guarded == identity
            wrapped.set("wrapped-test", "ok")
            assert wrapped.get("wrapped-test") == "ok"
    finally:
        wrapped.close()

def test_precreate_closes_descriptor_when_fsync_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened_descriptors: list[int] = []

    def fail_fsync(descriptor: int) -> None:
        opened_descriptors.append(descriptor)
        raise OSError("simulated fsync failure")

    monkeypatch.setattr(
        "sentinel.storage.backends.sqlite.os.fsync",
        fail_fsync,
    )

    with pytest.raises(
        StorageConnectionError,
        match="could not be opened safely",
    ):
        SQLiteBackend(tmp_path / "fsync-failure.sqlite3")

    assert len(opened_descriptors) == 1

    with pytest.raises(OSError):
        os.fstat(opened_descriptors[0])
