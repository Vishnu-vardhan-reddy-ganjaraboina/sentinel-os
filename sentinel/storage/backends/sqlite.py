"""
Production SQLite storage backend for Sentinel OS.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import Any

from sentinel.storage.exceptions import (
    StorageConnectionError,
    StorageKeyNotFoundError,
    StorageReadError,
    StorageWriteError,
)
from sentinel.storage.interfaces import StorageBackend
from sentinel.storage.serializers import JsonSerializer

# Backends targeting the same database share a process-wide lock.
_DATABASE_LOCKS: dict[Path, RLock] = {}
_DATABASE_LOCKS_GUARD = RLock()


class SQLiteBackend(StorageBackend):
    """
    SQLite implementation of the Sentinel storage backend.

    Values are serialized as JSON before being persisted. The backend
    provides thread-safe access and transactional writes.
    """

    def __init__(
        self,
        database: str | Path,
    ) -> None:
        self._database = Path(database).expanduser().resolve()
        self._connection: sqlite3.Connection | None = None
        self._connection_identity: tuple[int, int] | None = None

        with _DATABASE_LOCKS_GUARD:
            self._lock = _DATABASE_LOCKS.setdefault(
                self._database,
                RLock(),
            )

        self._serializer = JsonSerializer()
        self._transaction_depth = 0
        self._transaction_rollback_error: sqlite3.Error | None = None
        self._connection_poisoned = False

        self._database.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        self.connect()

    def _precreate_database_file(self) -> tuple[int, int]:
        """Open the resolved target without following a final-component symlink."""
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        try:
            created = False
            try:
                descriptor = os.open(
                    self._database,
                    os.O_CREAT | os.O_EXCL | os.O_RDWR | nofollow,
                    0o600,
                )
                created = True
            except FileExistsError:
                descriptor = os.open(self._database, os.O_RDONLY | nofollow)
            try:
                if created:
                    os.fsync(descriptor)

                file_stat = os.fstat(descriptor)
                if not stat.S_ISREG(file_stat.st_mode):
                    raise StorageConnectionError(
                        "SQLite database target must be a regular file."
                    )
                return file_stat.st_dev, file_stat.st_ino
            finally:
                os.close(descriptor)
        except StorageConnectionError:
            raise
        except OSError as exc:
            raise StorageConnectionError(
                "SQLite database file could not be opened safely."
            ) from exc

    def connect(self) -> None:
        """
        Establish the SQLite connection and initialize the schema.
        """
        with self._lock:
            if self._connection is not None:
                return

            connection: sqlite3.Connection | None = None
            try:
                identity_before = self._precreate_database_file()
                connection = sqlite3.connect(
                    self._database,
                    check_same_thread=False,
                )

                connection.execute("PRAGMA foreign_keys = ON")
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA synchronous = NORMAL")

                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS storage (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                    """
                )

                connection.commit()
                identity_after = self._filesystem_identity()
                if identity_before is not None and identity_after != identity_before:
                    raise StorageConnectionError(
                        'SQLite database path changed while connecting.'
                    )
                self._connection = connection
                self._connection_identity = identity_after
                self._transaction_depth = 0
                self._transaction_rollback_error = None
                self._connection_poisoned = False

            except (sqlite3.Error, StorageConnectionError) as exc:
                if connection is not None:
                    try:
                        connection.close()
                    except sqlite3.Error:
                        pass

                raise StorageConnectionError(
                    f"Failed to connect to SQLite database: {exc}"
                ) from exc

    def disconnect(self) -> None:
        """
        Close the SQLite connection.
        """
        with self._lock:
            if self._connection is None:
                return

            if self._transaction_depth != 0:
                raise StorageConnectionError(
                    "Cannot disconnect while a transaction is active."
                )

            try:
                self._connection.close()
            except sqlite3.Error as exc:
                raise StorageConnectionError(
                    f"Failed to close SQLite database: {exc}"
                ) from exc
            finally:
                self._connection = None
                self._connection_identity = None
                self._transaction_rollback_error = None
                self._connection_poisoned = False

    def close(self) -> None:
        """
        Backward-compatible alias for disconnect().
        """
        self.disconnect()

    def exists(self, key: str) -> bool:
        """
        Return whether a key exists.
        """
        self._validate_key(key)

        with self._lock:
            connection = self._ensure_connected()

            try:
                cursor = connection.execute(
                    "SELECT 1 FROM storage WHERE key = ? LIMIT 1",
                    (key,),
                )

                return cursor.fetchone() is not None

            except sqlite3.Error as exc:
                raise StorageReadError(
                    f"Failed to check key '{key}': {exc}"
                ) from exc

    def get(self, key: str) -> Any:
        """
        Retrieve and deserialize a stored value.
        """
        self._validate_key(key)

        with self._lock:
            connection = self._ensure_connected()

            try:
                cursor = connection.execute(
                    "SELECT value FROM storage WHERE key = ?",
                    (key,),
                )

                row = cursor.fetchone()

                if row is None:
                    raise StorageKeyNotFoundError(
                        f"Key '{key}' not found."
                    )

                return self._deserialize(row[0])

            except StorageKeyNotFoundError:
                raise

            except sqlite3.Error as exc:
                raise StorageReadError(
                    f"Failed to read key '{key}': {exc}"
                ) from exc

    def set(
        self,
        key: str,
        value: Any,
    ) -> None:
        """
        Serialize and persist a value atomically.
        """
        self._validate_key(key)

        serialized = self._serialize(value)

        with self._lock:
            connection = self._ensure_connected()
            self._ensure_transaction_usable()

            try:
                connection.execute(
                    """
                    INSERT INTO storage(key, value)
                    VALUES(?, ?)
                    ON CONFLICT(key)
                    DO UPDATE SET value = excluded.value
                    """,
                    (key, serialized),
                )

                if self._transaction_depth == 0:
                    connection.commit()

            except sqlite3.Error as exc:
                if self._transaction_depth == 0:
                    self._rollback_safely(connection, exc)

                error = StorageWriteError(
                    f"Failed to write key '{key}': {exc}"
                )
                for note in getattr(exc, "__notes__", []):
                    error.add_note(note)
                raise error from exc

    def delete(self, key: str) -> None:
        """
        Delete a key.

        Raises StorageKeyNotFoundError if the key does not exist.
        """
        self._validate_key(key)

        with self._lock:
            connection = self._ensure_connected()
            self._ensure_transaction_usable()

            try:
                cursor = connection.execute(
                    "DELETE FROM storage WHERE key = ?",
                    (key,),
                )

                if cursor.rowcount == 0:
                    raise StorageKeyNotFoundError(
                        f"Key '{key}' does not exist."
                    )

                if self._transaction_depth == 0:
                    connection.commit()

            except StorageKeyNotFoundError as exc:
                if self._transaction_depth == 0:
                    self._rollback_safely(connection, exc)
                raise

            except sqlite3.Error as exc:
                if self._transaction_depth == 0:
                    self._rollback_safely(connection, exc)

                error = StorageWriteError(
                    f"Failed to delete key '{key}': {exc}"
                )
                for note in getattr(exc, "__notes__", []):
                    error.add_note(note)
                raise error from exc

    def clear(self) -> None:
        """
        Remove all stored values.
        """
        with self._lock:
            connection = self._ensure_connected()
            self._ensure_transaction_usable()

            try:
                connection.execute("DELETE FROM storage")
                if self._transaction_depth == 0:
                    connection.commit()

            except sqlite3.Error as exc:
                if self._transaction_depth == 0:
                    self._rollback_safely(connection, exc)

                error = StorageWriteError(
                    f"Failed to clear storage: {exc}"
                )
                for note in getattr(exc, "__notes__", []):
                    error.add_note(note)
                raise error from exc

    def keys(self) -> list[str]:
        """
        Return all stored keys.
        """
        with self._lock:
            connection = self._ensure_connected()

            try:
                cursor = connection.execute(
                    "SELECT key FROM storage ORDER BY key"
                )

                return [
                    row[0]
                    for row in cursor.fetchall()
                ]

            except sqlite3.Error as exc:
                raise StorageReadError(
                    f"Failed to list storage keys: {exc}"
                ) from exc

    def _filesystem_identity(self) -> tuple[int, int] | None:
        'Return the current database file identity, if it exists.'
        try:
            stat = self._database.stat()
        except FileNotFoundError:
            return None
        return stat.st_dev, stat.st_ino

    def maintenance_identity(self) -> str:
        'Return the identity of the currently connected database target.'
        with self._lock:
            self._ensure_connected()
            current = self._filesystem_identity()
            if (
                current is None
                or self._connection_identity is None
                or current != self._connection_identity
            ):
                raise StorageConnectionError(
                    'SQLite database path no longer identifies the connected target.'
                )
            return f"{self._database}\\0{current[0]}\\0{current[1]}"

    @contextmanager
    def maintenance_guard(self) -> Iterator[str]:
        'Hold the backend RLock while validating and using the database target.'
        with self._lock:
            identity = self.maintenance_identity()
            yield identity

    @contextmanager
    def atomic(self) -> Iterator[None]:
        """Execute operations in a shared, nested SQLite transaction."""
        with self._lock:
            connection = self._ensure_connected()
            outermost = self._transaction_depth == 0
            savepoint = f"sentinel_atomic_{self._transaction_depth}"

            if outermost:
                self._transaction_rollback_error = None

                try:
                    connection.execute("BEGIN IMMEDIATE")
                except sqlite3.Error as exc:
                    raise StorageWriteError(
                        f"Failed to begin transaction: {exc}"
                    ) from exc
            else:
                self._ensure_transaction_usable()

                try:
                    connection.execute(f"SAVEPOINT {savepoint}")
                except sqlite3.Error as exc:
                    self._mark_transaction_rollback_only(exc)
                    raise StorageWriteError(
                        f"Failed to begin nested transaction: {exc}"
                    ) from exc

            self._transaction_depth += 1

            try:
                yield
            except BaseException as exc:
                self._transaction_depth -= 1

                if outermost:
                    try:
                        connection.rollback()
                    except sqlite3.Error as rollback_error:
                        self._connection_poisoned = True
                        exc.add_note(
                            f"SQLite transaction rollback failed: "
                            f"{rollback_error}"
                        )
                    finally:
                        self._transaction_rollback_error = None
                else:
                    try:
                        connection.execute(
                            f"ROLLBACK TO SAVEPOINT {savepoint}"
                        )
                    except sqlite3.Error as rollback_error:
                        self._mark_transaction_rollback_only(
                            rollback_error
                        )
                        exc.add_note(
                            f"SQLite nested transaction rollback failed: "
                            f"{rollback_error}"
                        )

                    try:
                        connection.execute(
                            f"RELEASE SAVEPOINT {savepoint}"
                        )
                    except sqlite3.Error as release_error:
                        self._mark_transaction_rollback_only(
                            release_error
                        )
                        exc.add_note(
                            f"SQLite nested savepoint release failed: "
                            f"{release_error}"
                        )

                raise
            else:
                self._transaction_depth -= 1

                if outermost:
                    transaction_error = self._transaction_rollback_error
                    self._transaction_rollback_error = None

                    if transaction_error is not None:
                        try:
                            connection.rollback()
                        except sqlite3.Error as exc:
                            self._connection_poisoned = True
                            raise StorageWriteError(
                                "Transaction was rollback-only and "
                                f"the outer rollback failed: {exc}"
                            ) from exc

                        raise StorageWriteError(
                            "Transaction was rolled back because a "
                            "nested savepoint operation failed."
                        ) from transaction_error

                    try:
                        connection.commit()
                    except sqlite3.Error as exc:
                        # Preserve the rollback error if rollback also fails.
                        try:
                            connection.rollback()
                        except sqlite3.Error:
                            self._connection_poisoned = True
                            raise

                        raise StorageWriteError(
                            f"Failed to commit transaction: {exc}"
                        ) from exc
                else:
                    try:
                        connection.execute(
                            f"RELEASE SAVEPOINT {savepoint}"
                        )
                    except sqlite3.Error as exc:
                        self._mark_transaction_rollback_only(exc)
                        raise StorageWriteError(
                            "Failed to release nested transaction "
                            f"savepoint: {exc}"
                        ) from exc

    def save(
        self,
        key: str,
        value: Any,
    ) -> None:
        """
        Backward-compatible alias for set().
        """
        self.set(key, value)

    def load(
        self,
        key: str,
    ) -> Any:
        """
        Backward-compatible alias for get().
        """
        return self.get(key)

    def __len__(self) -> int:
        """Return the number of stored values."""
        with self._lock:
            connection = self._ensure_connected()

            try:
                cursor = connection.execute(
                    "SELECT COUNT(*) FROM storage"
                )
                row = cursor.fetchone()
                return int(row[0]) if row is not None else 0
            except sqlite3.Error as exc:
                raise StorageReadError(
                    f"Failed to count storage values: {exc}"
                ) from exc

    def _rollback_safely(
        self,
        connection: sqlite3.Connection,
        original_error: BaseException,
    ) -> None:
        """Attempt rollback without masking the original SQLite error."""
        try:
            connection.rollback()
        except sqlite3.Error as rollback_error:
            self._connection_poisoned = True
            original_error.add_note(
                f"SQLite rollback failed: {rollback_error}"
            )

    def _mark_transaction_rollback_only(
        self,
        error: sqlite3.Error,
    ) -> None:
        """Prevent an outer transaction from committing after savepoint failure."""
        if self._transaction_rollback_error is None:
            self._transaction_rollback_error = error

    def _ensure_transaction_usable(self) -> None:
        """Reject writes while the current transaction is rollback-only."""
        if self._transaction_rollback_error is not None:
            raise StorageWriteError(
                "Transaction is rollback-only because a nested "
                "savepoint operation failed."
            ) from self._transaction_rollback_error

    def _ensure_connected(self) -> sqlite3.Connection:
        """
        Return the active database connection.
        """
        if self._connection is None:
            raise StorageConnectionError(
                "SQLite backend is not connected."
            )

        if self._connection_poisoned:
            raise StorageConnectionError(
                "SQLite connection is unusable after a failed rollback. "
                "Close and reconnect the backend before using it."
            )

        return self._connection

    @staticmethod
    def _validate_key(key: str) -> None:
        """
        Validate storage keys.
        """
        if not isinstance(key, str):
            raise TypeError("Storage key must be a string.")

        if not key.strip():
            raise ValueError(
                "Storage key cannot be empty."
            )

    def _serialize(self, value: Any) -> str:
        """
        Serialize a value using the configured JSON serializer.
        """
        from io import StringIO

        stream = StringIO()
        self._serializer.dump(value, stream)

        return stream.getvalue()

    def _deserialize(self, value: str) -> Any:
        """
        Deserialize a stored JSON value.
        """
        from io import StringIO

        stream = StringIO(value)

        return self._serializer.load(stream)
