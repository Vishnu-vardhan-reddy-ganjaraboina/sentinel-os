"""Authorization contracts for privileged memory maintenance operations."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import stat
import tempfile
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast

if TYPE_CHECKING:
    from sentinel.memory.lifecycle import RetentionPolicy
    from sentinel.memory.persistent_store import PersistentMemoryStore

from sentinel.memory.entry import BaseMemoryEntry
from sentinel.memory.export_crypto import (
    decrypt_owner_export,
    encrypt_owner_export,
)
from sentinel.memory.ownership import (
    SYSTEM_OWNER_ID,
    MemoryOwnershipStatus,
    MemoryOwnerType,
)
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
from sentinel.storage.interfaces import StorageBackend


class _GuardedMaintenanceBackend(Protocol):
    '''Optional backend capability required for privileged retention.'''

    def maintenance_identity(self) -> str: ...

    def maintenance_guard(self) -> AbstractContextManager[str]: ...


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

    def prepare_action(
        self,
        session: SecuritySession,
        operation: MemoryMaintenanceOperation,
        *,
        owner_id: str | None = None,
        target_fingerprint: str | None = None,
    ) -> ProposedAction:
        """Build an immutable, session-bound proposal without authorizing it.

        Callers may submit this exact proposal to ActionPolicy.request_approval.
        The same proposal must be reconstructed at execution time so approval
        remains bound to the principal, scope, operation, and target.
        """
        if not isinstance(session, SecuritySession):
            raise PermissionError("An active authenticated session is required.")
        if not self._security.is_active_session(session):
            raise PermissionError("An active authenticated session is required.")
        if not self._security.is_registered_identity(session.identity):
            raise PermissionError("A registered authenticated identity is required.")
        if not isinstance(operation, MemoryMaintenanceOperation):
            raise TypeError("operation must be a MemoryMaintenanceOperation")
        if target_fingerprint is not None and (
            not isinstance(target_fingerprint, str) or not target_fingerprint.strip()
        ):
            raise ValueError("target_fingerprint must be a non-empty string")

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

        return ProposedAction(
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
        action = self.prepare_action(
            session,
            operation,
            owner_id=owner_id,
            target_fingerprint=target_fingerprint,
        )
        rule = self._policy.authorize(session.identity, action, approval=approval)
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
        """Build a lexical absolute file path without following reparse points."""
        if not isinstance(value, (str, Path)):
            raise TypeError(f"{name} must be a path")
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        path = Path(os.path.abspath(path))
        if not path.name or path == path.parent:
            raise ValueError(f"{name} must identify a file")

        current = Path(path.parts[0])
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
        for part in path.parts[1:]:
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ValueError(
                    f"{name} path contains a component that cannot be inspected"
                ) from exc
            if stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & reparse_flag
            ):
                raise ValueError(
                    f"{name} path must not contain symlinks or reparse points"
                )
            if current != path and not stat.S_ISDIR(info.st_mode):
                raise ValueError(
                    f"{name} path parent components must be directories"
                )
        return path

    @staticmethod
    def _database_path(store: PersistentMemoryStore) -> Path:
        """Resolve the underlying SQLite file through trusted storage wrappers."""
        from sentinel.memory.persistent_store import PersistentMemoryStore

        if not isinstance(store, PersistentMemoryStore):
            raise TypeError("store must be a PersistentMemoryStore")
        backend: object | None = store.backend
        visited: set[int] = set()
        while backend is not None:
            marker = id(backend)
            if marker in visited:
                raise TypeError("Storage backend wrapper chain contains a cycle")
            visited.add(marker)
            database = getattr(backend, "_database", None)
            if isinstance(database, (str, Path)):
                path = MemoryMaintenanceService._path(database, "database")
                if not path.is_file():
                    raise FileNotFoundError(
                        "The underlying SQLite memory database does not exist"
                    )
                return path
            backend = getattr(backend, "backend", None)
        raise TypeError(
            "Memory maintenance requires a SQLite-backed store "
            "with a resolvable database path"
        )

    @staticmethod
    def _maintenance_backend(
        store: PersistentMemoryStore,
    ) -> _GuardedMaintenanceBackend:
        'Find the wrapped backend exposing guarded maintenance.'
        backend: object | None = store.backend
        visited: set[int] = set()
        while backend is not None:
            marker = id(backend)
            if marker in visited:
                raise TypeError("Storage backend wrapper chain contains a cycle")
            visited.add(marker)
            identity = getattr(backend, "maintenance_identity", None)
            guard = getattr(backend, "maintenance_guard", None)
            if callable(identity) and callable(guard):
                return cast(_GuardedMaintenanceBackend, backend)
            backend = getattr(backend, "backend", None)
        raise TypeError("Memory maintenance requires guarded database identity")

    @staticmethod
    def _database_fingerprint(database: Path) -> str:
        """Bind a database path to the current filesystem object at that path."""
        stat = database.stat()
        identity = f"{database}\\0{stat.st_dev}\\0{stat.st_ino}".encode()
        return hashlib.sha256(identity).hexdigest()

    @staticmethod
    def _retention_fingerprint(
        database: Path,
        policy: RetentionPolicy,
        effective_now: datetime,
        database_identity: str | None = None,
    ) -> str:
        """Bind approval to the database target and every retention parameter."""
        payload = {
            "database": str(database),
            "database_object": (
                database_identity if database_identity is not None
                else MemoryMaintenanceService._database_fingerprint(database)
            ),
            "max_age_seconds": (
                None
                if policy.max_age is None
                else policy.max_age.total_seconds()
            ),
            "purge_archived_after_seconds": (
                None
                if policy.purge_archived_after is None
                else policy.purge_archived_after.total_seconds()
            ),
            "purge_deleted_after_seconds": (
                None
                if policy.purge_deleted_after is None
                else policy.purge_deleted_after.total_seconds()
            ),
            "effective_now": effective_now.isoformat(),
        }
        encoded = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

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
    def _temporary_path(
        destination: Path, *, reserve_empty: bool = True
    ) -> Path:
        destination = MemoryMaintenanceService._path(destination, "destination")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination = MemoryMaintenanceService._path(destination, "destination")
        staging_directory = Path(
            tempfile.mkdtemp(
                prefix=f".{destination.name}.",
                suffix=".maintenance-staging",
                dir=destination.parent,
            )
        )
        try:
            descriptor, name = tempfile.mkstemp(
                prefix="payload-",
                suffix=".tmp",
                dir=staging_directory,
            )
            # SQLite creates its destination by pathname and requires the
            # name to be absent. Other callers retain the exclusive file.
            os.close(descriptor)
            if not reserve_empty:
                Path(name).unlink()
            return Path(name)
        except Exception:
            staging_directory.rmdir()
            raise

    @staticmethod
    def _cleanup_temporary(staged: Path) -> None:
        staged.unlink(missing_ok=True)
        try:
            staged.parent.rmdir()
        except OSError:
            pass

    @staticmethod
    def _publish_without_overwrite(staged: Path, destination: Path) -> None:
        try:
            if os.name == "nt":
                # Windows rename is atomic on the same volume and, unlike
                # os.replace, fails if the destination already exists. The
                # staged file is created beside the destination.
                os.rename(staged, destination)
            else:
                # A hard link provides atomic no-overwrite publication on
                # POSIX filesystems. The temporary name is removed below.
                os.link(staged, destination)
        except FileExistsError as exc:
            raise FileExistsError(
                f"Maintenance destination already exists: {destination.name}"
            ) from exc
        finally:
            MemoryMaintenanceService._cleanup_temporary(staged)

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
        staged = self._temporary_path(target, reserve_empty=False)
        try:
            MemoryLifecycle.backup(source, staged)
            self._validate_database(staged)
            self._publish_without_overwrite(staged, target)
        except Exception:
            self._cleanup_temporary(staged)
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
        try:
            # MemoryLifecycle.restore already stages, validates, and publishes
            # atomically without overwriting. Avoid a second staging layer.
            MemoryLifecycle.restore(source, target)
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
        database_path = self._database_path(store)
        fingerprint = self._database_fingerprint(database_path)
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

    def prepare_retention_action(
        self,
        session: SecuritySession,
        store: PersistentMemoryStore,
        policy: RetentionPolicy,
        *,
        now: datetime,
    ) -> ProposedAction:
        """Prepare the exact retention proposal for an approval request.

        The caller must pass this same timezone-aware instant to apply_retention.
        """
        from sentinel.memory.lifecycle import RetentionPolicy
        from sentinel.memory.persistent_store import PersistentMemoryStore

        if not isinstance(store, PersistentMemoryStore):
            raise TypeError("store must be a PersistentMemoryStore")
        if not isinstance(policy, RetentionPolicy):
            raise TypeError("policy must be a RetentionPolicy")
        if not isinstance(now, datetime) or now.tzinfo is None:
            raise ValueError("now must be a timezone-aware datetime")
        effective_now = now.astimezone(UTC)
        database_path = self._database_path(store)
        backend = self._maintenance_backend(store)
        database_identity = backend.maintenance_identity()
        fingerprint = self._retention_fingerprint(
            database_path, policy, effective_now, database_identity
        )
        return self._authorizer.prepare_action(
            session,
            MemoryMaintenanceOperation.APPLY_RETENTION,
            target_fingerprint=fingerprint,
        )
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
        database_path = self._database_path(store)
        backend = self._maintenance_backend(store)
        effective_now = now if now is not None else datetime.now(UTC)
        if effective_now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        effective_now = effective_now.astimezone(UTC)

        # Keep the re-entrant backend lock through approval, retention, and audit.
        with backend.maintenance_guard() as database_identity:
            fingerprint = self._retention_fingerprint(
                database_path, policy, effective_now, database_identity
            )
            action, _rule = self._authorizer.authorize_with_action(
                session,
                MemoryMaintenanceOperation.APPLY_RETENTION,
                target_fingerprint=fingerprint,
                approval=approval,
            )
            try:
                result = MemoryLifecycle(store).apply_retention(
                    policy, now=effective_now
                )
            except Exception:
                self._authorizer.policy.record_outcome(
                    session.identity, action, succeeded=False,
                    detail="execution_failed", approval=approval,
                )
                raise
            self._authorizer.policy.record_outcome(
                session.identity, action, succeeded=True,
                detail="completed", approval=approval,
            )
            return result


    _OWNER_EXPORT_FORMAT = "sentinel-owner-memory"
    _OWNER_EXPORT_VERSION = 1
    _OWNER_EXPORT_MAX_BYTES = 64 * 1024 * 1024
    _OWNER_EXPORT_MAX_RECORDS = 100_000

    _OWNER_IMPORT_RECEIPT_PREFIX = "sentinel:memory:owner-import:v1:"

    @classmethod
    def _owner_import_receipt_key(cls, fingerprint: str) -> str:
        return cls._OWNER_IMPORT_RECEIPT_PREFIX + fingerprint

    @classmethod
    def _read_owner_import_receipt(
        cls,
        backend: StorageBackend,
        key: str,
        owner_id: str,
        fingerprint: str,
        expected_count: int,
    ) -> int | None:
        if not backend.exists(key):
            return None

        raw = backend.get(key)

        if not isinstance(raw, str):
            raise ValueError("Owner import receipt is invalid.")

        try:
            receipt = json.loads(
                raw,
                object_pairs_hook=cls._reject_duplicate_json_keys,
            )
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("Owner import receipt is invalid.") from exc

        if (
            not isinstance(receipt, dict)
            or set(receipt) != {
                "version", "owner_id", "fingerprint", "record_count"
            }
            or isinstance(receipt["version"], bool)
            or not isinstance(receipt["version"], int)
            or receipt["version"] != 1
            or receipt["owner_id"] != owner_id
            or receipt["fingerprint"] != fingerprint
            or isinstance(receipt["record_count"], bool)
            or not isinstance(receipt["record_count"], int)
            or receipt["record_count"] < 0
            or receipt["record_count"] != expected_count
        ):
            raise ValueError(
                "Owner import receipt does not match this operation."
            )

        return receipt["record_count"]

    @staticmethod
    def _owner_document_bytes(document: dict[str, object]) -> bytes:
        return json.dumps(
            document,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")

    @classmethod
    def _owner_export_records(
        cls,
        store: PersistentMemoryStore,
        owner_id: str,
    ) -> list[dict[str, object]]:
        entries = store.list_for_owner(owner_id)
        if len(entries) > cls._OWNER_EXPORT_MAX_RECORDS:
            raise ValueError("Owner memory export exceeds the record limit.")

        records: list[dict[str, object]] = []
        seen: set[str] = set()

        for entry in entries:
            if not isinstance(entry, BaseMemoryEntry):
                raise TypeError("Owner export encountered an unsupported entry.")
            if (
                entry.owner_id != owner_id
                or entry.owner_type is not MemoryOwnerType.USER
                or entry.ownership_status is not MemoryOwnershipStatus.ASSIGNED
            ):
                raise PermissionError(
                    "Owner export encountered invalid ownership metadata."
                )
            if entry.id in seen:
                raise ValueError("Owner export contains duplicate memory IDs.")
            seen.add(entry.id)
            records.append(entry.to_dict())

        return records

    @classmethod
    def _owner_export_document(
        cls,
        owner_id: str,
        records: list[dict[str, object]],
    ) -> bytes:
        body: dict[str, object] = {
            "format": cls._OWNER_EXPORT_FORMAT,
            "version": cls._OWNER_EXPORT_VERSION,
            "owner_id": owner_id,
            "exported_at": datetime.now(UTC).isoformat(),
            "records": records,
        }
        digest = hashlib.sha256(cls._owner_document_bytes(body)).hexdigest()
        envelope = {**body, "sha256": digest}
        result = cls._owner_document_bytes(envelope)
        if len(result) > cls._OWNER_EXPORT_MAX_BYTES:
            raise ValueError("Owner memory export exceeds the file size limit.")
        return result

    @staticmethod
    def _owner_target_fingerprint(
        database_identity: str,
        file_path: Path,
        content_digest: str,
    ) -> str:
        payload = json.dumps(
            {
                "database_identity": database_identity,
                "file_path": str(file_path),
                "content_digest": content_digest,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    @classmethod
    def _read_owner_import(cls, source: Path) -> tuple[bytes, str]:
        source = cls._path(source, "source")
        parent_before = source.parent.lstat()
        if not stat.S_ISDIR(parent_before.st_mode):
            raise ValueError("Owner memory import parent must be a directory.")
        parent_identity = (parent_before.st_dev, parent_before.st_ino)
        try:
            before = source.lstat()
        except FileNotFoundError:
            raise FileNotFoundError(
                "Owner memory import file does not exist."
            ) from None
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
        if stat.S_ISLNK(before.st_mode) or (
            getattr(before, "st_file_attributes", 0) & reparse_flag
        ):
            raise ValueError(
                "Owner memory import source must not be a symlink or reparse point."
            )
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("Owner memory import source must be a regular file.")

        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(source, flags)
        try:
            opened = os.fstat(descriptor)
            if (
                not stat.S_ISREG(opened.st_mode)
                or (before.st_dev, before.st_ino)
                != (opened.st_dev, opened.st_ino)
            ):
                raise ValueError("Owner memory import source changed while opening.")
            with os.fdopen(descriptor, "rb", closefd=False) as handle:
                raw = handle.read(cls._OWNER_EXPORT_MAX_BYTES + 1)
            after = source.lstat()
            parent_after = source.parent.lstat()
            if (
                stat.S_ISLNK(after.st_mode)
                or getattr(after, "st_file_attributes", 0) & reparse_flag
                or (opened.st_dev, opened.st_ino)
                != (after.st_dev, after.st_ino)
            ):
                raise ValueError("Owner memory import source changed while reading.")
            if (
                not stat.S_ISDIR(parent_after.st_mode)
                or (parent_after.st_dev, parent_after.st_ino) != parent_identity
            ):
                raise ValueError(
                    "Owner memory import parent changed while reading."
                )
        finally:
            os.close(descriptor)

        if len(raw) > cls._OWNER_EXPORT_MAX_BYTES:
            raise ValueError("Owner memory import exceeds the file size limit.")
        return raw, hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _reject_duplicate_json_keys(
        pairs: list[tuple[str, object]],
    ) -> dict[str, object]:
        """Reject ambiguous JSON objects instead of silently keeping the last key."""
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(
                    "Owner memory import contains duplicate JSON object keys."
                )
            result[key] = value
        return result

    @classmethod
    def _validate_owner_import(
        cls,
        raw: bytes,
        owner_id: str,
    ) -> list[BaseMemoryEntry]:
        try:
            envelope = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=cls._reject_duplicate_json_keys,
            )
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Owner memory import is not valid UTF-8 JSON.") from exc

        expected_keys = {
            "format", "version", "owner_id", "exported_at", "records", "sha256"
        }
        if not isinstance(envelope, dict) or set(envelope) != expected_keys:
            raise ValueError("Owner memory import envelope is invalid.")

        if envelope["format"] != cls._OWNER_EXPORT_FORMAT:
            raise ValueError("Unsupported owner memory export format.")
        if (
            isinstance(envelope["version"], bool)
            or not isinstance(envelope["version"], int)
            or envelope["version"] != cls._OWNER_EXPORT_VERSION
        ):
            raise ValueError("Unsupported owner memory export version.")
        if envelope["owner_id"] != owner_id:
            raise PermissionError("Import file belongs to a different owner.")

        exported_at = envelope["exported_at"]
        if not isinstance(exported_at, str):
            raise ValueError("Owner memory export timestamp is invalid.")
        try:
            timestamp = datetime.fromisoformat(exported_at)
        except ValueError as exc:
            raise ValueError("Owner memory export timestamp is invalid.") from exc
        if timestamp.tzinfo is None:
            raise ValueError("Owner memory export timestamp must include a timezone.")

        records = envelope["records"]
        if not isinstance(records, list):
            raise ValueError("Owner memory export records must be a list.")
        if len(records) > cls._OWNER_EXPORT_MAX_RECORDS:
            raise ValueError("Owner memory import exceeds the record limit.")

        supplied_digest = envelope["sha256"]
        if not isinstance(supplied_digest, str):
            raise ValueError("Owner memory export digest is invalid.")

        body = {key: value for key, value in envelope.items() if key != "sha256"}
        expected_digest = hashlib.sha256(cls._owner_document_bytes(body)).hexdigest()
        if not hmac.compare_digest(supplied_digest, expected_digest):
            raise ValueError("Owner memory export integrity check failed.")

        entries: list[BaseMemoryEntry] = []
        seen: set[str] = set()

        for record in records:
            if not isinstance(record, dict):
                raise ValueError("Owner memory export contains an invalid record.")
            entry = BaseMemoryEntry.from_dict(record)
            if (
                entry.owner_id != owner_id
                or entry.owner_type is not MemoryOwnerType.USER
                or entry.ownership_status is not MemoryOwnershipStatus.ASSIGNED
            ):
                raise PermissionError(
                    "Import contains memory ownership metadata that does not match "
                    "the authenticated owner."
                )
            if entry.id in seen:
                raise ValueError("Owner memory import contains duplicate IDs.")
            seen.add(entry.id)
            entries.append(entry)

        return entries

    def prepare_export_owner_action(
        self,
        session: SecuritySession,
        store: PersistentMemoryStore,
        destination: str | Path,
    ) -> ProposedAction:
        """Prepare approval for this owner's exact export snapshot and destination."""
        from sentinel.memory.persistent_store import PersistentMemoryStore
        if not isinstance(store, PersistentMemoryStore):
            raise TypeError("store must be a PersistentMemoryStore")
        owner_id = session.identity.id
        self._authorizer.prepare_action(
            session, MemoryMaintenanceOperation.EXPORT_OWNER, owner_id=owner_id
        )
        target = self._path(destination, "destination")
        self._database_path(store)
        backend = self._maintenance_backend(store)

        with backend.maintenance_guard() as identity:
            records = self._owner_export_records(store, owner_id)
            snapshot = self._owner_document_bytes(
                {"owner_id": owner_id, "records": records}
            )
            fingerprint = self._owner_target_fingerprint(
                identity, target, hashlib.sha256(snapshot).hexdigest()
            )
            return self._authorizer.prepare_action(
                session,
                MemoryMaintenanceOperation.EXPORT_OWNER,
                owner_id=owner_id,
                target_fingerprint=fingerprint,
            )

    def export_owner(
        self,
        session: SecuritySession,
        store: PersistentMemoryStore,
        destination: str | Path,
        *,
        passphrase: str | None = None,
        approval: ActionApproval | None = None,
    ) -> Path:
        """Export this owner's assigned memories, optionally encrypted.

        A passphrase requests portable authenticated encryption. Omitting it
        preserves the version-1 plaintext JSON format for backwards compatibility.
        """
        from sentinel.memory.persistent_store import PersistentMemoryStore
        if not isinstance(store, PersistentMemoryStore):
            raise TypeError("store must be a PersistentMemoryStore")
        owner_id = session.identity.id
        self._authorizer.prepare_action(
            session, MemoryMaintenanceOperation.EXPORT_OWNER, owner_id=owner_id
        )
        target = self._path(destination, "destination")
        self._database_path(store)
        backend = self._maintenance_backend(store)

        with backend.maintenance_guard() as identity:
            records = self._owner_export_records(store, owner_id)
            snapshot = self._owner_document_bytes(
                {"owner_id": owner_id, "records": records}
            )
            fingerprint = self._owner_target_fingerprint(
                identity, target, hashlib.sha256(snapshot).hexdigest()
            )
            action, _rule = self._authorizer.authorize_with_action(
                session,
                MemoryMaintenanceOperation.EXPORT_OWNER,
                owner_id=owner_id,
                target_fingerprint=fingerprint,
                approval=approval,
            )
            staged: Path | None = None
            try:
                document = self._owner_export_document(owner_id, records)
                if passphrase is not None:
                    document = encrypt_owner_export(document, passphrase)
                staged = self._temporary_path(target)
                parent_before = target.parent.lstat()
                if not stat.S_ISDIR(parent_before.st_mode):
                    raise ValueError(
                        "Owner export destination parent must be a directory."
                    )
                parent_identity = (parent_before.st_dev, parent_before.st_ino)
                with staged.open("wb") as handle:
                    handle.write(document)
                    handle.flush()
                    os.fsync(handle.fileno())
                target = self._path(target, "destination")
                parent_after = target.parent.lstat()
                if (
                    not stat.S_ISDIR(parent_after.st_mode)
                    or (parent_after.st_dev, parent_after.st_ino) != parent_identity
                ):
                    raise RuntimeError(
                        "Owner export destination parent changed before publication."
                    )
                self._publish_without_overwrite(staged, target)
            except Exception:
                if staged is not None:
                    self._cleanup_temporary(staged)
                self._authorizer.policy.record_outcome(
                    session.identity, action, succeeded=False,
                    detail="execution_failed", approval=approval,
                )
                raise

            self._authorizer.policy.record_outcome(
                session.identity, action, succeeded=True,
                detail="completed", approval=approval,
            )
            return target

    def prepare_import_owner_action(
        self,
        session: SecuritySession,
        store: PersistentMemoryStore,
        source: str | Path,
    ) -> ProposedAction:
        """Prepare approval bound to the exact import file bytes and database."""
        from sentinel.memory.persistent_store import PersistentMemoryStore
        if not isinstance(store, PersistentMemoryStore):
            raise TypeError("store must be a PersistentMemoryStore")
        owner_id = session.identity.id
        self._authorizer.prepare_action(
            session, MemoryMaintenanceOperation.IMPORT_OWNER, owner_id=owner_id
        )
        source_path = self._path(source, "source")
        self._database_path(store)
        raw, digest = self._read_owner_import(source_path)
        del raw
        backend = self._maintenance_backend(store)

        with backend.maintenance_guard() as identity:
            fingerprint = self._owner_target_fingerprint(
                identity, source_path, digest
            )
            return self._authorizer.prepare_action(
                session,
                MemoryMaintenanceOperation.IMPORT_OWNER,
                owner_id=owner_id,
                target_fingerprint=fingerprint,
            )

    def import_owner(
        self,
        session: SecuritySession,
        store: PersistentMemoryStore,
        source: str | Path,
        *,
        passphrase: str | None = None,
        approval: ActionApproval | None = None,
    ) -> int:
        """Validate and atomically import owner memories without overwrites.

        When passphrase is supplied, the source must be a supported encrypted
        owner-export envelope. Approval binds to the exact on-disk bytes before
        decryption.
        """
        from sentinel.memory.persistent_store import PersistentMemoryStore
        if not isinstance(store, PersistentMemoryStore):
            raise TypeError("store must be a PersistentMemoryStore")
        owner_id = session.identity.id
        self._authorizer.prepare_action(
            session, MemoryMaintenanceOperation.IMPORT_OWNER, owner_id=owner_id
        )
        source_path = self._path(source, "source")
        self._database_path(store)
        raw, digest = self._read_owner_import(source_path)
        backend = self._maintenance_backend(store)

        with backend.maintenance_guard() as identity:
            fingerprint = self._owner_target_fingerprint(
                identity, source_path, digest
            )
            action, _rule = self._authorizer.authorize_with_action(
                session,
                MemoryMaintenanceOperation.IMPORT_OWNER,
                owner_id=owner_id,
                target_fingerprint=fingerprint,
                approval=approval,
            )
            try:
                plaintext = (
                    decrypt_owner_export(raw, passphrase)
                    if passphrase is not None
                    else raw
                )
                entries = self._validate_owner_import(plaintext, owner_id)
                receipt_key = self._owner_import_receipt_key(fingerprint)

                with store.backend.atomic():
                    imported_count = self._read_owner_import_receipt(
                        store.backend,
                        receipt_key,
                        owner_id,
                        fingerprint,
                        len(entries),
                    )

                    if imported_count is None:
                        for entry in entries:
                            if store.exists(entry.id, owner_id=owner_id):
                                raise ValueError(
                                    "Memory ID already exists for this owner: "
                                    f"{entry.id}"
                                )

                        for entry in entries:
                            store.add(entry)

                        imported_count = len(entries)

                        store.backend.set(
                            receipt_key,
                            json.dumps(
                                {
                                    "version": 1,
                                    "owner_id": owner_id,
                                    "fingerprint": fingerprint,
                                    "record_count": imported_count,
                                },
                                sort_keys=True,
                                separators=(",", ":"),
                            ),
                        )

            except Exception:
                self._authorizer.policy.record_outcome(
                    session.identity, action, succeeded=False,
                    detail="execution_failed", approval=approval,
                )
                raise

            self._authorizer.policy.record_outcome(
                session.identity, action, succeeded=True,
                detail="completed", approval=approval,
            )

            return imported_count
