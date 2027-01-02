"""Tests for inode-scoped logical SQLite lock registry research model."""

from __future__ import annotations

import os
import threading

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


def test_file_identity_from_descriptor_rejects_non_regular_file() -> None:
    read_fd, write_fd = os.pipe()
    try:
        with pytest.raises(ValueError, match="regular file"):
            FileIdentity.from_descriptor(read_fd)
    finally:
        os.close(write_fd)
        os.close(read_fd)


def test_file_identity_from_descriptor_rejects_invalid_fd() -> None:
    with pytest.raises(OSError):
        FileIdentity.from_descriptor(-1)


def test_file_identity_from_descriptor_rejects_non_integer_fd() -> None:
    with pytest.raises(TypeError, match="integer"):
        FileIdentity.from_descriptor("not-a-file-descriptor")  # type: ignore[arg-type]


def test_same_inode_aliases_share_registry_lock_state(tmp_path) -> None:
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


def test_concurrent_registry_attach_and_detach_preserves_consistency() -> None:
    from concurrent.futures import ThreadPoolExecutor

    registry = InodeLockRegistry()
    identity = FileIdentity(10, 500)

    def attach_and_detach(index: int) -> None:
        connection = f"connection-{index}"
        registry.attach(identity, connection)
        assert registry.acquire(identity, connection, LockLevel.SHARED)
        registry.detach(identity, connection)

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(attach_and_detach, range(100)))

    assert registry.snapshot(identity) == {}


def test_concurrent_connections_share_inode_lock_exclusion() -> None:
    from concurrent.futures import ThreadPoolExecutor

    registry = InodeLockRegistry()
    identity = FileIdentity(10, 501)
    names = [f"writer-{index}" for index in range(16)]
    for name in names:
        registry.attach(identity, name)

    def acquire_reserved(name: str) -> bool:
        assert registry.acquire(identity, name, LockLevel.SHARED)
        return registry.acquire(identity, name, LockLevel.RESERVED)

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(acquire_reserved, names))

    assert sum(results) == 1
    snapshot = registry.snapshot(identity)
    assert sum(level >= LockLevel.RESERVED for level in snapshot.values()) == 1


def test_same_inode_second_writer_cannot_reserve_or_enter_pending() -> None:
    registry = InodeLockRegistry()
    identity = FileIdentity(10, 700)
    registry.attach(identity, "writer-a")
    registry.attach(identity, "writer-b")

    assert registry.acquire(identity, "writer-a", LockLevel.SHARED)
    assert registry.acquire(identity, "writer-a", LockLevel.RESERVED)
    assert registry.acquire(identity, "writer-b", LockLevel.SHARED)

    assert registry.acquire(identity, "writer-b", LockLevel.RESERVED) is False
    assert registry.acquire(identity, "writer-b", LockLevel.PENDING) is False
    assert registry.snapshot(identity) == {
        "writer-a": LockLevel.RESERVED,
        "writer-b": LockLevel.SHARED,
    }


def test_detach_reserved_writer_does_not_release_other_reader() -> None:
    registry = InodeLockRegistry()
    identity = FileIdentity(10, 701)
    registry.attach(identity, "writer")
    registry.attach(identity, "reader")

    assert registry.acquire(identity, "writer", LockLevel.SHARED)
    assert registry.acquire(identity, "writer", LockLevel.RESERVED)
    assert registry.acquire(identity, "reader", LockLevel.SHARED)

    registry.detach(identity, "writer")

    assert registry.snapshot(identity) == {"reader": LockLevel.SHARED}
    assert registry.acquire(identity, "reader", LockLevel.RESERVED)


