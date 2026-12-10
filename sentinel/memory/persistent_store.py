"""
SQLite-compatible persistent memory store.

The store uses Sentinel's StorageBackend abstraction and JSON-compatible
records. It deliberately does not use pickle or deserialize executable data.
"""

from __future__ import annotations

import base64
import builtins
import json
from collections.abc import Iterator
from threading import RLock
from typing import Any

from sentinel.memory.entry import BaseMemoryEntry
from sentinel.memory.exceptions import (
    MemoryAlreadyExistsError,
    MemoryNotFoundError,
)
from sentinel.memory.interfaces import Memory, MemoryEntry
from sentinel.memory.ownership import SYSTEM_OWNER_ID
from sentinel.storage.exceptions import StorageKeyNotFoundError
from sentinel.storage.interfaces import StorageBackend


class PersistentMemoryStore(Memory):
    """Persist memory entries through an injected StorageBackend."""

    _KEY_PREFIX = "sentinel:memory:entry:"
    _OWNER_KEY_PREFIX = "sentinel:memory:entry:v2:"

    def __init__(self, backend: StorageBackend) -> None:
        self._backend = backend
        self._lock = RLock()

    def connect(self) -> None:
        """Reconnect the backing storage backend after a runtime restart."""
        self._backend.connect()

    def close(self) -> None:
        """Close the backing storage backend."""
        self._backend.close()

    @property
    def backend(self) -> StorageBackend:
        """Return the injected backend without taking ownership of its lifecycle."""
        return self._backend

    def add(self, entry: MemoryEntry) -> None:
        """Persist a new entry, rejecting duplicate IDs atomically."""
        key = self._key(entry.id, entry.owner_id)
        payload = self._serialize(entry)
        with self._lock, self._backend.atomic():
            if self._backend.exists(key):
                raise MemoryAlreadyExistsError(
                    f"Memory '{entry.id}' already exists."
                )
            self._backend.set(key, payload)

    def upsert(self, entry: MemoryEntry) -> None:
        """Insert or replace an entry atomically."""
        key = self._key(entry.id, entry.owner_id)
        payload = self._serialize(entry)
        with self._lock, self._backend.atomic():
            self._backend.set(key, payload)

    def get(self, memory_id: str, *, owner_id: str = SYSTEM_OWNER_ID) -> MemoryEntry:
        """Load an entry, preserving its original timestamps and expiry."""
        key = self._key(memory_id, owner_id)
        with self._lock, self._backend.atomic():
            try:
                payload = self._backend.get(key)
            except StorageKeyNotFoundError as exc:
                raise MemoryNotFoundError(
                    f"Memory '{memory_id}' was not found."
                ) from exc
            entry = self._deserialize(memory_id, payload)
            if entry.owner_id != owner_id:
                raise ValueError("Stored memory owner does not match its namespace.")
            if not entry.expired:
                entry.touch()
                self._backend.set(key, self._serialize(entry))
            return entry

    def remove(self, memory_id: str, *, owner_id: str = SYSTEM_OWNER_ID) -> None:
        """Permanently remove an entry."""
        key = self._key(memory_id, owner_id)
        with self._lock, self._backend.atomic():
            try:
                self._backend.delete(key)
            except StorageKeyNotFoundError as exc:
                raise MemoryNotFoundError(
                    f"Memory '{memory_id}' was not found."
                ) from exc

    def exists(self, memory_id: str, *, owner_id: str = SYSTEM_OWNER_ID) -> bool:
        """Return whether an entry exists."""
        with self._lock:
            return self._backend.exists(self._key(memory_id, owner_id))

    def search(
        self, keyword: str, *, owner_id: str = SYSTEM_OWNER_ID
    ) -> builtins.list[MemoryEntry]:
        """Search persisted entries by case-insensitive content text."""
        normalized = keyword.strip().lower()
        if not normalized:
            return []
        matches: builtins.list[MemoryEntry] = []
        for entry in self.list_for_owner(owner_id):
            if normalized in str(entry.content).lower():
                matches.append(entry)
                # Reading content updates last_accessed; persist that timestamp.
                self.upsert(entry)
        return matches

    def clear(self, *, owner_id: str = SYSTEM_OWNER_ID) -> None:
        """Remove only memory records owned by this store."""
        with self._lock, self._backend.atomic():
            for key in self._keys(owner_id):
                self._backend.delete(key)

    def list(self) -> builtins.list[MemoryEntry]:
        """Load system-owned entries, including pre-ownership legacy records."""
        return self.list_for_owner(SYSTEM_OWNER_ID)

    def list_for_owner(self, owner_id: str) -> builtins.list[MemoryEntry]:
        """Load only entries belonging to one owner namespace."""
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id must be a non-empty string.")
        with self._lock:
            return [self._load_key(key, owner_id) for key in self._keys(owner_id)]

    def list_all(self) -> builtins.list[MemoryEntry]:
        """Return all owners' records for trusted maintenance operations."""
        with self._lock:
            entries: builtins.list[MemoryEntry] = []
            for key in sorted(self._backend.keys()):
                if key.startswith(self._KEY_PREFIX) and not key.startswith(
                    self._OWNER_KEY_PREFIX
                ):
                    entries.append(self._load_key(key, SYSTEM_OWNER_ID))
                elif key.startswith(self._OWNER_KEY_PREFIX):
                    remainder = key.removeprefix(self._OWNER_KEY_PREFIX)
                    encoded_owner = remainder.split(":", 1)[0]
                    encoded_owner += "=" * (-len(encoded_owner) % 4)
                    owner_id = base64.urlsafe_b64decode(
                        encoded_owner.encode("ascii")
                    ).decode("utf-8")
                    entries.append(self._load_key(key, owner_id))
            return entries

    def __iter__(self) -> Iterator[MemoryEntry]:
        """Iterate over a stable snapshot."""
        return iter(self.list())

    def __contains__(self, memory_id: object) -> bool:
        return isinstance(memory_id, str) and self.exists(memory_id)

    def __len__(self) -> int:
        with self._lock:
            return sum(
                1
                for key in self._backend.keys()
                if key.startswith(self._KEY_PREFIX)
            )

    def _key(self, memory_id: str, owner_id: str = SYSTEM_OWNER_ID) -> str:
        if not isinstance(memory_id, str) or not memory_id.strip():
            raise ValueError("memory_id must be a non-empty string.")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id must be a non-empty string.")
        if owner_id == SYSTEM_OWNER_ID:
            return f"{self._KEY_PREFIX}{memory_id}"
        owner = (
            base64.urlsafe_b64encode(owner_id.encode("utf-8"))
            .decode("ascii")
            .rstrip("=")
        )
        identifier = (
            base64.urlsafe_b64encode(memory_id.encode("utf-8"))
            .decode("ascii")
            .rstrip("=")
        )
        return f"{self._OWNER_KEY_PREFIX}{owner}:{identifier}"

    def _keys(self, owner_id: str = SYSTEM_OWNER_ID) -> builtins.list[str]:
        if owner_id == SYSTEM_OWNER_ID:
            return sorted(
                key for key in self._backend.keys()
                if key.startswith(self._KEY_PREFIX)
                and not key.startswith(self._OWNER_KEY_PREFIX)
            )
        prefix = self._key("_", owner_id).rsplit(":", 1)[0] + ":"
        return sorted(key for key in self._backend.keys() if key.startswith(prefix))

    def _load_key(self, key: str, owner_id: str = SYSTEM_OWNER_ID) -> MemoryEntry:
        if owner_id == SYSTEM_OWNER_ID:
            memory_id = key.removeprefix(self._KEY_PREFIX)
        else:
            encoded = key.rsplit(":", 1)[-1]
            encoded += "=" * (-len(encoded) % 4)
            memory_id = base64.urlsafe_b64decode(
                encoded.encode("ascii")
            ).decode("utf-8")
        try:
            payload = self._backend.get(key)
        except StorageKeyNotFoundError as exc:
            raise MemoryNotFoundError(
                f"Memory '{memory_id}' was not found."
            ) from exc
        entry = self._deserialize(memory_id, payload)
        if entry.owner_id != owner_id:
            raise ValueError("Stored memory owner does not match its namespace.")
        return entry

    @staticmethod
    def _serialize(entry: MemoryEntry) -> str:
        if not isinstance(entry, MemoryEntry):
            raise TypeError("entry must implement MemoryEntry.")
        payload: Any = entry.to_dict()
        try:
            return json.dumps(payload, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise TypeError(
                "Persistent memory content must be JSON-serializable."
            ) from exc

    @staticmethod
    def _deserialize(memory_id: str, payload: Any) -> BaseMemoryEntry:
        if not isinstance(payload, str):
            raise ValueError(f"Stored memory '{memory_id}' is not text.")
        try:
            data = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Stored memory '{memory_id}' contains invalid JSON."
            ) from exc
        if not isinstance(data, dict) or data.get("id") != memory_id:
            raise ValueError(f"Stored memory '{memory_id}' has an invalid record.")
        return BaseMemoryEntry.from_dict(data)
