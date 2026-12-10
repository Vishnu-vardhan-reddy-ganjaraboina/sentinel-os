"""
High-level manager for the Sentinel Memory subsystem.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, cast

from sentinel.memory.constants import MemoryType
from sentinel.memory.entry import BaseMemoryEntry
from sentinel.memory.interfaces import Memory, MemoryEntry, OwnerScopedMemory
from sentinel.memory.ownership import (
    SYSTEM_OWNER_ID,
    MemoryOwnershipStatus,
    MemoryOwnerType,
)
from sentinel.memory.store import InMemoryStore


class MemoryManager:
    """
    High-level manager for memory operations.

    The manager coordinates memory entry creation and delegates
    storage operations to the configured memory store.
    """

    def __init__(
        self,
        store: Memory | None = None,
    ) -> None:
        self._store = store if store is not None else InMemoryStore()

    @property
    def store(self) -> Memory:
        """Return the underlying memory store."""
        return self._store

    def _owner_scoped_store(self) -> OwnerScopedMemory:
        """Return an owner-aware store or reject unsafe scoped access."""
        required = (
            "add",
            "upsert",
            "get",
            "remove",
            "exists",
            "search",
            "clear",
            "list_for_owner",
        )
        if not all(callable(getattr(self._store, name, None)) for name in required):
            raise TypeError(
                "The configured memory store does not support owner-scoped access."
            )
        return cast(OwnerScopedMemory, self._store)

    def create(
        self,
        memory_id: str,
        content: Any,
        *,
        importance: int = 1,
        memory_type: MemoryType = MemoryType.WORKING,
        ttl: timedelta | None = None,
        owner_id: str = SYSTEM_OWNER_ID,
    ) -> MemoryEntry:
        """
        Create and store a new memory entry.
        """
        if owner_id != SYSTEM_OWNER_ID:
            self._owner_scoped_store()

        entry = BaseMemoryEntry(
            memory_id=memory_id,
            content=content,
            importance=importance,
            memory_type=memory_type,
            ttl=ttl,
            owner_id=owner_id,
            owner_type=(
                MemoryOwnerType.SYSTEM
                if owner_id == SYSTEM_OWNER_ID
                else MemoryOwnerType.USER
            ),
            ownership_status=MemoryOwnershipStatus.ASSIGNED,
        )

        self._store.add(entry)

        return entry

    def upsert(
        self,
        memory_id: str,
        content: Any,
        *,
        importance: int = 1,
        memory_type: MemoryType = MemoryType.WORKING,
        ttl: timedelta | None = None,
        owner_id: str = SYSTEM_OWNER_ID,
    ) -> MemoryEntry:
        """Insert a memory entry or atomically replace an existing entry."""
        if owner_id != SYSTEM_OWNER_ID:
            self._owner_scoped_store()

        entry = BaseMemoryEntry(
            memory_id=memory_id,
            content=content,
            importance=importance,
            memory_type=memory_type,
            ttl=ttl,
            owner_id=owner_id,
            owner_type=(
                MemoryOwnerType.SYSTEM
                if owner_id == SYSTEM_OWNER_ID
                else MemoryOwnerType.USER
            ),
            ownership_status=MemoryOwnershipStatus.ASSIGNED,
        )
        self._upsert_entry(entry)
        return entry

    def _upsert_entry(self, entry: MemoryEntry) -> None:
        """Persist an entry when the configured store supports upsert."""
        operation = getattr(self._store, "upsert", None)
        if not callable(operation):
            raise TypeError(
                "The configured memory store does not support upsert()."
            )
        operation(entry)

    def get(
        self,
        memory_id: str,
        *, owner_id: str = SYSTEM_OWNER_ID,
    ) -> MemoryEntry:
        """
        Retrieve a memory entry.
        """
        if owner_id == SYSTEM_OWNER_ID:
            entry = self._store.get(memory_id)
        else:
            entry = self._owner_scoped_store().get(memory_id, owner_id=owner_id)

        if not entry.expired:
            entry.touch()

        return entry

    def remove(
        self,
        memory_id: str,
        *, owner_id: str = SYSTEM_OWNER_ID,
    ) -> None:
        """
        Permanently remove a memory entry.
        """
        if owner_id == SYSTEM_OWNER_ID:
            self._store.remove(memory_id)
        else:
            self._owner_scoped_store().remove(memory_id, owner_id=owner_id)

    def exists(
        self,
        memory_id: str,
        *, owner_id: str = SYSTEM_OWNER_ID,
    ) -> bool:
        """Return whether a memory exists."""
        if owner_id == SYSTEM_OWNER_ID:
            return self._store.exists(memory_id)
        return self._owner_scoped_store().exists(memory_id, owner_id=owner_id)

    def search(
        self,
        keyword: str,
        *, owner_id: str = SYSTEM_OWNER_ID,
    ) -> list[MemoryEntry]:
        """
        Search stored memory entries.
        """
        if owner_id == SYSTEM_OWNER_ID:
            return self._store.search(keyword)
        return self._owner_scoped_store().search(keyword, owner_id=owner_id)

    def archive(
        self,
        memory_id: str,
        *, owner_id: str = SYSTEM_OWNER_ID,
    ) -> MemoryEntry:
        """
        Archive a memory entry and return it.
        """
        if owner_id == SYSTEM_OWNER_ID:
            entry = self._store.get(memory_id)
        else:
            entry = self._owner_scoped_store().get(memory_id, owner_id=owner_id)
        if not callable(getattr(self._store, "upsert", None)):
            raise TypeError(
                "The configured memory store does not support upsert()."
            )
        entry.archive()
        self._upsert_entry(entry)
        return entry

    def delete(
        self,
        memory_id: str,
        *, owner_id: str = SYSTEM_OWNER_ID,
    ) -> MemoryEntry:
        """
        Mark a memory entry as deleted and return it.
        """
        if owner_id == SYSTEM_OWNER_ID:
            entry = self._store.get(memory_id)
        else:
            entry = self._owner_scoped_store().get(memory_id, owner_id=owner_id)
        if not callable(getattr(self._store, "upsert", None)):
            raise TypeError(
                "The configured memory store does not support upsert()."
            )
        entry.delete()
        self._upsert_entry(entry)
        return entry

    def clear(self, *, owner_id: str = SYSTEM_OWNER_ID) -> None:
        """Remove entries belonging to one owner."""
        if owner_id == SYSTEM_OWNER_ID:
            self._store.clear()
        else:
            self._owner_scoped_store().clear(owner_id=owner_id)

    def connect(self) -> None:
        """Initialize optional backing-store resources."""
        operation = getattr(self._store, "connect", None)
        if callable(operation):
            operation()

    def close(self) -> None:
        """Release optional backing-store resources."""
        operation = getattr(self._store, "close", None)
        if callable(operation):
            operation()

    def list(self, *, owner_id: str = SYSTEM_OWNER_ID) -> list[MemoryEntry]:
        """Return entries belonging to one owner."""
        if owner_id == SYSTEM_OWNER_ID:
            return self._store.list()
        return self._owner_scoped_store().list_for_owner(owner_id)

    def __len__(self) -> int:
        """Return the number of stored entries."""
        return len(self._store.list())