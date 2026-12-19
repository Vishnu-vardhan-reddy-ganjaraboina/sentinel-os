from __future__ import annotations

import sqlite3

import pytest

from sentinel.storage.backends.in_memory import MemoryBackend
from sentinel.storage.backends.sqlite import SQLiteBackend
from sentinel.storage.exceptions import (
    StorageConnectionError,
    StorageKeyNotFoundError,
    StorageWriteError,
)


class _ConnectionProxy:
    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        fail_commit: bool = False,
        fail_rollback: bool = False,
        fail_rollback_to_savepoint: bool = False,
        fail_release_savepoint: bool = False,
        fail_savepoint: bool = False,
        fail_next_insert: bool = False,
    ) -> None:
        self._connection = connection
        self._fail_commit = fail_commit
        self._fail_rollback = fail_rollback
        self._fail_rollback_to_savepoint = fail_rollback_to_savepoint
        self._fail_release_savepoint = fail_release_savepoint
        self._fail_savepoint = fail_savepoint
        self._fail_next_insert = fail_next_insert

    def commit(self) -> None:
        if self._fail_commit:
            raise sqlite3.OperationalError(
                "simulated commit failure"
            )

        self._connection.commit()

    def rollback(self) -> None:
        if self._fail_rollback:
            raise sqlite3.OperationalError(
                "simulated rollback failure"
            )

        self._connection.rollback()

    def execute(
        self,
        sql: str,
        parameters: tuple[object, ...] = (),
    ) -> sqlite3.Cursor:
        normalized = sql.strip().upper()

        if self._fail_savepoint and normalized.startswith("SAVEPOINT"):
            raise sqlite3.OperationalError(
                "simulated savepoint creation failure"
            )

        if self._fail_next_insert and normalized.startswith("INSERT INTO STORAGE"):
            self._fail_next_insert = False
            raise sqlite3.IntegrityError(
                "simulated statement-level constraint failure"
            )

        if (
            self._fail_rollback_to_savepoint
            and normalized.startswith("ROLLBACK TO SAVEPOINT")
        ):
            raise sqlite3.OperationalError(
                "simulated rollback-to-savepoint failure"
            )

        if (
            self._fail_release_savepoint
            and normalized.startswith("RELEASE SAVEPOINT")
        ):
            raise sqlite3.OperationalError(
                "simulated release-savepoint failure"
            )

        return self._connection.execute(sql, parameters)

    def __getattr__(self, name: str):
        return getattr(self._connection, name)

def test_memory_atomic_commit() -> None:
    backend = MemoryBackend()

    backend.set("old", "value")

    with backend.atomic():
        backend.delete("old")
        backend.set("new", "value")

    assert not backend.exists("old")
    assert backend.get("new") == "value"


def test_memory_atomic_rollback() -> None:
    backend = MemoryBackend()

    backend.set("old", "value")

    with pytest.raises(RuntimeError, match="failure"):
        with backend.atomic():
            backend.delete("old")
            backend.set("new", "value")
            raise RuntimeError("failure")

    assert backend.get("old") == "value"
    assert not backend.exists("new")


def test_memory_nested_atomic() -> None:
    backend = MemoryBackend()

    with backend.atomic():
        backend.set("one", 1)

        with backend.atomic():
            backend.set("two", 2)

    assert backend.get("one") == 1
    assert backend.get("two") == 2


def test_sqlite_atomic_commit(tmp_path) -> None:
    backend = SQLiteBackend(tmp_path / "storage.db")

    backend.set("old", "value")

    with backend.atomic():
        backend.delete("old")
        backend.set("new", "value")

    assert not backend.exists("old")
    assert backend.get("new") == "value"

    backend.close()


def test_sqlite_atomic_rollback(tmp_path) -> None:
    backend = SQLiteBackend(tmp_path / "storage.db")

    backend.set("old", "value")

    with pytest.raises(RuntimeError, match="failure"):
        with backend.atomic():
            backend.delete("old")
            backend.set("new", "value")
            raise RuntimeError("failure")

    assert backend.get("old") == "value"
    assert not backend.exists("new")

    backend.close()


