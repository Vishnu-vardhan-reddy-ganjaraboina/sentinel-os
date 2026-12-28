"""
Audit events for the Sentinel Kernel Control Plane.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sentinel.control_plane.audit_store import ControlAuditStore


def _freeze_value(value: Any) -> Any:
    """Recursively freeze containers in audit event data."""
    if isinstance(value, Mapping):
        return _freeze_mapping(value)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_value(item) for item in value)
    return value


def _freeze_mapping(value: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return a read-only mapping with recursively frozen values."""
    return MappingProxyType({key: _freeze_value(item) for key, item in value.items()})


@dataclass(frozen=True, slots=True)
class ControlAuditEvent:
    """
    Immutable record of a Control Plane request.

    An audit event records who requested an operation, what was
    requested, when it occurred, and whether the operation succeeded.
    """

    caller_id: str
    caller_type: str
    command: str
    success: bool
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    data: Mapping[str, Any] = field(default_factory=dict)
    error: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.caller_id, str):
            raise TypeError("caller_id must be a string.")
        if not isinstance(self.caller_type, str):
            raise TypeError("caller_type must be a string.")
        if not isinstance(self.command, str):
            raise TypeError("command must be a string.")
        if not isinstance(self.timestamp, datetime):
            raise TypeError("timestamp must be a datetime.")

        if not self.caller_id.strip():
            raise ValueError("caller_id must not be empty.")

        if not self.caller_type.strip():
            raise ValueError("caller_type must not be empty.")

        if not self.command.strip():
            raise ValueError("command must not be empty.")

        if not isinstance(self.success, bool):
            raise TypeError("success must be a boolean.")

        if self.error is not None and not isinstance(self.error, str):
            raise TypeError("error must be a string or None.")

        if self.success and self.error is not None:
            raise ValueError("Successful audit events cannot contain an error.")

        if not self.success and not self.error:
            raise ValueError("Failed audit events must contain an error.")

        if self.timestamp.tzinfo is None:
            raise ValueError("timestamp must be timezone-aware.")

        if not isinstance(self.data, Mapping):
            raise TypeError("data must be a mapping.")

        object.__setattr__(self, "data", _freeze_mapping(self.data))


class ControlAuditRecorder:
    """
    Interface for recording Control Plane audit events.
    """

    def record(
        self,
        event: ControlAuditEvent,
    ) -> None:
        """
        Record an audit event.
        """
        raise NotImplementedError


class InMemoryControlAuditRecorder(ControlAuditRecorder):
    """
    Store Control Plane audit events in memory.

    This implementation is intended for testing and lightweight
    runtime usage. Persistent audit storage can be added later without
    changing the controller's audit interface.
    """

    def __init__(self) -> None:
        self._events: list[ControlAuditEvent] = []
        self._lock = RLock()

    @property
    def events(self) -> tuple[ControlAuditEvent, ...]:
        """
        Return all recorded events.
        """
        with self._lock:
            return tuple(self._events)

    def record(
        self,
        event: ControlAuditEvent,
    ) -> None:
        """
        Record an audit event.
        """
        if not isinstance(event, ControlAuditEvent):
            raise TypeError("event must be a ControlAuditEvent.")

        with self._lock:
            self._events.append(event)

    def clear(self) -> None:
        """
        Remove all recorded events.
        """
        with self._lock:
            self._events.clear()


class SQLiteControlAuditRecorder(ControlAuditRecorder):
    """Persist Control Plane audit events using short-lived SQLite stores.

    Each write owns and closes its SQLite connection. This keeps database
    handles out of the System lifecycle while retaining the existing durable
    store schema and transaction behavior.
    """

    def __init__(self, database: str | Path) -> None:
        if not isinstance(database, (str, Path)) or not str(database).strip():
            raise ValueError("database must be a non-empty path.")
        self._database = Path(database).expanduser().resolve()
        self._lock = RLock()

    @property
    def database(self) -> Path:
        """Return the resolved SQLite database path."""
        return self._database

    def record(self, event: ControlAuditEvent) -> None:
        """Persist one audit event and release its database connection."""
        if not isinstance(event, ControlAuditEvent):
            raise TypeError("event must be a ControlAuditEvent.")

        from sentinel.control_plane.sqlite_audit_store import (
            SQLiteControlAuditStore,
        )

        with self._lock:
            store = SQLiteControlAuditStore(self._database)
            try:
                store.append(event)
            finally:
                store.close()


class PersistentControlAuditRecorder(ControlAuditRecorder):
    """
    Record Control Plane audit events using a persistent audit store.
    """

    def __init__(self, store: ControlAuditStore) -> None:
        self._store = store

    @property
    def store(self) -> ControlAuditStore:
        """
        Return the configured audit store.
        """
        return self._store

    def record(
        self,
        event: ControlAuditEvent,
    ) -> None:
        """
        Persist an audit event.
        """
        if not isinstance(event, ControlAuditEvent):
            raise TypeError("event must be a ControlAuditEvent.")

        self._store.append(event)
