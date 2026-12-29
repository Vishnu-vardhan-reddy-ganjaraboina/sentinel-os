"""
SQLite persistence for Sentinel Control Plane audit events.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from threading import RLock

from sentinel.control_plane.audit import ControlAuditEvent
from sentinel.control_plane.audit_query import ControlAuditQuery
from sentinel.control_plane.audit_store import ControlAuditStore
from sentinel.storage.path_security import validate_database_parent


def _to_json_compatible(value: object) -> object:
    """Convert recursively frozen audit data to JSON-compatible values."""
    if isinstance(value, Mapping):
        result: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("Audit data mapping keys must be strings.")
            result[key] = _to_json_compatible(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_to_json_compatible(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [_to_json_compatible(item) for item in value]
    return value


class SQLiteControlAuditStore(ControlAuditStore):
    """
    Persist Control Plane audit events in SQLite.
    """

    def __init__(self, database: str | Path) -> None:
        self._database = Path(os.path.abspath(os.fspath(Path(database).expanduser())))
        self._connection: sqlite3.Connection | None = None
        self._lock = RLock()

        try:
            validate_database_parent(self._database, require_existing=False)
            self._database.parent.mkdir(parents=True, exist_ok=True)
            validate_database_parent(self._database, require_existing=True)
        except (OSError, ValueError) as exc:
            raise RuntimeError(
                f"SQLite audit database parent path is unsafe: {exc}"
            ) from exc

        self.connect()

    def _database_identity(self) -> tuple[int, int] | None:
        """Reject linked/non-regular database files and return their identity."""
        try:
            info = self._database.lstat()
        except FileNotFoundError:
            return None
        attributes = getattr(info, "st_file_attributes", 0)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
        if stat.S_ISLNK(info.st_mode) or attributes & reparse_flag:
            raise RuntimeError(
                "SQLite audit database must not be a symlink or reparse point"
            )
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError(
                "SQLite audit database path must be a regular file"
            )
        return (info.st_dev, info.st_ino)

    def connect(self) -> None:
        """
        Open the database and initialize the audit schema.
        """
        with self._lock:
            if self._connection is not None:
                return

            try:
                validate_database_parent(self._database, require_existing=True)
            except ValueError as exc:
                raise RuntimeError(
                    f"SQLite audit database parent path is unsafe: {exc}"
                ) from exc

            initial_identity = self._database_identity()
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            flags |= getattr(os, "O_BINARY", 0)
            descriptor = os.open(self._database, flags, 0o600)
            try:
                opened = os.fstat(descriptor)
                if not stat.S_ISREG(opened.st_mode):
                    raise RuntimeError(
                        "SQLite audit database path must be a regular file"
                    )
                descriptor_identity = (opened.st_dev, opened.st_ino)
                path_identity = self._database_identity()
                if descriptor_identity != path_identity:
                    raise RuntimeError(
                        "SQLite audit database path changed during validation"
                    )
                if (
                    initial_identity is not None
                    and initial_identity != descriptor_identity
                ):
                    raise RuntimeError(
                        "SQLite audit database path changed during validation"
                    )
            finally:
                os.close(descriptor)

            connection = sqlite3.connect(
                self._database,
                check_same_thread=False,
            )
            try:
                if self._database_identity() != descriptor_identity:
                    raise RuntimeError(
                        "SQLite audit database path changed during connection"
                    )
                validate_database_parent(self._database, require_existing=True)
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS control_audit_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        timestamp TEXT NOT NULL,
                        caller_id TEXT NOT NULL,
                        caller_type TEXT NOT NULL,
                        command TEXT NOT NULL,
                        success INTEGER NOT NULL,
                        data TEXT NOT NULL,
                        error TEXT
                    )
                    """
                )
                connection.commit()
            except BaseException:
                connection.close()
                raise

            self._connection = connection

    def disconnect(self) -> None:
        """
        Close the database connection.
        """
        with self._lock:
            if self._connection is None:
                return

            self._connection.close()
            self._connection = None

    def close(self) -> None:
        """
        Close the database connection.
        """
        self.disconnect()

    def append(self, event: ControlAuditEvent) -> None:
        """
        Persist one audit event.
        """
        if not isinstance(event, ControlAuditEvent):
            raise TypeError("event must be a ControlAuditEvent.")

        with self._lock:
            connection = self._ensure_connected()

            try:
                connection.execute(
                    """
                    INSERT INTO control_audit_events (
                        timestamp,
                        caller_id,
                        caller_type,
                        command,
                        success,
                        data,
                        error
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event.timestamp.isoformat(),
                        event.caller_id,
                        event.caller_type,
                        event.command,
                        int(event.success),
                        json.dumps(_to_json_compatible(event.data)),
                        event.error,
                    ),
                )
                connection.commit()
            except BaseException:
                try:
                    connection.rollback()
                except BaseException:
                    pass
                raise

    def events(self) -> tuple[ControlAuditEvent, ...]:
        """
        Return persisted audit events in chronological order.
        """
        with self._lock:
            connection = self._ensure_connected()

            cursor = connection.execute(
                """
                SELECT
                    timestamp,
                    caller_id,
                    caller_type,
                    command,
                    success,
                    data,
                    error
                FROM control_audit_events
                ORDER BY id ASC
                """
            )

            rows = cursor.fetchall()

        return tuple(self._event_from_row(row) for row in rows)

    def _ensure_connected(self) -> sqlite3.Connection:
        """
        Return the active database connection.
        """
        if self._connection is None:
            raise RuntimeError("SQLite audit store is not connected.")

        return self._connection

    @staticmethod
    def _event_from_row(
        row: tuple[object, ...],
    ) -> ControlAuditEvent:
        """
        Reconstruct an audit event from a database row.
        """
        (
            timestamp,
            caller_id,
            caller_type,
            command,
            success,
            data,
            error,
        ) = row

        return ControlAuditEvent(
            timestamp=datetime.fromisoformat(str(timestamp)),
            caller_id=str(caller_id),
            caller_type=str(caller_type),
            command=str(command),
            success=bool(success),
            data=json.loads(str(data)),
            error=None if error is None else str(error),
        )

    def query(
        self,
        query: ControlAuditQuery,
    ) -> tuple[ControlAuditEvent, ...]:
        """
        Return persisted audit events matching the supplied query.
        """
        if not isinstance(query, ControlAuditQuery):
            raise TypeError("query must be a ControlAuditQuery.")

        sql = """
            SELECT
                timestamp,
                caller_id,
                caller_type,
                command,
                success,
                data,
                error
            FROM control_audit_events
        """

        conditions: list[str] = []
        parameters: list[object] = []

        if query.caller_id is not None:
            conditions.append("caller_id = ?")
            parameters.append(query.caller_id)

        if query.caller_type is not None:
            conditions.append("caller_type = ?")
            parameters.append(query.caller_type)

        if query.command is not None:
            conditions.append("command = ?")
            parameters.append(query.command)

        if query.success is not None:
            conditions.append("success = ?")
            parameters.append(int(query.success))

        if query.since is not None:
            conditions.append("timestamp >= ?")
            parameters.append(query.since.isoformat())

        if query.until is not None:
            conditions.append("timestamp <= ?")
            parameters.append(query.until.isoformat())

        if conditions:
            sql += " WHERE " + " AND ".join(conditions)

        sql += " ORDER BY id ASC"

        if query.limit is not None:
            sql += " LIMIT ?"
            parameters.append(query.limit)

        with self._lock:
            connection = self._ensure_connected()

            cursor = connection.execute(
                sql,
                tuple(parameters),
            )

            rows = cursor.fetchall()

        return tuple(self._event_from_row(row) for row in rows)