def test_descriptor_attachment_retains_inode_until_final_detach(tmp_path) -> None:
    path = tmp_path / "retained.sqlite"
    path.write_bytes(b"db")
    descriptor = os.open(path, os.O_RDONLY)
    registry = InodeLockRegistry()
    try:
        identity = registry.attach_descriptor(descriptor, "first")
        registry.attach_descriptor(descriptor, "second")
        if os.name == "nt":
            # Windows prevents unlinking while the retained duplicate is open.
            with pytest.raises(PermissionError):
                os.unlink(path)
        else:
            os.unlink(path)

        # The retained duplicate remains owned until the final detach.
        os.close(descriptor)
        descriptor = -1
        assert registry.snapshot(identity) == {}
        registry.detach(identity, "first")
        registry.detach(identity, "second")
        assert registry.snapshot(identity) == {}
        if os.name == "nt":
            os.unlink(path)
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def test_descriptor_attachment_rejects_duplicate_connection_without_leak(
    tmp_path,
) -> None:
    path = tmp_path / "duplicate-attach.sqlite"
    path.write_bytes(b"db")
    descriptor = os.open(path, os.O_RDONLY)
    registry = InodeLockRegistry()
    try:
        identity = registry.attach_descriptor(descriptor, "connection")
        with pytest.raises(ValueError, match="already attached"):
            registry.attach_descriptor(descriptor, "connection")
        assert registry.snapshot(identity) == {}
        registry.detach(identity, "connection")
    finally:
        os.close(descriptor)


def test_descriptor_attachment_rejects_non_regular_file_without_leak() -> None:
    read_fd, write_fd = os.pipe()
    registry = InodeLockRegistry()
    try:
        with pytest.raises(ValueError, match="regular file"):
            registry.attach_descriptor(read_fd, "pipe")
        assert registry._entries == {}
    finally:
        os.close(read_fd)
        os.close(write_fd)


@pytest.mark.skipif(
    os.name == "nt", reason="Windows does not allow unlinking an open file"
)
def test_descriptor_attachment_pins_inode_after_unlink_until_detach(tmp_path) -> None:
    path = tmp_path / "pinned.sqlite"
    path.write_bytes(b"db")
    descriptor = os.open(path, os.O_RDONLY)
    registry = InodeLockRegistry()
    identity = registry.attach_descriptor(descriptor, "connection")
    retained = registry._entries[identity].retained_descriptor
    assert retained is not None
    os.unlink(path)
    os.close(descriptor)

    try:
        assert FileIdentity.from_descriptor(retained) == identity
    finally:
        registry.detach(identity, "connection")
        with pytest.raises(OSError):
            os.fstat(retained)


def test_descriptor_attachment_rejects_empty_connection_before_duplication(
    tmp_path,
) -> None:
    path = tmp_path / "empty-connection.sqlite"
    path.write_bytes(b"db")
    descriptor = os.open(path, os.O_RDONLY)
    registry = InodeLockRegistry()
    try:
        with pytest.raises(ValueError, match="non-empty string"):
            registry.attach_descriptor(descriptor, "")
        assert registry._entries == {}
    finally:
        os.close(descriptor)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
def test_registry_rejects_reuse_in_child_even_if_mutex_was_locked_at_fork() -> None:
    registry = InodeLockRegistry()
    identity = FileIdentity(10, 900)
    registry.attach(identity, "parent-connection")
    read_fd, write_fd = os.pipe()

    # Simulate fork while another thread owns the registry mutex. The child
    # inherits a permanently locked mutex, so PID validation must happen first.
    registry._mutex.acquire()
    try:
        child = os.fork()
    finally:
        registry._mutex.release()

    if child == 0:
        try:
            os.close(read_fd)
            try:
                registry.snapshot(identity)
            except RuntimeError as error:
                os.write(write_fd, str(error).encode("utf-8"))
            else:
                os.write(write_fd, b"registry unexpectedly usable")
        finally:
            os.close(write_fd)
            os._exit(0)
    os.close(write_fd)
    try:
        message = os.read(read_fd, 4096).decode("utf-8")
        _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        assert "cannot be reused after fork" in message
        assert registry.snapshot(identity) == {}
    finally:
        os.close(read_fd)
        registry.detach(identity, "parent-connection")