def test_sqlite_nested_atomic(tmp_path) -> None:
    backend = SQLiteBackend(tmp_path / "storage.db")

    with backend.atomic():
        backend.set("one", 1)

        with backend.atomic():
            backend.set("two", 2)

    assert backend.get("one") == 1
    assert backend.get("two") == 2

    backend.close()


def test_memory_nested_atomic_rollback_isolated() -> None:
    backend = MemoryBackend()

    with backend.atomic():
        backend.set("outer", "saved")

        with pytest.raises(ValueError, match="inner failure"):
            with backend.atomic():
                backend.set("inner", "discarded")
                raise ValueError("inner failure")

        backend.set("after_inner", "saved")

    assert backend.get("outer") == "saved"
    assert not backend.exists("inner")
    assert backend.get("after_inner") == "saved"


def test_sqlite_nested_atomic_rollback_isolated(tmp_path) -> None:
    backend = SQLiteBackend(tmp_path / "nested_rollback.db")

    try:
        with backend.atomic():
            backend.set("outer", "saved")

            with pytest.raises(ValueError, match="inner failure"):
                with backend.atomic():
                    backend.set("inner", "discarded")
                    raise ValueError("inner failure")

            backend.set("after_inner", "saved")

        assert backend.get("outer") == "saved"
        assert not backend.exists("inner")
        assert backend.get("after_inner") == "saved"
    finally:
        backend.close()


def test_sqlite_atomic_commit_failure_rolls_back(tmp_path) -> None:
    backend = SQLiteBackend(tmp_path / "storage.db")

    backend.set("stable", "before")

    connection = backend._connection

    backend._connection = _ConnectionProxy(
        connection,
        fail_commit=True,
    )

    with pytest.raises(
        StorageWriteError,
        match="Failed to commit transaction",
    ):
        with backend.atomic():
            backend.set("stable", "after")

    backend._connection = connection

    assert backend.get("stable") == "before"

    backend.close()


def test_sqlite_atomic_commit_and_rollback_failure_preserves_rollback_error(
    tmp_path,
) -> None:
    backend = SQLiteBackend(tmp_path / "storage.db")

    connection = backend._connection

    backend._connection = _ConnectionProxy(
        connection,
        fail_commit=True,
        fail_rollback=True,
    )

    with pytest.raises(
        sqlite3.OperationalError,
        match="simulated rollback failure",
    ):
        with backend.atomic():
            backend.set("key", "value")

    backend._connection = connection

    backend.close()

def test_sqlite_nested_rollback_failure_marks_outer_rollback_only(
    tmp_path,
) -> None:
    backend = SQLiteBackend(tmp_path / "nested_rollback_failure.db")
    connection = backend._connection
    assert connection is not None

    backend._connection = _ConnectionProxy(
        connection,
        fail_rollback_to_savepoint=True,
    )

    with pytest.raises(
        StorageWriteError,
        match="rolled back because a nested savepoint operation failed",
    ):
        with backend.atomic():
            backend.set("outer", "discarded")

            with pytest.raises(ValueError, match="inner failure"):
                with backend.atomic():
                    backend.set("inner", "discarded")
                    raise ValueError("inner failure")

            with pytest.raises(StorageWriteError, match="rollback-only"):
                backend.set("blocked", "not-written")

    backend._connection = connection

    assert not backend.exists("outer")
    assert not backend.exists("inner")
    assert not backend.exists("blocked")

    backend.close()


def test_sqlite_nested_release_failure_marks_outer_rollback_only(
    tmp_path,
) -> None:
    backend = SQLiteBackend(tmp_path / "nested_release_failure.db")
    connection = backend._connection
    assert connection is not None

    backend._connection = _ConnectionProxy(
        connection,
        fail_release_savepoint=True,
    )

    with pytest.raises(
        StorageWriteError,
        match="rolled back because a nested savepoint operation failed",
    ):
        with backend.atomic():
            backend.set("outer", "discarded")

            with pytest.raises(
                StorageWriteError,
                match="Failed to release nested transaction savepoint",
            ):
                with backend.atomic():
                    backend.set("inner", "discarded")

    backend._connection = connection

    assert not backend.exists("outer")
    assert not backend.exists("inner")

    backend.close()


