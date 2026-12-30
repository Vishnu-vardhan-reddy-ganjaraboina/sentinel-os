"""Process-local registry for experimental SQLite inode lock models.

This module is a design/test aid only. It derives file identity from open
descriptors and can retain a duplicate descriptor, but it does not perform OS
locking or implement a SQLite VFS.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from threading import RLock

from scripts.sqlite_lock_model import LockLevel, ProcessLockModel


@dataclass(frozen=True, slots=True)
class FileIdentity:
    """Stable identity tuple obtained from an already-open regular file."""

    device: int
    inode: int

    @classmethod
    def from_descriptor(cls, descriptor: int) -> FileIdentity:
        """Build identity from fstat() on an already-open regular file.

        The caller owns descriptor lifetime. This method does not retain or
        duplicate the descriptor and does not make its pathname safe.
        """
        if not isinstance(descriptor, int) or isinstance(descriptor, bool):
            raise TypeError("Descriptor must be an integer file descriptor")
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("Descriptor must refer to a regular file")
        return cls(device=metadata.st_dev, inode=metadata.st_ino)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.device, int)
            or isinstance(self.device, bool)
            or self.device < 0
        ):
            raise ValueError("Device identity must be a non-negative integer")
        if (
            not isinstance(self.inode, int)
            or isinstance(self.inode, bool)
            or self.inode <= 0
        ):
            raise ValueError("Inode identity must be a positive integer")


@dataclass(slots=True)
class _InodeEntry:
    locks: ProcessLockModel = field(default_factory=ProcessLockModel)
    connections: set[str] = field(default_factory=set)
    retained_descriptor: int | None = None


class InodeLockRegistry:
    """Group logical connection locks by an externally verified file identity.

    Callers must derive FileIdentity from fstat() on a safely opened file.
    This registry does not make pathname resolution safe and is not an OS lock
    coordinator. It exists to test the essential grouping rule: connections
    that refer to the same inode share one logical lock model, while distinct
    inodes do not interfere.
    """

    def __init__(self) -> None:
        self._entries: dict[FileIdentity, _InodeEntry] = {}
        self._mutex = RLock()
        self._owner_pid = os.getpid()
        self._shutdown_started = False
        if hasattr(os, "register_at_fork"):
            os.register_at_fork(after_in_child=self._close_inherited_descriptors)

    def _close_inherited_descriptors(self) -> None:
        """Close registry-owned duplicates in a fork child without locking."""
        # This callback runs in the child before ordinary Python code resumes.
        # Do not acquire the inherited mutex: another parent thread may have
        # held it at fork, leaving it permanently locked in the child.
        for entry in self._entries.values():
            descriptor = entry.retained_descriptor
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    # The child is abandoning this inherited registry anyway.
                    pass
                entry.retained_descriptor = None
        self._entries.clear()
        self._shutdown_started = True

    def attach(self, identity: FileIdentity, connection: str) -> None:
        """Register a connection against one verified file identity."""
        if not isinstance(identity, FileIdentity):
            raise TypeError("identity must be a FileIdentity")
        if not isinstance(connection, str) or not connection:
            raise ValueError("Connection identity must be a non-empty string")
        self._ensure_active()
        with self._mutex:
            self._ensure_not_shutdown()
            entry = self._entries.get(identity)
            if entry is not None and connection in entry.connections:
                raise ValueError("Connection is already attached to this file")
            if any(connection in other.connections for other in self._entries.values()):
                raise ValueError("Connection is already attached to another file")
            if entry is None:
                entry = _InodeEntry()
                self._entries[identity] = entry
            entry.connections.add(connection)

    def attach_descriptor(self, descriptor: int, connection: str) -> FileIdentity:
        """Attach a connection and retain one duplicate descriptor per inode.

        The duplicate pins the inode while any registry connection remains
        attached. It does not prevent other code from opening and closing the
        same inode, and therefore does not protect traditional POSIX locks
        from their process-associated close semantics.
        """
        if not isinstance(connection, str) or not connection:
            raise ValueError("Connection identity must be a non-empty string")
        self._ensure_active()
        identity = FileIdentity.from_descriptor(descriptor)
        retained = os.dup(descriptor)
        try:
            # Verify the duplicate still names the same inode before storing it.
            if FileIdentity.from_descriptor(retained) != identity:
                raise OSError("Descriptor identity changed while duplicating")
            with self._mutex:
                self._ensure_not_shutdown()
                entry = self._entries.get(identity)
                if entry is not None and connection in entry.connections:
                    raise ValueError("Connection is already attached to this file")
                if any(
                    connection in other.connections
                    for other in self._entries.values()
                ):
                    raise ValueError("Connection is already attached to another file")
                if entry is None:
                    entry = _InodeEntry(retained_descriptor=retained)
                    self._entries[identity] = entry
                    retained = -1
                elif entry.retained_descriptor is None:
                    entry.retained_descriptor = retained
                    retained = -1
                entry.connections.add(connection)
            return identity
        finally:
            if retained >= 0:
                os.close(retained)

    def acquire(
        self, identity: FileIdentity, connection: str, target: LockLevel
    ) -> bool:
        """Apply a logical transition for an attached connection."""
        self._ensure_active()
        with self._mutex:
            self._ensure_not_shutdown()
            entry = self._entry(identity, connection)
            return entry.locks.acquire(connection, target)

    def unlock(
        self, identity: FileIdentity, connection: str, target: LockLevel
    ) -> None:
        """Downgrade or release one attached connection."""
        self._ensure_active()
        with self._mutex:
            self._ensure_not_shutdown()
            self._entry(identity, connection).locks.unlock(connection, target)

    def detach(self, identity: FileIdentity, connection: str) -> None:
        """Release a connection's logical state and remove empty inode entry."""
        self._ensure_active()
        with self._mutex:
            self._ensure_not_shutdown()
            entry = self._entry(identity, connection)
            if len(entry.connections) == 1 and entry.retained_descriptor is not None:
                # Preserve the final connection and entry if close fails, so
                # callers can diagnose or retry cleanup without losing ownership.
                os.close(entry.retained_descriptor)
                entry.retained_descriptor = None
            entry.locks.close(connection)
            entry.connections.remove(connection)
            if not entry.connections:
                del self._entries[identity]

    def snapshot(self, identity: FileIdentity) -> dict[str, LockLevel]:
        """Return the current logical lock snapshot for one inode."""
        self._ensure_active()
        with self._mutex:
            self._ensure_not_shutdown()
            entry = self._entries.get(identity)
            return {} if entry is None else entry.locks.snapshot()

    def close(self) -> None:
        """Close retained descriptors and permanently shut down the registry."""
        self._ensure_process_owner()
        with self._mutex:
            self._shutdown_started = True
            errors: list[OSError] = []
            for entry in self._entries.values():
                descriptor = entry.retained_descriptor
                if descriptor is None:
                    continue
                try:
                    os.close(descriptor)
                except OSError as error:
                    errors.append(error)
                else:
                    entry.retained_descriptor = None
            if errors:
                raise errors[0]
            self._entries.clear()

    def _ensure_not_shutdown(self) -> None:
        if self._shutdown_started:
            raise RuntimeError("InodeLockRegistry is shutting down or closed")

    def _ensure_active(self) -> None:
        self._ensure_process_owner()
        self._ensure_not_shutdown()

    def _ensure_process_owner(self) -> None:
        """Reject use after fork; child processes must create a fresh registry."""
        if os.getpid() != self._owner_pid:
            raise RuntimeError(
                "InodeLockRegistry cannot be reused after fork; create a new registry"
            )

    def _entry(self, identity: FileIdentity, connection: str) -> _InodeEntry:
        if not isinstance(identity, FileIdentity):
            raise TypeError("identity must be a FileIdentity")
        if not isinstance(connection, str) or not connection:
            raise ValueError("Connection identity must be a non-empty string")
        entry = self._entries.get(identity)
        if entry is None or connection not in entry.connections:
            raise ValueError("Connection is not attached to this file identity")
        return entry