def test_final_detach_close_failure_preserves_connection_for_retry(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "close-retry.sqlite"
    path.write_bytes(b"db")
    descriptor = os.open(path, os.O_RDONLY)
    registry = InodeLockRegistry()
    identity = registry.attach_descriptor(descriptor, "connection")
    retained = registry._entries[identity].retained_descriptor
    assert retained is not None
    real_close = os.close
    calls = 0

    def fail_once(fd: int) -> None:
        nonlocal calls
        if fd == retained and calls == 0:
            calls += 1
            raise OSError("simulated close failure")
        real_close(fd)

    monkeypatch.setattr(os, "close", fail_once)
    try:
        with pytest.raises(OSError, match="simulated close failure"):
            registry.detach(identity, "connection")
        assert registry.snapshot(identity) == {}
        assert registry._entries[identity].connections == {"connection"}
        assert registry._entries[identity].retained_descriptor == retained

        registry.detach(identity, "connection")
        assert identity not in registry._entries
        with pytest.raises(OSError):
            os.fstat(retained)
    finally:
        monkeypatch.setattr(os, "close", real_close)
        real_close(descriptor)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
def test_registry_rejects_use_after_fork_and_closes_child_duplicate(tmp_path) -> None:
    path = tmp_path / "fork-registry.sqlite"
    path.write_bytes(b"db")
    descriptor = os.open(path, os.O_RDONLY)
    registry = InodeLockRegistry()
    identity = registry.attach_descriptor(descriptor, "parent-connection")
    retained = registry._entries[identity].retained_descriptor
    assert retained is not None
    read_fd, write_fd = os.pipe()
    try:
        child = os.fork()
        if child == 0:
            try:
                os.close(read_fd)
                rejected = False
                try:
                    registry.snapshot(identity)
                except RuntimeError:
                    rejected = True
                closed = False
                try:
                    os.fstat(retained)
                except OSError:
                    closed = True
                os.write(write_fd, b"1" if rejected and closed else b"0")
            finally:
                os.close(write_fd)
                os._exit(0)
        os.close(write_fd)
        write_fd = -1
        result = os.read(read_fd, 1)
        _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        assert result == b"1"
        assert FileIdentity.from_descriptor(retained) == identity
    finally:
        os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)
        registry.detach(identity, "parent-connection")
        os.close(descriptor)


