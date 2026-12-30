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


def test_failed_attach_does_not_leave_empty_inode_entry() -> None:
    registry = InodeLockRegistry()
    first = FileIdentity(10, 100)
    second = FileIdentity(10, 101)
    registry.attach(first, "connection")

    with pytest.raises(ValueError, match="another file"):
        registry.attach(second, "connection")

    assert registry.snapshot(second) == {}
    registry.attach(second, "different-connection")
    assert registry.snapshot(second) == {}


def test_detaching_one_connection_preserves_other_connection_lock() -> None:
    registry = InodeLockRegistry()
    identity = FileIdentity(10, 100)
    registry.attach(identity, "writer")
    registry.attach(identity, "reader")
    assert registry.acquire(identity, "writer", LockLevel.SHARED)
    assert registry.acquire(identity, "writer", LockLevel.RESERVED)
    assert registry.acquire(identity, "reader", LockLevel.SHARED)

    registry.detach(identity, "reader")

    assert registry.snapshot(identity) == {"writer": LockLevel.RESERVED}
    with pytest.raises(ValueError, match="not attached"):
        registry.detach(identity, "reader")


def test_attach_rejects_empty_connection_identity_without_mutation() -> None:
    registry = InodeLockRegistry()
    identity = FileIdentity(10, 100)
    with pytest.raises(ValueError, match="non-empty string"):
        registry.attach(identity, "")
    assert registry.snapshot(identity) == {}


def test_file_identity_from_descriptor_groups_hard_links(tmp_path) -> None:
    import os

    original = tmp_path / "database.sqlite"
    alias = tmp_path / "database-hardlink.sqlite"
    original.write_bytes(b"db")
    try:
        os.link(original, alias)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"Hard links unavailable: {error}")

    first_fd = os.open(original, os.O_RDONLY)
    second_fd = os.open(alias, os.O_RDONLY)
    try:
        first = FileIdentity.from_descriptor(first_fd)
        second = FileIdentity.from_descriptor(second_fd)
        assert first == second
    finally:
        os.close(second_fd)
        os.close(first_fd)


def test_file_identity_from_descriptor_rejects_non_regular_file(tmp_path) -> None:
    import os

    directory_fd = os.open(tmp_path, os.O_RDONLY)
    try:
        with pytest.raises(ValueError, match="regular file"):
            FileIdentity.from_descriptor(directory_fd)
    finally:
        os.close(directory_fd)


def test_file_identity_from_descriptor_rejects_invalid_fd() -> None:
    with pytest.raises(OSError):
        FileIdentity.from_descriptor(-1)


def test_file_identity_from_descriptor_rejects_non_integer_fd() -> None:
    with pytest.raises(TypeError, match="integer"):
        FileIdentity.from_descriptor("not-a-file-descriptor")  # type: ignore[arg-type]


def test_same_inode_aliases_share_registry_lock_state(tmp_path) -> None:
    import os

    original = tmp_path / "database.sqlite"
    alias = tmp_path / "database-hardlink.sqlite"
    original.write_bytes(b"db")
    try:
        os.link(original, alias)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"Hard links unavailable: {error}")

    first_fd = os.open(original, os.O_RDONLY)
    second_fd = os.open(alias, os.O_RDONLY)
    try:
        first_identity = FileIdentity.from_descriptor(first_fd)
        alias_identity = FileIdentity.from_descriptor(second_fd)
        registry = InodeLockRegistry()
        registry.attach(first_identity, "writer")
        registry.attach(alias_identity, "reader")

        assert registry.acquire(first_identity, "writer", LockLevel.SHARED)
        assert registry.acquire(first_identity, "writer", LockLevel.RESERVED)
        assert registry.acquire(alias_identity, "reader", LockLevel.SHARED)
        assert registry.acquire(first_identity, "writer", LockLevel.PENDING)
        assert registry.snapshot(alias_identity) == {
            "writer": LockLevel.PENDING,
            "reader": LockLevel.SHARED,
        }
    finally:
        os.close(second_fd)
        os.close(first_fd)


def test_descriptor_close_does_not_change_captured_identity(tmp_path) -> None:
    import os

    path = tmp_path / "database.sqlite"
    path.write_bytes(b"db")
    descriptor = os.open(path, os.O_RDONLY)
    identity = FileIdentity.from_descriptor(descriptor)
    os.close(descriptor)

    reopened = os.open(path, os.O_RDONLY)
    try:
        assert identity == FileIdentity.from_descriptor(reopened)
    finally:
        os.close(reopened)
