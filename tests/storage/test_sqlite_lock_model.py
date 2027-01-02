"""Tests for the process-local SQLite lock compatibility model."""

from __future__ import annotations

import threading

import pytest

from scripts.sqlite_lock_model import (
    LockLevel,
    LockTransitionError,
    ProcessLockModel,
)


def test_shared_readers_are_compatible() -> None:
    locks = ProcessLockModel()
    assert locks.acquire("reader-a", LockLevel.SHARED)
    assert locks.acquire("reader-b", LockLevel.SHARED)
    assert locks.snapshot() == {
        "reader-a": LockLevel.SHARED,
        "reader-b": LockLevel.SHARED,
    }


def test_only_one_reserved_writer_can_coexist_with_readers() -> None:
    locks = ProcessLockModel()
    assert locks.acquire("reader", LockLevel.SHARED)
    assert locks.acquire("writer-a", LockLevel.SHARED)
    assert locks.acquire("writer-a", LockLevel.RESERVED)
    assert locks.acquire("writer-b", LockLevel.SHARED)
    assert locks.acquire("writer-b", LockLevel.RESERVED) is False
    assert locks.check_reserved() is True


def test_pending_blocks_new_readers_but_existing_reader_can_drain() -> None:
    locks = ProcessLockModel()
    assert locks.acquire("writer", LockLevel.SHARED)
    assert locks.acquire("writer", LockLevel.RESERVED)
    assert locks.acquire("reader", LockLevel.SHARED)
    assert locks.acquire("writer", LockLevel.PENDING)
    assert locks.acquire("new-reader", LockLevel.SHARED) is False
    locks.unlock("reader", LockLevel.NONE)
    assert locks.acquire("writer", LockLevel.EXCLUSIVE)


def test_exclusive_waits_for_other_shared_connections() -> None:
    locks = ProcessLockModel()
    assert locks.acquire("writer", LockLevel.SHARED)
    assert locks.acquire("writer", LockLevel.RESERVED)
    assert locks.acquire("reader", LockLevel.SHARED)
    assert locks.acquire("writer", LockLevel.PENDING)
    assert locks.acquire("writer", LockLevel.EXCLUSIVE) is False
    locks.unlock("reader", LockLevel.NONE)
    assert locks.acquire("writer", LockLevel.EXCLUSIVE)


def test_exclusive_blocks_shared_and_reserved_acquisition() -> None:
    locks = ProcessLockModel()
    assert locks.acquire("writer", LockLevel.SHARED)
    assert locks.acquire("writer", LockLevel.RESERVED)
    assert locks.acquire("writer", LockLevel.PENDING)
    assert locks.acquire("writer", LockLevel.EXCLUSIVE)
    assert locks.acquire("reader", LockLevel.SHARED) is False
    assert locks.acquire("other", LockLevel.SHARED) is False


def test_unlock_downgrades_and_close_releases_all_levels() -> None:
    locks = ProcessLockModel()
    assert locks.acquire("writer", LockLevel.SHARED)
    assert locks.acquire("writer", LockLevel.RESERVED)
    locks.unlock("writer", LockLevel.SHARED)
    assert locks.level("writer") == LockLevel.SHARED
    assert locks.acquire("other", LockLevel.SHARED)
    locks.close("writer")
    assert locks.level("writer") == LockLevel.NONE
    assert locks.snapshot() == {"other": LockLevel.SHARED}


def test_invalid_transition_is_rejected() -> None:
    locks = ProcessLockModel()
    with pytest.raises(LockTransitionError):
        locks.acquire("writer", LockLevel.RESERVED)
    assert locks.acquire("writer", LockLevel.SHARED)
    with pytest.raises(LockTransitionError):
        locks.acquire("writer", LockLevel.NONE)
    with pytest.raises(LockTransitionError):
        locks.unlock("writer", LockLevel.RESERVED)


def test_lock_model_rejects_raw_integer_levels() -> None:
    locks = ProcessLockModel()
    with pytest.raises(LockTransitionError, match="held lock level"):
        locks.acquire("reader", 1)  # type: ignore[arg-type]
    with pytest.raises(LockTransitionError, match="NONE or SHARED"):
        locks.unlock("reader", 0)  # type: ignore[arg-type]
    assert locks.snapshot() == {}


def test_lock_model_rejects_invalid_connection_identities() -> None:
    locks = ProcessLockModel()
    with pytest.raises(ValueError, match="non-empty string"):
        locks.acquire("", LockLevel.SHARED)
    with pytest.raises(ValueError, match="non-empty string"):
        locks.unlock("", LockLevel.NONE)
    assert locks.snapshot() == {}