def test_detach_close_failure_preserves_registry_ownership(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "close-failure.sqlite"
    path.write_bytes(b"db")
    descriptor = os.open(path, os.O_RDONLY)
    registry = InodeLockRegistry()
    identity = registry.attach_descriptor(descriptor, "connection")
    retained = registry._entries[identity].retained_descriptor
    assert retained is not None
    real_close = os.close

    def fail_retained_close(fd: int) -> None:
        if fd == retained:
            raise OSError("simulated close failure")
        real_close(fd)

    monkeypatch.setattr(os, "close", fail_retained_close)
    try:
        with pytest.raises(OSError, match="simulated close failure"):
            registry.detach(identity, "connection")
        assert registry.snapshot(identity) == {}
        assert registry._entries[identity].connections == {"connection"}
        assert registry._entries[identity].retained_descriptor == retained
    finally:
        monkeypatch.setattr(os, "close", real_close)
        registry.detach(identity, "connection")
        os.close(descriptor)


def test_registry_close_releases_descriptors_and_rejects_new_operations(
    tmp_path,
) -> None:
    path = tmp_path / "registry-shutdown.sqlite"
    path.write_bytes(b"db")
    descriptor = os.open(path, os.O_RDONLY)
    registry = InodeLockRegistry()
    identity = registry.attach_descriptor(descriptor, "connection")
    retained = registry._entries[identity].retained_descriptor
    assert retained is not None

    registry.close()
    with pytest.raises(OSError):
        os.fstat(retained)
    assert registry._entries == {}
    with pytest.raises(RuntimeError, match="shutting down or closed"):
        registry.attach(identity, "new-connection")

    registry.close()  # shutdown is idempotent
    os.close(descriptor)


def test_registry_close_continues_after_error_and_can_be_retried(
    tmp_path, monkeypatch
) -> None:
    first_path = tmp_path / "registry-shutdown-first.sqlite"
    second_path = tmp_path / "registry-shutdown-second.sqlite"
    first_path.write_bytes(b"one")
    second_path.write_bytes(b"two")
    first_fd = os.open(first_path, os.O_RDONLY)
    second_fd = os.open(second_path, os.O_RDONLY)
    registry = InodeLockRegistry()
    first_identity = registry.attach_descriptor(first_fd, "first")
    second_identity = registry.attach_descriptor(second_fd, "second")
    first_retained = registry._entries[first_identity].retained_descriptor
    second_retained = registry._entries[second_identity].retained_descriptor
    assert first_retained is not None and second_retained is not None
    real_close = os.close
    failed = False

    def fail_one_retained_close(fd: int) -> None:
        nonlocal failed
        if fd == first_retained and not failed:
            failed = True
            raise OSError("simulated shutdown close failure")
        real_close(fd)

    monkeypatch.setattr(os, "close", fail_one_retained_close)
    try:
        with pytest.raises(OSError, match="simulated shutdown close failure"):
            registry.close()
        # The other descriptor was still closed despite the first failure.
        with pytest.raises(OSError):
            os.fstat(second_retained)
        assert registry._entries[first_identity].retained_descriptor == first_retained
        assert registry._entries[second_identity].retained_descriptor is None
        with pytest.raises(RuntimeError, match="shutting down or closed"):
            registry.snapshot(first_identity)

        registry.close()
        assert registry._entries == {}
        with pytest.raises(OSError):
            os.fstat(first_retained)
    finally:
        monkeypatch.setattr(os, "close", real_close)
        os.close(first_fd)
        os.close(second_fd)


def test_concurrent_registry_close_is_idempotent(tmp_path) -> None:
    registry = InodeLockRegistry()
    descriptors: list[int] = []
    for index in range(8):
        path = tmp_path / f"concurrent-close-{index}.sqlite"
        path.write_bytes(b"db")
        descriptor = os.open(path, os.O_RDONLY)
        descriptors.append(descriptor)
        registry.attach_descriptor(descriptor, f"connection-{index}")

    barrier = threading.Barrier(9)
    errors: list[BaseException] = []

    def close_registry() -> None:
        try:
            barrier.wait()
            registry.close()
        except BaseException as error:
            errors.append(error)

    workers = [threading.Thread(target=close_registry) for _ in range(8)]
    try:
        for worker in workers:
            worker.start()
        barrier.wait()
        for worker in workers:
            worker.join(timeout=5)
        assert all(not worker.is_alive() for worker in workers)
        assert errors == []
        assert registry._entries == {}
        registry.close()
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


def test_attach_racing_with_close_never_leaves_live_registry_entry() -> None:
    registry = InodeLockRegistry()
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def attach() -> None:
        barrier.wait()
        try:
            registry.attach(FileIdentity(10, 777), "racing-connection")
        except RuntimeError as error:
            outcomes.append(str(error))
        else:
            outcomes.append("attached")

    worker = threading.Thread(target=attach)
    worker.start()
    barrier.wait()
    registry.close()
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert len(outcomes) == 1
    assert outcomes[0] == "attached" or "shutting down or closed" in outcomes[0]
    assert registry._entries == {}


def test_detach_racing_with_close_preserves_descriptor_ownership(tmp_path) -> None:
    path = tmp_path / "detach-close-race.sqlite"
    path.write_bytes(b"db")
    descriptor = os.open(path, os.O_RDONLY)
    registry = InodeLockRegistry()
    identity = registry.attach_descriptor(descriptor, "racing-connection")
    retained = registry._entries[identity].retained_descriptor
    assert retained is not None
    barrier = threading.Barrier(3)
    outcomes: list[str] = []

    def detach() -> None:
        barrier.wait()
        try:
            registry.detach(identity, "racing-connection")
        except RuntimeError as error:
            outcomes.append(f"rejected: {error}")
        else:
            outcomes.append("detached")

    def close() -> None:
        barrier.wait()
        try:
            registry.close()
        except BaseException as error:
            outcomes.append(f"close error: {error}")
        else:
            outcomes.append("closed")

    detach_worker = threading.Thread(target=detach)
    close_worker = threading.Thread(target=close)
    try:
        detach_worker.start()
        close_worker.start()
        barrier.wait()
        detach_worker.join(timeout=5)
        close_worker.join(timeout=5)

        assert not detach_worker.is_alive()
        assert not close_worker.is_alive()
        assert len(outcomes) == 2
        assert "closed" in outcomes
        assert any(
            outcome == "detached" or outcome.startswith("rejected:")
            for outcome in outcomes
        )
        assert registry._entries == {}
        with pytest.raises(OSError):
            os.fstat(retained)
    finally:
        os.close(descriptor)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
def test_fork_child_shutdown_does_not_close_parent_descriptor(tmp_path) -> None:
    path = tmp_path / "fork-child-close.sqlite"
    path.write_bytes(b"db")
    descriptor = os.open(path, os.O_RDONLY)
    registry = InodeLockRegistry()
    identity = registry.attach_descriptor(descriptor, "parent-connection")
    retained = registry._entries[identity].retained_descriptor
    assert retained is not None
    read_fd, write_fd = os.pipe()
    try:
        child = os.fork()
        if child == 0:
            try:
                os.close(read_fd)
                child_closed = False
                try:
                    os.fstat(retained)
                except OSError:
                    child_closed = True
                rejected = False
                try:
                    registry.close()
                except RuntimeError:
                    rejected = True
                os.write(write_fd, b"1" if child_closed and rejected else b"0")
            finally:
                os.close(write_fd)
                os._exit(0)
        os.close(write_fd)
        write_fd = -1
        result = os.read(read_fd, 1)
        _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        assert result == b"1"
        assert FileIdentity.from_descriptor(retained) == identity
        registry.detach(identity, "parent-connection")
    finally:
        os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)
        os.close(descriptor)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
