"""
In-memory storage implementation for the Sentinel Memory subsystem.
"""

from __future__ import annotations

import builtins
from collections.abc import Iterator
from threading import RLock

from sentinel.memory.exceptions import (
    MemoryAlreadyExistsError,
    MemoryNotFoundError,
)
from sentinel.memory.interfaces import Memory, MemoryEntry
from sentinel.memory.ownership import SYSTEM_OWNER_ID


class InMemoryStore(Memory):
    """
    Thread-safe in-memory memory store.

    The store owns persistence of memory entries only. It does not
    perform authorization, expiration policy, or orchestration.
    """

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], MemoryEntry] = {}
        self._lock = RLock()

    def add(self, entry: MemoryEntry) -> None:
        """
        Add a memory entry.

        Raises:
            MemoryAlreadyExistsError:
                If an entry with the same ID already exists.
        """
        with self._lock:
            key = (entry.owner_id, entry.id)
            if key in self._entries:
                raise MemoryAlreadyExistsError(
                    f"Memory '{entry.id}' already exists."
                )

            self._entries[key] = entry

    def upsert(self, entry: MemoryEntry) -> None:
        """Insert or replace a memory entry atomically."""
        with self._lock:
            self._entries[(entry.owner_id, entry.id)] = entry

    def connect(self) -> None:
        """Connect to the in-memory store (no operation required)."""

    def close(self) -> None:
        """Close the in-memory store (no operation required)."""

    def get(self, memory_id: str, *, owner_id: str = SYSTEM_OWNER_ID) -> MemoryEntry:
        """
        Retrieve a memory entry.

        Raises:
            MemoryNotFoundError:
                If the memory does not exist.
        """
        with self._lock:
            try:
                return self._entries[(owner_id, memory_id)]
            except KeyError as exc:
                raise MemoryNotFoundError(
                    f"Memory '{memory_id}' was not found."
                ) from exc

    def remove(self, memory_id: str, *, owner_id: str = SYSTEM_OWNER_ID) -> None:
        """
        Remove a memory entry.

        Raises:
            MemoryNotFoundError:
                If the memory does not exist.
        """
        with self._lock:
            key = (owner_id, memory_id)
            if key not in self._entries:
                raise MemoryNotFoundError(
                    f"Memory '{memory_id}' was not found."
                )

            del self._entries[key]

    def exists(self, memory_id: str, *, owner_id: str = SYSTEM_OWNER_ID) -> bool:
        """Return whether a memory entry exists."""
        with self._lock:
            return (owner_id, memory_id) in self._entries

    def search(
        self, keyword: str, *, owner_id: str = SYSTEM_OWNER_ID
    ) -> list[MemoryEntry]:
        """
        Search memory entries by content.

        String content is matched case-insensitively.
        Other content types are converted to strings.
        """
        normalized = keyword.strip().lower()

        if not normalized:
            return []

        # Take a stable snapshot while holding the store lock.
        # Entry content access happens outside the store lock because
        # accessing content may update the entry's last-accessed time.
        with self._lock:
            entries = tuple(
                entry for (entry_owner, _), entry in self._entries.items()
                if entry_owner == owner_id
            )

        return [
            entry
            for entry in entries
            if normalized in str(entry.content).lower()
        ]

    def clear(self, *, owner_id: str = SYSTEM_OWNER_ID) -> None:
        """Remove only entries belonging to one owner."""
        with self._lock:
            self._entries = {
                key: entry for key, entry in self._entries.items()
                if key[0] != owner_id
            }

    def list(self) -> list[MemoryEntry]:
        """Return system-owned entries for backwards compatibility."""
        return self.list_for_owner(SYSTEM_OWNER_ID)

    def list_for_owner(self, owner_id: str) -> builtins.list[MemoryEntry]:
        with self._lock:
            return [
                entry for (entry_owner, _), entry in self._entries.items()
                if entry_owner == owner_id
            ]

    def list_all(self) -> builtins.list[MemoryEntry]:
        """Return a snapshot of all owners; reserved for trusted maintenance."""
        with self._lock:
            return list(self._entries.values())

    def __iter__(self) -> Iterator[MemoryEntry]:
        """Iterate over a stable snapshot of stored memory entries."""
        with self._lock:
            entries = tuple(
                entry for (owner, _), entry in self._entries.items()
                if owner == SYSTEM_OWNER_ID
            )

        return iter(entries)

    def __contains__(self, memory_id: object) -> bool:
        """Support ``memory_id in store``."""
        if not isinstance(memory_id, str):
            return False

        with self._lock:
            return (SYSTEM_OWNER_ID, memory_id) in self._entries

    def __len__(self) -> int:
        """Return the number of stored entries."""
        with self._lock:
            return len(self._entries)