def test_sqlite_nested_exception_release_failure_marks_outer_rollback_only(
    tmp_path,
) -> None:
    backend = SQLiteBackend(
        tmp_path / "nested_exception_release_failure.db"
    )
    connection = backend._connection
    assert connection is not None

    backend._connection = _ConnectionProxy(
        connection,
        fail_release_savepoint=True,
    )

    with pytest.raises(
        StorageWriteError,
        match="rolled back because a nested savepoint operation failed",
    ):
        with backend.atomic():
            backend.set("outer", "discarded")

            with pytest.raises(ValueError, match="inner failure"):
                with backend.atomic():
                    backend.set("inner", "discarded")
                    raise ValueError("inner failure")

    backend._connection = connection

    assert not backend.exists("outer")
    assert not backend.exists("inner")

    backend.close()


def test_sqlite_outer_rollback_failure_poisons_connection(
    tmp_path,
) -> None:
    backend = SQLiteBackend(tmp_path / "outer_rollback_failure.db")
    connection = backend._connection
    assert connection is not None

    backend._connection = _ConnectionProxy(
        connection,
        fail_rollback=True,
    )

    with pytest.raises(RuntimeError, match="original failure"):
        with backend.atomic():
            backend.set("uncommitted", "value")
            raise RuntimeError("original failure")

    with pytest.raises(StorageConnectionError, match="unusable"):
        backend.get("uncommitted")

    # Closing the poisoned connection is permitted. Reconnecting creates
    # a clean connection and SQLite discards the uncommitted transaction.
    backend.close()
    backend.connect()

    assert not backend.exists("uncommitted")
    backend.close()

def test_sqlite_savepoint_creation_failure_marks_outer_rollback_only(
    tmp_path,
) -> None:
    backend = SQLiteBackend(tmp_path / "savepoint_creation_failure.db")
    connection = backend._connection
    assert connection is not None

    backend._connection = _ConnectionProxy(
        connection,
        fail_savepoint=True,
    )

    with pytest.raises(
        StorageWriteError,
        match="rolled back because a nested savepoint operation failed",
    ):
        with backend.atomic():
            backend.set("outer", "discarded")

            with pytest.raises(
                StorageWriteError,
                match="Failed to begin nested transaction",
            ):
                with backend.atomic():
                    backend.set("inner", "never-written")

    backend._connection = connection

    assert not backend.exists("outer")
    assert not backend.exists("inner")
    backend.close()


def test_sqlite_ordinary_rollback_failure_poisons_connection(
    tmp_path,
) -> None:
    backend = SQLiteBackend(tmp_path / "ordinary_rollback_failure.db")
    connection = backend._connection
    assert connection is not None

    backend._connection = _ConnectionProxy(
        connection,
        fail_commit=True,
        fail_rollback=True,
    )

    with pytest.raises(StorageWriteError, match="Failed to write key"):
        backend.set("uncommitted", "value")

    with pytest.raises(StorageConnectionError, match="unusable"):
        backend.get("uncommitted")

    backend.close()
    backend.connect()

    assert not backend.exists("uncommitted")
    backend.close()


def test_sqlite_statement_failure_inside_atomic_does_not_poison_transaction(
    tmp_path,
) -> None:
    backend = SQLiteBackend(tmp_path / "statement_failure_inside_atomic.db")
    connection = backend._connection
    assert connection is not None

    backend._connection = _ConnectionProxy(
        connection,
        fail_next_insert=True,
    )

    with backend.atomic():
        with pytest.raises(StorageWriteError, match="Failed to write key"):
            backend.set("failed", "not-written")

        backend.set("valid", "committed")

    backend._connection = connection

    assert not backend.exists("failed")
    assert backend.get("valid") == "committed"
    backend.close()


def test_sqlite_missing_delete_rollback_failure_poisons_connection(
    tmp_path,
) -> None:
    backend = SQLiteBackend(tmp_path / "missing_delete_rollback_failure.db")
    connection = backend._connection
    assert connection is not None

    backend._connection = _ConnectionProxy(
        connection,
        fail_rollback=True,
    )

    with pytest.raises(StorageKeyNotFoundError, match="does not exist"):
        backend.delete("missing")

    with pytest.raises(StorageConnectionError, match="unusable"):
        backend.get("missing")

    backend.close()
    backend.connect()

    assert not backend.exists("missing")
    backend.close()