def test_concurrent_shared_acquisitions_are_serialized() -> None:
    locks = ProcessLockModel()
    barrier = threading.Barrier(9)
    results: list[bool] = []
    result_lock = threading.Lock()

    def acquire_reader(index: int) -> None:
        barrier.wait()
        result = locks.acquire(f"reader-{index}", LockLevel.SHARED)
        with result_lock:
            results.append(result)

    workers = [
        threading.Thread(target=acquire_reader, args=(index,))
        for index in range(8)
    ]
    for worker in workers:
        worker.start()
    barrier.wait()
    for worker in workers:
        worker.join(timeout=5)
        assert not worker.is_alive()

    assert len(results) == 8
    assert all(results)
    assert len(locks.snapshot()) == 8


def test_second_writer_cannot_enter_pending_while_first_is_reserved() -> None:
    locks = ProcessLockModel()
    assert locks.acquire("writer-a", LockLevel.SHARED)
    assert locks.acquire("writer-a", LockLevel.RESERVED)
    assert locks.acquire("writer-b", LockLevel.SHARED)
    assert locks.acquire("writer-b", LockLevel.PENDING) is False
    # A failed upgrade must leave the connection at its prior held level.
    assert locks.level("writer-b") == LockLevel.SHARED


def test_reserved_check_reports_any_connection_holding_reserved_or_higher() -> None:
    locks = ProcessLockModel()
    assert locks.acquire("writer", LockLevel.SHARED)
    assert locks.acquire("writer", LockLevel.RESERVED)
    assert locks.check_reserved() is True


def test_exclusive_cannot_be_acquired_without_pending() -> None:
    locks = ProcessLockModel()
    assert locks.acquire("writer", LockLevel.SHARED)
    assert locks.acquire("writer", LockLevel.RESERVED)
    with pytest.raises(LockTransitionError, match="PENDING"):
        locks.acquire("writer", LockLevel.EXCLUSIVE)


def test_pending_connection_cannot_be_downgraded_to_shared_then_reenter() -> None:
    locks = ProcessLockModel()
    assert locks.acquire("writer", LockLevel.SHARED)
    assert locks.acquire("writer", LockLevel.RESERVED)
    assert locks.acquire("writer", LockLevel.PENDING)
    locks.unlock("writer", LockLevel.SHARED)
    assert locks.level("writer") == LockLevel.SHARED
    assert locks.acquire("reader", LockLevel.SHARED)
    assert locks.check_reserved() is False


def test_connection_close_releases_pending_state_and_admits_reader() -> None:
    locks = ProcessLockModel()
    assert locks.acquire("writer", LockLevel.SHARED)
    assert locks.acquire("writer", LockLevel.RESERVED)
    assert locks.acquire("writer", LockLevel.PENDING)
    assert locks.acquire("reader", LockLevel.SHARED) is False
    locks.close("writer")
    assert locks.acquire("reader", LockLevel.SHARED)


def test_failed_pending_and_exclusive_attempts_preserve_existing_state() -> None:
    locks = ProcessLockModel()
    assert locks.acquire("writer", LockLevel.SHARED)
    assert locks.acquire("writer", LockLevel.RESERVED)
    assert locks.acquire("reader", LockLevel.SHARED)
    assert locks.acquire("writer", LockLevel.PENDING)
    assert locks.acquire("writer", LockLevel.EXCLUSIVE) is False
    assert locks.level("writer") == LockLevel.PENDING
    assert locks.level("reader") == LockLevel.SHARED


def test_exclusive_downgrade_releases_writer_reservation() -> None:
    locks = ProcessLockModel()
    assert locks.acquire("writer", LockLevel.SHARED)
    assert locks.acquire("writer", LockLevel.RESERVED)
    assert locks.acquire("writer", LockLevel.PENDING)
    assert locks.acquire("writer", LockLevel.EXCLUSIVE)
    assert locks.check_reserved() is True
    locks.unlock("writer", LockLevel.SHARED)
    assert locks.level("writer") == LockLevel.SHARED
    assert locks.check_reserved() is False
    assert locks.acquire("reader", LockLevel.SHARED)


def test_reacquiring_current_lock_level_is_idempotent() -> None:
    locks = ProcessLockModel()
    assert locks.acquire("reader", LockLevel.SHARED)
    assert locks.acquire("reader", LockLevel.SHARED)
    assert locks.acquire("writer", LockLevel.SHARED)
    assert locks.acquire("writer", LockLevel.RESERVED)
    assert locks.acquire("writer", LockLevel.RESERVED)
