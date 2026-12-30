"""Process-local logical model of SQLite rollback-journal lock compatibility.

This module is a deterministic design/test model only. It performs no OS file
locking and must never be used as a SQLite VFS or production lock manager.
"""

from __future__ import annotations

from enum import IntEnum
from threading import RLock


class LockLevel(IntEnum):
    """Logical SQLite database lock levels."""

    NONE = 0
    SHARED = 1
    RESERVED = 2
    PENDING = 3
    EXCLUSIVE = 4


class LockTransitionError(ValueError):
    """Raised when a connection requests an invalid lock transition."""


class ProcessLockModel:
    """Model lock compatibility among connections to one database identity.

    The model captures process-local compatibility only. Cross-process
    arbitration, inode identity, POSIX descriptor lifetime, and WAL shared
    memory are deliberately outside its contract.
    """

    def __init__(self) -> None:
        self._levels: dict[str, LockLevel] = {}
        self._mutex = RLock()

    def level(self, connection: str) -> LockLevel:
        """Return a connection's current logical lock level."""
        with self._mutex:
            return self._levels.get(connection, LockLevel.NONE)

    def acquire(self, connection: str, target: LockLevel) -> bool:
        """Attempt a legal upward lock transition; return False on conflict."""
        if not isinstance(connection, str) or not connection:
            raise ValueError("Connection identity must be a non-empty string")
        if not isinstance(target, LockLevel) or target not in {
            LockLevel.SHARED,
            LockLevel.RESERVED,
            LockLevel.PENDING,
            LockLevel.EXCLUSIVE,
        }:
            raise LockTransitionError("Acquire target must be a held lock level")

        with self._mutex:
            current = self._levels.get(connection, LockLevel.NONE)
            if target <= current:
                if target == current:
                    return True
                raise LockTransitionError("Acquire cannot downgrade a lock")
            if current == LockLevel.NONE and target != LockLevel.SHARED:
                raise LockTransitionError("A connection must acquire SHARED first")
            if current == LockLevel.SHARED and target not in {
                LockLevel.RESERVED,
                LockLevel.PENDING,
                LockLevel.EXCLUSIVE,
            }:
                raise LockTransitionError("Invalid transition from SHARED")
            if current == LockLevel.RESERVED and target not in {
                LockLevel.PENDING,
                LockLevel.EXCLUSIVE,
            }:
                raise LockTransitionError("Invalid transition from RESERVED")
            if target == LockLevel.EXCLUSIVE and current != LockLevel.PENDING:
                raise LockTransitionError("EXCLUSIVE requires a PENDING lock")
            if current == LockLevel.PENDING and target != LockLevel.EXCLUSIVE:
                raise LockTransitionError("PENDING can only upgrade to EXCLUSIVE")

            others = {
                owner: level
                for owner, level in self._levels.items()
                if owner != connection and level != LockLevel.NONE
            }

            if target == LockLevel.SHARED:
                conflict = any(
                    level >= LockLevel.PENDING for level in others.values()
                )
            elif target == LockLevel.RESERVED:
                conflict = any(
                    level >= LockLevel.RESERVED for level in others.values()
                )
            elif target == LockLevel.PENDING:
                conflict = any(
                    level >= LockLevel.RESERVED for level in others.values()
                )
            else:
                conflict = any(
                    level >= LockLevel.SHARED for level in others.values()
                )

            if conflict:
                return False
            self._levels[connection] = target
            return True

    def unlock(self, connection: str, target: LockLevel) -> None:
        """Downgrade to SHARED or release to NONE, matching xUnlock shape."""
        if not isinstance(connection, str) or not connection:
            raise ValueError("Connection identity must be a non-empty string")
        if not isinstance(target, LockLevel) or target not in {
            LockLevel.NONE,
            LockLevel.SHARED,
        }:
            raise LockTransitionError("Unlock target must be NONE or SHARED")
        with self._mutex:
            current = self._levels.get(connection, LockLevel.NONE)
            if target > current:
                raise LockTransitionError("Unlock cannot upgrade a lock")
            if target == LockLevel.NONE:
                self._levels.pop(connection, None)
            elif current == LockLevel.NONE:
                raise LockTransitionError("Cannot downgrade NONE to SHARED")
            else:
                self._levels[connection] = LockLevel.SHARED

    def check_reserved(self) -> bool:
        """Report whether any connection holds a RESERVED-or-higher lock."""
        with self._mutex:
            return any(level >= LockLevel.RESERVED for level in self._levels.values())

    def close(self, connection: str) -> None:
        """Release all logical locks held by a closing connection."""
        with self._mutex:
            self._levels.pop(connection, None)

    def snapshot(self) -> dict[str, LockLevel]:
        """Return a stable copy for assertions and diagnostics."""
        with self._mutex:
            return dict(self._levels)
