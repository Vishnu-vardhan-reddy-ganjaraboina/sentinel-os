"""
High-level service for the Sentinel Memory subsystem.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

from sentinel.memory.access import MemoryAccessMode
from sentinel.memory.constants import MemoryType
from sentinel.memory.encrypted_store import EncryptedStorageBackend
from sentinel.memory.interfaces import MemoryEntry
from sentinel.memory.manager import MemoryManager
from sentinel.memory.ownership import SYSTEM_OWNER_ID
from sentinel.memory.persistent_store import PersistentMemoryStore
from sentinel.security import os_keyring
from sentinel.security.session import SecuritySession
from sentinel.storage.backends.sqlite import SQLiteBackend


class MemoryService:
    """
    High-level service for memory operations.

    The service provides the public subsystem API while delegating
    memory management to MemoryManager.
    """

    def __init__(
        self,
        manager: MemoryManager | None = None,
        *,
        session_validator: Callable[[SecuritySession], bool] | None = None,
        access_mode: MemoryAccessMode = MemoryAccessMode.LOCAL_ONLY,
    ) -> None:
        self._manager = (
            manager
            if manager is not None
            else MemoryManager()
        )
        if not isinstance(access_mode, MemoryAccessMode):
            raise TypeError("access_mode must be a MemoryAccessMode.")
        self._session_validator = session_validator
        self._access_mode = access_mode

    @classmethod
    def with_security_manager(
        cls,
        security_manager: Any,
        manager: MemoryManager | None = None,
    ) -> MemoryService:
        """Create a service that requires live sessions for user-owned memory."""
        validator = getattr(security_manager, "is_active_session", None)
        if not callable(validator):
            raise TypeError("security_manager must validate active sessions.")
        return cls(
            manager,
            session_validator=validator,
            access_mode=MemoryAccessMode.SECURE,
        )

    @property
    def has_encrypted_persistent_storage(self) -> bool:
        """Whether the backing store is owner-aware persistent encrypted storage."""
        store = self._manager.store
        return (
            isinstance(store, PersistentMemoryStore)
            and isinstance(store.backend, EncryptedStorageBackend)
        )

    @property
    def access_mode(self) -> MemoryAccessMode:
        """Return the configured application-facing access mode."""
        return self._access_mode

    def _configure_access_mode(self, mode: MemoryAccessMode) -> None:
        """Apply a trusted composition-time access mode; secure cannot be downgraded."""
        if not isinstance(mode, MemoryAccessMode):
            raise TypeError("mode must be a MemoryAccessMode.")
        if (
            self._access_mode is MemoryAccessMode.SECURE
            and mode is MemoryAccessMode.LOCAL_ONLY
        ):
            raise ValueError(
                "A secure memory service cannot be downgraded to local-only."
            )
        self._access_mode = mode

    def _require_system_access(self) -> None:
        if self._access_mode is MemoryAccessMode.SECURE:
            raise PermissionError(
                "Unscoped system-memory access is disabled in secure mode. "
                "Use a validated session or a trusted maintenance boundary."
            )

    def bind_security_manager(self, security_manager: Any) -> None:
        """Bind the trusted session authority during application composition.

        Rebinding to a different authority is rejected to prevent a caller from
        swapping the validator after sessions have been issued.
        """
        validator = getattr(security_manager, "is_active_session", None)
        if not callable(validator):
            raise TypeError("security_manager must validate active sessions.")
        if self._session_validator is not None and self._session_validator != validator:
            # Bound method objects are recreated on attribute access; compare
            # their receiver and function rather than object identity.
            current_self = getattr(self._session_validator, "__self__", None)
            current_func = getattr(self._session_validator, "__func__", None)
            new_self = getattr(validator, "__self__", None)
            new_func = getattr(validator, "__func__", None)
            if current_self is not new_self or current_func is not new_func:
                raise ValueError(
                    "MemoryService is already bound to another security authority."
                )
        self._session_validator = validator

    def _owner_for_session(self, session: SecuritySession) -> str:
        """Resolve an owner only from a currently registered session."""
        if not isinstance(session, SecuritySession):
            raise PermissionError("A valid authenticated session is required.")
        validator = self._session_validator
        if validator is None or not validator(session):
            raise PermissionError("The memory session is invalid or revoked.")
        owner_id = session.identity.id
        if (
            not isinstance(owner_id, str)
            or not owner_id.strip()
            or owner_id == SYSTEM_OWNER_ID
        ):
            raise PermissionError("The session cannot access user memory.")
        return owner_id

    @classmethod
    def with_sqlite(cls, database: str | Path) -> MemoryService:
        """Create a memory service backed by durable SQLite storage."""
        backend = SQLiteBackend(database)
        manager = MemoryManager(store=PersistentMemoryStore(backend))
        return cls(manager)

    @classmethod
    def with_encrypted_sqlite(
        cls, database: str | Path, key: bytes | str
    ) -> MemoryService:
        """Create encrypted SQLite memory using an externally managed key."""
        EncryptedStorageBackend.validate_key(key)
        backend = SQLiteBackend(database)
        encrypted = EncryptedStorageBackend(backend, key)
        store = PersistentMemoryStore(encrypted)
        return cls(MemoryManager(store=store))

    @classmethod
    def with_keyring_encrypted_sqlite(
        cls,
        database: str | Path,
        *,
        service_name: str = "sentinel-os-memory-v1",
        username: str = "default",
    ) -> MemoryService:
        """Create encrypted memory using a key provisioned in the OS keyring.

        The key is never generated or persisted in application configuration.
        Provisioning is an explicit deployment step; missing credentials fail
        closed rather than silently creating an unrecoverable key.
        """
        if not isinstance(service_name, str) or not service_name.strip():
            raise ValueError("service_name must be a non-empty string.")
        if not isinstance(username, str) or not username.strip():
            raise ValueError("username must be a non-empty string.")
        try:
            import keyring
            keyring_backend = keyring.get_keyring()
        except Exception as exc:
            raise RuntimeError("The operating-system keyring is unavailable.") from exc
        os_keyring.require_supported_os_keyring_backend(keyring_backend)
        try:
            key = keyring.get_password(service_name, username)
        except Exception as exc:
            raise RuntimeError(
                "The operating-system keyring could not return the memory key."
            ) from exc
        if not isinstance(key, str) or not key.strip():
            raise RuntimeError(
                "Encrypted memory key is not provisioned in the operating-system "
                "keyring. Provision it before starting production Sentinel."
            )
        return cls.with_encrypted_sqlite(database, key)

    @property
    def manager(self) -> MemoryManager:
        """Return the manager only for legacy, system-only services.

        Session-bound services deliberately do not expose the owner-selecting
        manager to application/plugin callers. Trusted runtime composition uses
        the private accessor below for lifecycle management.
        """
        if (
            self._session_validator is not None
            or self._access_mode is MemoryAccessMode.SECURE
        ):
            raise PermissionError(
                "The raw memory manager is restricted on secure/session-bound services."
            )
        return self._manager

    def _trusted_manager(self) -> MemoryManager:
        """Internal composition hook; never expose to plugins or user code."""
        return self._manager

    def create(
        self,
        memory_id: str,
        content: Any,
        *,
        importance: int = 1,
        memory_type: MemoryType = MemoryType.WORKING,
        ttl: timedelta | None = None,
    ) -> MemoryEntry:
        """Create and store a memory entry."""
        self._require_system_access()
        return self._manager.create(
            memory_id=memory_id,
            content=content,
            importance=importance,
            memory_type=memory_type,
            ttl=ttl,
        )

    def upsert(
        self,
        memory_id: str,
        content: Any,
        *,
        importance: int = 1,
        memory_type: MemoryType = MemoryType.WORKING,
        ttl: timedelta | None = None,
    ) -> MemoryEntry:
        """Insert a memory entry or atomically replace an existing entry."""
        self._require_system_access()
        return self._manager.upsert(
            memory_id=memory_id,
            content=content,
            importance=importance,
            memory_type=memory_type,
            ttl=ttl,
        )

    def get(
        self,
        memory_id: str,
    ) -> MemoryEntry:
        """Retrieve a memory entry."""
        self._require_system_access()
        return self._manager.get(memory_id)

    def remove(
        self,
        memory_id: str,
    ) -> None:
        """Permanently remove a memory entry."""
        self._require_system_access()
        self._manager.remove(memory_id)

    def exists(
        self,
        memory_id: str,
    ) -> bool:
        """Return whether a memory exists."""
        self._require_system_access()
        return self._manager.exists(memory_id)

    def search(
        self,
        keyword: str,
    ) -> list[MemoryEntry]:
        """Search stored memories."""
        self._require_system_access()
        return self._manager.search(keyword)

    def archive(
        self,
        memory_id: str,
    ) -> MemoryEntry:
        """Archive a memory entry."""
        self._require_system_access()
        return self._manager.archive(memory_id)

    def delete(
        self,
        memory_id: str,
    ) -> MemoryEntry:
        """Mark a memory entry as deleted."""
        self._require_system_access()
        return self._manager.delete(memory_id)

    def clear(self) -> None:
        """Remove all stored memories."""
        self._require_system_access()
        self._manager.clear()

    # Session-scoped methods are the supported user-memory API. Legacy
    # methods above remain system-memory APIs for existing internal callers.
    def create_for_session(
        self,
        session: SecuritySession,
        memory_id: str,
        content: Any,
        *,
        importance: int = 1,
        memory_type: MemoryType = MemoryType.WORKING,
        ttl: timedelta | None = None,
    ) -> MemoryEntry:
        owner_id = self._owner_for_session(session)
        return self._manager.create(
            memory_id,
            content,
            importance=importance,
            memory_type=memory_type,
            ttl=ttl,
            owner_id=owner_id,
        )

    def upsert_for_session(
        self,
        session: SecuritySession,
        memory_id: str,
        content: Any,
        *,
        importance: int = 1,
        memory_type: MemoryType = MemoryType.WORKING,
        ttl: timedelta | None = None,
    ) -> MemoryEntry:
        owner_id = self._owner_for_session(session)
        return self._manager.upsert(
            memory_id,
            content,
            importance=importance,
            memory_type=memory_type,
            ttl=ttl,
            owner_id=owner_id,
        )

    def get_for_session(self, session: SecuritySession, memory_id: str) -> MemoryEntry:
        return self._manager.get(memory_id, owner_id=self._owner_for_session(session))

    def remove_for_session(self, session: SecuritySession, memory_id: str) -> None:
        self._manager.remove(memory_id, owner_id=self._owner_for_session(session))

    def exists_for_session(
        self, session: SecuritySession, memory_id: str
    ) -> bool:
        return self._manager.exists(
            memory_id, owner_id=self._owner_for_session(session)
        )

    def search_for_session(
        self, session: SecuritySession, keyword: str
    ) -> list[MemoryEntry]:
        return self._manager.search(
            keyword, owner_id=self._owner_for_session(session)
        )

    def archive_for_session(
        self, session: SecuritySession, memory_id: str
    ) -> MemoryEntry:
        return self._manager.archive(
            memory_id, owner_id=self._owner_for_session(session)
        )

    def delete_for_session(
        self, session: SecuritySession, memory_id: str
    ) -> MemoryEntry:
        return self._manager.delete(
            memory_id, owner_id=self._owner_for_session(session)
        )

    def clear_for_session(self, session: SecuritySession) -> None:
        self._manager.clear(owner_id=self._owner_for_session(session))

    def list_for_session(self, session: SecuritySession) -> list[MemoryEntry]:
        return self._manager.list(owner_id=self._owner_for_session(session))

    def initialize(self) -> None:
        """Initialize optional persistent storage resources."""
        self._manager.connect()

    def close(self) -> None:
        """Close optional persistent storage resources."""
        self._manager.close()

    def list(self) -> list[MemoryEntry]:
        """Return all stored memory entries."""
        self._require_system_access()
        return self._manager.list()

    def __len__(self) -> int:
        """Return the number of stored memories."""
        self._require_system_access()
        return len(self._manager)
