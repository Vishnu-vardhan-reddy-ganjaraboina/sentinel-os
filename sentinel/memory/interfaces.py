"""
Interfaces for the Sentinel Memory subsystem.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any, Protocol

from sentinel.memory.constants import MemoryStatus, MemoryType
from sentinel.memory.ownership import (
    SYSTEM_OWNER_ID,
    MemoryOwnershipStatus,
    MemoryOwnerType,
)


class MemoryEntry(ABC):
    """
    Abstract interface representing a single memory entry.
    """

    @property
    def owner_id(self) -> str:
        """Return the owner namespace, defaulting legacy entries to system scope.

        Ownership metadata is optional for third-party/legacy MemoryEntry
        implementations. Such entries remain in the reserved system namespace;
        they are never implicitly assigned to a user.
        """
        return SYSTEM_OWNER_ID

    @property
    def owner_type(self) -> MemoryOwnerType:
        """Return the ownership classification for legacy implementations."""
        return MemoryOwnerType.SYSTEM

    @property
    def ownership_status(self) -> MemoryOwnershipStatus:
        """Mark implementations without explicit ownership as legacy data."""
        return MemoryOwnershipStatus.LEGACY

    @property
    @abstractmethod
    def id(self) -> str:
        """Return the unique memory identifier."""

    @property
    @abstractmethod
    def content(self) -> Any:
        """Return the stored memory content."""

    @property
    @abstractmethod
    def importance(self) -> int:
        """Return the memory importance."""

    @property
    @abstractmethod
    def memory_type(self) -> MemoryType:
        """Return the memory type."""

    @property
    @abstractmethod
    def status(self) -> MemoryStatus:
        """Return the memory status."""

    @property
    @abstractmethod
    def created_at(self) -> datetime:
        """Return the creation timestamp."""

    @property
    def status_changed_at(self) -> datetime:
        """Return the last status-change timestamp.

        The default preserves compatibility with implementations that do
        not track lifecycle timestamps separately.
        """
        return self.created_at

    @property
    @abstractmethod
    def last_accessed(self) -> datetime:
        """Return the last-access timestamp."""

    @property
    @abstractmethod
    def expired(self) -> bool:
        """Return whether the memory has expired."""

    @abstractmethod
    def touch(self) -> None:
        """Update the last-access timestamp."""

    @abstractmethod
    def archive(self) -> None:
        """Archive the memory."""

    @abstractmethod
    def delete(self) -> None:
        """Delete the memory."""

    @abstractmethod
    def to_dict(self) -> dict[str, Any]:
        """Serialize the memory entry."""


class OwnerScopedMemory(Protocol):
    """Optional storage contract for stores that isolate owner namespaces.

    Kept separate from ``Memory`` so existing third-party stores remain
    structurally compatible. A manager must fail closed when owner-scoped
    access is requested from a store that does not implement this contract.
    """

    def add(self, entry: MemoryEntry) -> None: ...

    def upsert(self, entry: MemoryEntry) -> None: ...

    def get(
        self, memory_id: str, *, owner_id: str = SYSTEM_OWNER_ID
    ) -> MemoryEntry: ...

    def remove(self, memory_id: str, *, owner_id: str = SYSTEM_OWNER_ID) -> None: ...

    def exists(self, memory_id: str, *, owner_id: str = SYSTEM_OWNER_ID) -> bool: ...

    def search(
        self, keyword: str, *, owner_id: str = SYSTEM_OWNER_ID
    ) -> list[MemoryEntry]: ...

    def clear(self, *, owner_id: str = SYSTEM_OWNER_ID) -> None: ...

    def list_for_owner(self, owner_id: str) -> list[MemoryEntry]: ...


class Memory(ABC):
    """
    Abstract interface for memory storage.
    """

    @abstractmethod
    def add(self, entry: MemoryEntry) -> None:
        """Add a memory entry."""

    @abstractmethod
    def upsert(self, entry: MemoryEntry) -> None:
        """Insert an entry or atomically replace the entry with the same ID."""

    @abstractmethod
    def get(self, memory_id: str) -> MemoryEntry:
        """Retrieve a memory entry."""

    @abstractmethod
    def remove(self, memory_id: str) -> None:
        """Remove a memory entry."""

    @abstractmethod
    def exists(self, memory_id: str) -> bool:
        """Return whether a memory exists."""

    @abstractmethod
    def search(self, keyword: str) -> list[MemoryEntry]:
        """Search memory entries."""

    @abstractmethod
    def clear(self) -> None:
        """Remove all memory entries."""

    @abstractmethod
    def list(self) -> list[MemoryEntry]:
        """Return all memory entries."""