def test_fork_child_cleanup_handles_multiple_retained_descriptors(tmp_path) -> None:
    registry = InodeLockRegistry()
    descriptors: list[int] = []
    retained: list[int] = []
    identities: list[FileIdentity] = []
    for index in range(4):
        path = tmp_path / f"fork-many-{index}.sqlite"
        path.write_bytes(b"db")
        descriptor = os.open(path, os.O_RDONLY)
        descriptors.append(descriptor)
        identity = registry.attach_descriptor(descriptor, f"connection-{index}")
        identities.append(identity)
        child_descriptor = registry._entries[identity].retained_descriptor
        assert child_descriptor is not None
        retained.append(child_descriptor)

    read_fd, write_fd = os.pipe()
    try:
        child = os.fork()
        if child == 0:
            try:
                os.close(read_fd)
                closed = True
                for fd in retained:
                    try:
                        os.fstat(fd)
                    except OSError:
                        continue
                    closed = False
                os.write(write_fd, b"1" if closed else b"0")
            finally:
                os.close(write_fd)
                os._exit(0)
        os.close(write_fd)
        write_fd = -1
        result = os.read(read_fd, 1)
        _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        assert result == b"1"
        for fd, identity in zip(retained, identities, strict=True):
            assert FileIdentity.from_descriptor(fd) == identity
    finally:
        os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)
        for identity in identities:
            registry.detach(identity, f"connection-{identities.index(identity)}")
        for descriptor in descriptors:
            os.close(descriptor)


def test_registry_close_retries_multiple_descriptor_failures(
    tmp_path, monkeypatch
) -> None:
    registry = InodeLockRegistry()
    caller_descriptors: list[int] = []
    retained_descriptors: list[int] = []
    identities: list[FileIdentity] = []
    for index in range(3):
        path = tmp_path / f"shutdown-multiple-errors-{index}.sqlite"
        path.write_bytes(b"db")
        descriptor = os.open(path, os.O_RDONLY)
        caller_descriptors.append(descriptor)
        identity = registry.attach_descriptor(descriptor, f"connection-{index}")
        identities.append(identity)
        retained = registry._entries[identity].retained_descriptor
        assert retained is not None
        retained_descriptors.append(retained)

    real_close = os.close
    failed_descriptors = set(retained_descriptors[:2])
    pending_failures = set(failed_descriptors)

    def fail_first_attempts(fd: int) -> None:
        if fd in pending_failures:
            pending_failures.remove(fd)
            raise OSError(f"simulated close failure for {fd}")
        real_close(fd)

    monkeypatch.setattr(os, "close", fail_first_attempts)
    try:
        with pytest.raises(OSError, match="simulated close failure"):
            registry.close()
        assert len(registry._entries) == 3
        # All descriptors that did not fail were closed during the same pass.
        for identity, retained in zip(
            identities, retained_descriptors, strict=True
        ):
            entry = registry._entries[identity]
            if retained in failed_descriptors:
                assert entry.retained_descriptor == retained
            else:
                assert entry.retained_descriptor is None

        registry.close()
        assert registry._entries == {}
        for retained in retained_descriptors:
            with pytest.raises(OSError):
                os.fstat(retained)
    finally:
        monkeypatch.setattr(os, "close", real_close)
        for descriptor in caller_descriptors:
            real_close(descriptor)
