"""Authorization contracts for privileged memory maintenance operations."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sentinel.memory.lifecycle import RetentionPolicy
    from sentinel.memory.persistent_store import PersistentMemoryStore

from sentinel.memory.ownership import SYSTEM_OWNER_ID
from sentinel.security.action_policy import (
    ActionApproval,
    ActionOrigin,
    ActionPolicy,
    ActionRule,
    ActionType,
    ProposedAction,
)
from sentinel.security.constants import Role
from sentinel.security.session import SecuritySession


class MemoryMaintenanceOperation(StrEnum):
    """Stable operation identifiers used by memory maintenance policy rules."""

    BACKUP_DATABASE = "backup_database"
    RESTORE_DATABASE = "restore_database"
    COMPACT_DATABASE = "compact_database"
    APPLY_RETENTION = "apply_retention"
    MIGRATE_SCHEMA = "migrate_schema"
    EXPORT_OWNER = "export_owner"
    IMPORT_OWNER = "import_owner"
    CLEAR_SYSTEM = "clear_system"

    @property
    def policy_operation(self) -> str:
        return f"memory.maintenance.{self.value}"

    @property
    def is_system_scoped(self) -> bool:
        return self not in {
            MemoryMaintenanceOperation.EXPORT_OWNER,
            MemoryMaintenanceOperation.IMPORT_OWNER,
        }


class MemoryMaintenanceAuthorizer:
    """Bind maintenance policy decisions to a live session and owner scope.

    This class deliberately performs authorization only. It does not expose
    storage paths or execute maintenance side effects; those belong to the
    maintenance service that will consume these contracts.
    """

    def __init__(self, policy: ActionPolicy) -> None:
        if not isinstance(policy, ActionPolicy):
            raise TypeError("policy must be an ActionPolicy")
        self._policy = policy
        self._security = policy.security

    @property
    def policy(self) -> ActionPolicy:
        """Return the trusted policy configured for maintenance operations."""
        return self._policy

    def authorize(
        self,
        session: SecuritySession,
        operation: MemoryMaintenanceOperation,
        *,
        owner_id: str | None = None,
        approval: ActionApproval | None = None,
    ) -> ActionRule:
        """Authorize one operation and return its matched policy rule."""
        _action, rule = self.authorize_with_action(
            session, operation, owner_id=owner_id, approval=approval
        )
        return rule

    def authorize_with_action(
        self,
        session: SecuritySession,
        operation: MemoryMaintenanceOperation,
        *,
        owner_id: str | None = None,
        approval: ActionApproval | None = None,
        target_fingerprint: str | None = None,
    ) -> tuple[ProposedAction, ActionRule]:
        """Authorize and return the exact proposal for outcome correlation."""
        """Authorize one operation for the session's owner or system scope.

        Database-wide operations are always system-scoped. Owner export/import
        can only target the authenticated session's own owner namespace.
        ActionPolicy supplies permission checks, exact rule matching, approval
        consumption for high/critical rules, and fail-closed audit recording.
        """
        if not isinstance(session, SecuritySession):
            raise PermissionError("An active authenticated session is required.")
        if not self._security.is_active_session(session):
            raise PermissionError("An active authenticated session is required.")
        if not self._security.is_registered_identity(session.identity):
            raise PermissionError("A registered authenticated identity is required.")
        if not isinstance(operation, MemoryMaintenanceOperation):
            raise TypeError("operation must be a MemoryMaintenanceOperation")

        if operation.is_system_scoped:
            if not session.identity.roles.intersection({Role.ADMIN, Role.SYSTEM}):
                raise PermissionError(
                    "System maintenance requires an administrator identity."
                )
            if owner_id not in (None, SYSTEM_OWNER_ID):
                raise PermissionError("System maintenance cannot target a user owner.")
            resolved_owner = SYSTEM_OWNER_ID
            scope = "system"
        else:
            resolved_owner = session.identity.id if owner_id is None else owner_id
            if not isinstance(resolved_owner, str) or not resolved_owner.strip():
                raise ValueError("owner_id must be a non-empty string")
            if resolved_owner != session.identity.id:
                raise PermissionError("Memory maintenance is restricted to its owner.")
            scope = "owner"

        action = ProposedAction(
            principal_id=session.identity.id,
            action_type=ActionType.WORKFLOW,
            operation=operation.policy_operation,
            resource=(
                "memory:system"
                if scope == "system"
                else f"memory:owner:{resolved_owner}"
            ),
            origin=ActionOrigin.USER,
            arguments={
                "owner_id": resolved_owner,
                "scope": scope,
                **(
                    {"target_fingerprint": target_fingerprint}
                    if target_fingerprint is not None
                    else {}
                ),
            },
        )
        rule = self._policy.authorize(
            session.identity, action, approval=approval
        )
        return action, rule


class MemoryMaintenanceService:
    """Session-authorized SQLite backup and restore operations.

    Destinations are created atomically and are never overwritten. Filesystem
    paths are represented in policy proposals only by SHA-256 fingerprints.
    """

    def __init__(self, authorizer: MemoryMaintenanceAuthorizer) -> None:
        if not isinstance(authorizer, MemoryMaintenanceAuthorizer):
            raise TypeError("authorizer must be a MemoryMaintenanceAuthorizer")
        self._authorizer = authorizer

    @staticmethod
    def _path(value: str | Path, name: str) -> Path:
        if not isinstance(value, (str, Path)):
            raise TypeError(f"{name} must be a path")
        path = Path(value).expanduser().resolve()
        if not path.name or path == path.parent:
            raise ValueError(f"{name} must identify a file")
        return path

    @staticmethod
    def _fingerprint(*paths: Path) -> str:
        encoded = "\0".join(str(path) for path in paths).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _validate_database(path: Path) -> None:
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        try:
            if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise RuntimeError("SQLite integrity validation failed")
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(storage)")
            }
            if "storage" not in tables or not {"key", "value"}.issubset(columns):
                raise RuntimeError("Not a compatible Sentinel storage database")
        finally:
            connection.close()

    @staticmethod
    def _temporary_path(destination: Path) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(
            prefix=f".{destination.name}.",
            suffix=".maintenance-tmp",
            dir=destination.parent,
        )
        os.close(descriptor)
        os.unlink(name)
        return Path(name)

    @staticmethod
    def _publish_without_overwrite(staged: Path, destination: Path) -> None:
        try:
            os.link(staged, destination)
        except FileExistsError as exc:
            raise FileExistsError(
                f"Maintenance destination already exists: {destination.name}"
            ) from exc
        finally:
            staged.unlink(missing_ok=True)

    def backup_database(
        self,
        session: SecuritySession,
        database: str | Path,
        destination: str | Path,
        *,
        approval: ActionApproval | None = None,
    ) -> Path:
        """Create an integrity-checked backup without overwriting a file."""
        from sentinel.memory.lifecycle import MemoryLifecycle

        source = self._path(database, "database")
        target = self._path(destination, "destination")
        if source == target:
            raise ValueError("backup destination must differ from source")
        if not source.is_file():
            raise FileNotFoundError("Source memory database does not exist")
        action, _rule = self._authorizer.authorize_with_action(
            session,
            MemoryMaintenanceOperation.BACKUP_DATABASE,
            target_fingerprint=self._fingerprint(source, target),
            approval=approval,
        )
        staged = self._temporary_path(target)
        try:
            MemoryLifecycle.backup(source, staged)
            self._validate_database(staged)
            self._publish_without_overwrite(staged, target)
        except Exception:
            staged.unlink(missing_ok=True)
            self._authorizer.policy.record_outcome(
                session.identity,
                action,
                succeeded=False,
                detail="execution_failed",
                approval=approval,
            )
            raise
        self._authorizer.policy.record_outcome(
            session.identity,
            action,
            succeeded=True,
            detail="completed",
            approval=approval,
        )
        return target

    def restore_database(
        self,
        session: SecuritySession,
        backup: str | Path,
        destination: str | Path,
        *,
        approval: ActionApproval | None = None,
    ) -> Path:
        """Restore a validated backup to a new destination, never overwriting."""
        from sentinel.memory.lifecycle import MemoryLifecycle

        source = self._path(backup, "backup")
        target = self._path(destination, "destination")
        if source == target:
            raise ValueError("backup must differ from restore destination")
        if not source.is_file():
            raise FileNotFoundError("Memory backup does not exist")
        action, _rule = self._authorizer.authorize_with_action(
            session,
            MemoryMaintenanceOperation.RESTORE_DATABASE,
            target_fingerprint=self._fingerprint(source, target),
            approval=approval,
        )
        staged = self._temporary_path(target)
        try:
            MemoryLifecycle.restore(source, staged)
            self._validate_database(staged)
            self._publish_without_overwrite(staged, target)
        except Exception:
            staged.unlink(missing_ok=True)
            self._authorizer.policy.record_outcome(
                session.identity,
                action,
                succeeded=False,
                detail="execution_failed",
                approval=approval,
            )
            raise
        self._authorizer.policy.record_outcome(
            session.identity,
            action,
            succeeded=True,
            detail="completed",
            approval=approval,
        )
        return target

    def compact_database(
        self,
        session: SecuritySession,
        database: str | Path,
        *,
        approval: ActionApproval | None = None,
    ) -> None:
        """Compact a system memory database under audited authorization."""
        from sentinel.memory.lifecycle import MemoryLifecycle

        target = self._path(database, "database")
        if not target.is_file():
            raise FileNotFoundError("Memory database does not exist")
        action, _rule = self._authorizer.authorize_with_action(
            session,
            MemoryMaintenanceOperation.COMPACT_DATABASE,
            target_fingerprint=self._fingerprint(target),
            approval=approval,
        )
        try:
            MemoryLifecycle.compact_sqlite(target)
            self._validate_database(target)
        except Exception:
            self._authorizer.policy.record_outcome(
                session.identity,
                action,
                succeeded=False,
                detail="execution_failed",
                approval=approval,
            )
            raise
        self._authorizer.policy.record_outcome(
            session.identity,
            action,
            succeeded=True,
            detail="completed",
            approval=approval,
        )

    def migrate_schema(
        self,
        session: SecuritySession,
        store: PersistentMemoryStore,
        *,
        approval: ActionApproval | None = None,
    ) -> int:
        """Run the idempotent schema migration as audited system maintenance."""
        from sentinel.memory.lifecycle import MemoryLifecycle
        from sentinel.memory.persistent_store import PersistentMemoryStore

        if not isinstance(store, PersistentMemoryStore):
            raise TypeError("store must be a PersistentMemoryStore")
        backend_path = getattr(store.backend, "_database", None)
        fingerprint = self._fingerprint(Path(backend_path)) if backend_path else None
        action, _rule = self._authorizer.authorize_with_action(
            session,
            MemoryMaintenanceOperation.MIGRATE_SCHEMA,
            target_fingerprint=fingerprint,
            approval=approval,
        )
        try:
            result = MemoryLifecycle(store).migrate()
        except Exception:
            self._authorizer.policy.record_outcome(
                session.identity,
                action,
                succeeded=False,
                detail="execution_failed",
                approval=approval,
            )
            raise
        self._authorizer.policy.record_outcome(
            session.identity,
            action,
            succeeded=True,
            detail="completed",
            approval=approval,
        )
        return result

    def apply_retention(
        self,
        session: SecuritySession,
        store: PersistentMemoryStore,
        policy: RetentionPolicy,
        *,
        now: datetime | None = None,
        approval: ActionApproval | None = None,
    ) -> int:
        """Apply system-wide retention under audited authorization."""
        from sentinel.memory.lifecycle import MemoryLifecycle, RetentionPolicy
        from sentinel.memory.persistent_store import PersistentMemoryStore

        if not isinstance(store, PersistentMemoryStore):
            raise TypeError("store must be a PersistentMemoryStore")
        if not isinstance(policy, RetentionPolicy):
            raise TypeError("policy must be a RetentionPolicy")
        backend_path = getattr(store.backend, "_database", None)
        fingerprint = self._fingerprint(Path(backend_path)) if backend_path else None
        action, _rule = self._authorizer.authorize_with_action(
            session,
            MemoryMaintenanceOperation.APPLY_RETENTION,
            target_fingerprint=fingerprint,
            approval=approval,
        )
        try:
            result = MemoryLifecycle(store).apply_retention(policy, now=now)
        except Exception:
            self._authorizer.policy.record_outcome(
                session.identity,
                action,
                succeeded=False,
                detail="execution_failed",
                approval=approval,
            )
            raise
        self._authorizer.policy.record_outcome(
            session.identity,
            action,
            succeeded=True,
            detail="completed",
            approval=approval,
        )
        return result
