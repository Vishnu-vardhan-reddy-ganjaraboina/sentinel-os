"""Tests for inode-scoped logical SQLite lock registry research model."""

from __future__ import annotations

import pytest

from scripts.sqlite_inode_registry_model import FileIdentity, InodeLockRegistry
from scripts.sqlite_lock_model import LockLevel


def test_connections_with_same_inode_share_lock_compatibility() -> None:
    registry = InodeLockRegistry()
    identity = FileIdentity(10, 100)
    registry.attach(identity, "writer")
    registry.attach(identity, "reader")
    registry.attach(identity, "new-reader")

    assert registry.acquire(identity, "writer", LockLevel.SHARED)
    assert registry.acquire(identity, "writer", LockLevel.RESERVED)
    assert registry.acquire(identity, "reader", LockLevel.SHARED)
    assert registry.acquire(identity, "writer", LockLevel.PENDING)
    assert registry.acquire(identity, "new-reader", LockLevel.SHARED) is False
    assert registry.snapshot(identity) == {
        "writer": LockLevel.PENDING,
        "reader": LockLevel.SHARED,
    }


def test_distinct_inode_identities_do_not_interfere() -> None:
    registry = InodeLockRegistry()
    first = FileIdentity(10, 100)
    second = FileIdentity(10, 101)
    registry.attach(first, "writer")
    registry.attach(second, "reader")

    assert registry.acquire(first, "writer", LockLevel.SHARED)
    assert registry.acquire(first, "writer", LockLevel.RESERVED)
    assert registry.acquire(first, "writer", LockLevel.PENDING)
    assert registry.acquire(second, "reader", LockLevel.SHARED)


def test_connection_cannot_be_attached_to_two_identities() -> None:
    registry = InodeLockRegistry()
    registry.attach(FileIdentity(10, 100), "connection")
    with pytest.raises(ValueError, match="another file"):
        registry.attach(FileIdentity(10, 101), "connection")


def test_detach_releases_connection_and_reclaims_empty_entry() -> None:
    registry = InodeLockRegistry()
    identity = FileIdentity(10, 100)
    registry.attach(identity, "writer")
    assert registry.acquire(identity, "writer", LockLevel.SHARED)
    assert registry.acquire(identity, "writer", LockLevel.RESERVED)

    registry.detach(identity, "writer")
    assert registry.snapshot(identity) == {}
    with pytest.raises(ValueError, match="not attached"):
        registry.acquire(identity, "writer", LockLevel.SHARED)


@pytest.mark.parametrize(
    ("device", "inode"),
    [(True, 1), (1, True), (-1, 1), (1, 0), ("1", 1), (1, "1")],
)
def test_file_identity_rejects_invalid_values(device: object, inode: object) -> None:
    with pytest.raises(ValueError):
        FileIdentity(device, inode)  # type: ignore[arg-type]
