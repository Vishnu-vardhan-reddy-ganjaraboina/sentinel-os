"""Retention, backup/restore and schema versioning for persistent memory."""

from __future__ import annotations

import os
import sqlite3
import stat
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock

from sentinel.memory.persistent_store import PersistentMemoryStore

_RESTORE_PUBLICATION_LOCKS_GUARD = Lock()
_RESTORE_PUBLICATION_LOCKS: dict[Path, Lock] = {}

def _restore_publication_lock(target: Path) -> Lock:
    with _RESTORE_PUBLICATION_LOCKS_GUARD:
        lock = _RESTORE_PUBLICATION_LOCKS.get(target)
        if lock is None:
            lock = Lock()
            _RESTORE_PUBLICATION_LOCKS[target] = lock
        return lock


def _validated_restore_path(value: str | Path, *, allow_missing: bool) -> Path:
    """Return an absolute lexical path after rejecting symlink/reparse components."""
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    path = Path(os.path.abspath(path))
    parts = path.parts
    current = Path(parts[0])
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    for part in parts[1:]:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if allow_missing:
                continue
            raise ValueError(
                "restore source path contains a missing component"
            ) from None
        except OSError as exc:
            raise ValueError(
                "restore path contains a component that cannot be inspected"
            ) from exc
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & reparse_flag
        ):
            raise ValueError(
                "restore paths must not contain symlinks or reparse points"
            )
        if current != path and not stat.S_ISDIR(info.st_mode):
            raise ValueError("restore path parent components must be directories")
    return path



def _regular_file_identity(path: Path, label: str) -> tuple[int, int]:
    """Return a regular file identity without following the final component."""
    try:
        info = path.lstat()
    except OSError as exc:
        raise RuntimeError(f"{label} changed or became inaccessible") from exc
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & reparse_flag
    ):
        raise RuntimeError(f"{label} must not be a symlink or reparse point")
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError(f"{label} must be a regular file")
    return (info.st_dev, info.st_ino)


def _replace_restore_target(temporary: Path, target: Path) -> None:
    """Atomically publish a restore without replacing an existing target."""
    max_attempts = 8
    for attempt in range(max_attempts):
        try:
            if os.name == "nt":
                # Windows rename fails if target exists; replace() would
                # silently overwrite a file created after our earlier check.
                os.rename(temporary, target)
            else:
                # Hard-link publication is atomic and fails if target exists.
                os.link(temporary, target)
                temporary.unlink()
            return
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            transient_windows_error = os.name == "nt" and winerror in {5, 32, 33}
            if not transient_windows_error or attempt == max_attempts - 1:
                raise
            time.sleep(min(0.01 * (2**attempt), 0.2))



@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    max_age: timedelta | None = None
    purge_archived_after: timedelta | None = timedelta(days=30)
    purge_deleted_after: timedelta | None = timedelta(days=7)

    def __post_init__(self) -> None:
        for name in ("max_age", "purge_archived_after", "purge_deleted_after"):
            value = getattr(self, name)
            if value is not None and (
                not isinstance(value, timedelta) or value.total_seconds() < 0
            ):
                raise ValueError(f"{name} must be a non-negative timedelta or None")


class MemoryLifecycle:
    """Explicit maintenance operations; no implicit background scheduler."""

    _SCHEMA_KEY = "sentinel:memory:schema_version"
    CURRENT_SCHEMA_VERSION = 2

    def __init__(self, store: PersistentMemoryStore) -> None:
        self.store = store

    def migrate(self) -> int:
        backend = self.store.backend
        with backend.atomic():
            if not backend.exists(self._SCHEMA_KEY):
                backend.set(self._SCHEMA_KEY, "1")
            raw_version = backend.get(self._SCHEMA_KEY)
            try:
                version = int(raw_version)
            except (TypeError, ValueError) as exc:
                raise RuntimeError(
                    f"Invalid memory schema version: {raw_version!r}"
                ) from exc
            if version > self.CURRENT_SCHEMA_VERSION or version < 1:
                raise RuntimeError(f"Unsupported memory schema version: {version!r}")

        # Version 2 adds explicit ownership metadata. BaseMemoryEntry.from_dict
        # maps ownerless records to SYSTEM/LEGACY. Rewriting through the store
        # preserves the configured storage adapter (including encryption).
        # Each upsert is idempotent, so an interrupted migration can be retried.
        if version < 2:
            list_all = getattr(self.store, "list_all", None)
            entries = list_all() if callable(list_all) else self.store.list()
            upsert = getattr(self.store, "upsert", None)
            if not callable(upsert):
                raise RuntimeError(
                    "Memory schema migration requires a store with upsert()."
                )
            for entry in entries:
                upsert(entry)

            # Publish the new version only after every record was rewritten.
            # A failure leaves version 1 so the idempotent migration can retry.
            with backend.atomic():
                backend.set(self._SCHEMA_KEY, "2")
        return self.CURRENT_SCHEMA_VERSION

    def apply_retention(
        self, policy: RetentionPolicy, *, now: datetime | None = None
    ) -> int:
        if not isinstance(policy, RetentionPolicy):
            raise TypeError("policy must be a RetentionPolicy")
        current = now or datetime.now(UTC)
        if current.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        removed = 0
        list_all = getattr(self.store, "list_all", self.store.list)
        for entry in list_all():
            age = current - entry.created_at
            status_age = current - entry.status_changed_at
            status = str(getattr(entry.status, "value", entry.status)).lower()
            purge = entry.expired or (
                policy.max_age is not None and age >= policy.max_age
            )
            if status == "archived" and policy.purge_archived_after is not None:
                purge = purge or status_age >= policy.purge_archived_after
            if status == "deleted" and policy.purge_deleted_after is not None:
                purge = purge or status_age >= policy.purge_deleted_after
            if purge:
                self.store.remove(entry.id, owner_id=entry.owner_id)
                removed += 1
        return removed

    @staticmethod
    def backup(database: str | Path, destination: str | Path) -> Path:
        source = _validated_restore_path(database, allow_missing=False)
        target = _validated_restore_path(destination, allow_missing=True)
        if source == target:
            raise ValueError("backup destination must differ from source")
        source_identity = _regular_file_identity(source, "Backup source")

        target.parent.mkdir(parents=True, exist_ok=True)
        # Revalidate after directory creation and immediately before SQLite
        # opens either pathname. This rejects symlink/reparse substitutions
        # observed during validation; it is not a dirfd-based race guarantee.
        source = _validated_restore_path(source, allow_missing=False)
        target = _validated_restore_path(target, allow_missing=True)
        if _regular_file_identity(source, "Backup source") != source_identity:
            raise RuntimeError("Backup source changed before SQLite opened it")

        target.parent.mkdir(parents=True, exist_ok=True)
        target = _validated_restore_path(target, allow_missing=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".backup-tmp",
            dir=target.parent,
        )
        temporary = Path(temporary_name)
        try:
            temporary_info = os.fstat(descriptor)
            temporary_identity = (
                temporary_info.st_dev, temporary_info.st_ino
            )
        finally:
            os.close(descriptor)
        try:
            if (
                _regular_file_identity(temporary, "Backup staging file")
                != temporary_identity
            ):
                raise RuntimeError(
                    "Backup staging file changed before SQLite opened it"
                )
            src = sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)
            try:
                if _regular_file_identity(source, "Backup source") != source_identity:
                    raise RuntimeError("Backup source changed while opening SQLite")
                if (
                    _regular_file_identity(temporary, "Backup staging file")
                    != temporary_identity
                ):
                    raise RuntimeError(
                        "Backup staging file changed while opening SQLite"
                    )
                dst = sqlite3.connect(temporary)
                try:
                    if (
                        _regular_file_identity(temporary, "Backup staging file")
                        != temporary_identity
                    ):
                        raise RuntimeError(
                            "Backup staging file changed after SQLite open"
                        )
                    src.backup(dst)
                    if (
                        _regular_file_identity(source, "Backup source")
                        != source_identity
                    ):
                        raise RuntimeError("Backup source changed during backup")
                    if dst.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                        raise RuntimeError("Backup integrity check failed")
                finally:
                    dst.close()
            finally:
                src.close()

            temporary = _validated_restore_path(temporary, allow_missing=False)
            if (
                _regular_file_identity(temporary, "Backup staging file")
                != temporary_identity
            ):
                raise RuntimeError("Backup staging file changed before publication")
            _replace_restore_target(temporary, target)
            return target
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def restore(backup: str | Path, destination: str | Path) -> Path:
        source = _validated_restore_path(backup, allow_missing=False)
        target = _validated_restore_path(destination, allow_missing=True)
        if not source.is_file() or source == target:
            raise ValueError("backup must exist and differ from restore destination")
        source_identity = _regular_file_identity(source, "Restore backup")

        check = sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)
        if _regular_file_identity(source, "Restore backup") != source_identity:
            check.close()
            raise RuntimeError("Restore backup changed while opening SQLite")
        try:
            valid = check.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            tables = {
                row[0]
                for row in check.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            columns = {
                row[1]
                for row in check.execute("PRAGMA table_info(storage)")
            }
            if (
                not valid
                or "storage" not in tables
                or not {"key", "value"}.issubset(columns)
            ):
                raise RuntimeError(
                    "Backup is not a valid Sentinel SQLite storage database"
                )
        finally:
            check.close()

        target.parent.mkdir(parents=True, exist_ok=True)
        # Recheck after creating missing directories, before staging publication.
        target = _validated_restore_path(target, allow_missing=True)
        parent_info = target.parent.lstat()
        if not stat.S_ISDIR(parent_info.st_mode):
            raise ValueError("restore destination parent must be a directory")
        parent_identity = (parent_info.st_dev, parent_info.st_ino)

        # Keep the SQLite staging pathname inside an owner-only directory.
        # SQLite opens the database by pathname, so retaining only the mkstemp
        # descriptor would not protect its later pathname-based open.
        staging_directory = Path(
            tempfile.mkdtemp(
                prefix=f".{target.name}.",
                suffix=".restore-staging",
                dir=target.parent,
            )
        )
        try:
            descriptor, temporary_name = tempfile.mkstemp(
                prefix="database-",
                suffix=".restore-tmp",
                dir=staging_directory,
            )
            temporary = Path(temporary_name)
            temporary_info = os.fstat(descriptor)
            temporary_identity = (temporary_info.st_dev, temporary_info.st_ino)
            os.close(descriptor)
        except Exception:
            staging_directory.rmdir()
            raise

        try:
            if (
                _regular_file_identity(temporary, "Restore staging file")
                != temporary_identity
            ):
                raise RuntimeError(
                    "Restore staging file changed before SQLite opened it"
                )
            if _regular_file_identity(source, "Restore backup") != source_identity:
                raise RuntimeError(
                    "Restore backup changed before copying"
                )
            src = sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)
            try:
                if (
                    _regular_file_identity(source, "Restore backup")
                    != source_identity
                ):
                    raise RuntimeError("Restore backup changed while opening SQLite")
                if (
                    _regular_file_identity(temporary, "Restore staging file")
                    != temporary_identity
                ):
                    raise RuntimeError(
                        "Restore staging file changed before SQLite open"
                    )
                dst = sqlite3.connect(temporary)
                try:
                    if (
                        _regular_file_identity(temporary, "Restore staging file")
                        != temporary_identity
                    ):
                        raise RuntimeError(
                            "Restore staging file changed after SQLite open"
                        )
                    src.backup(dst)
                    if (
                        _regular_file_identity(source, "Restore backup")
                        != source_identity
                    ):
                        raise RuntimeError("Restore backup changed during copy")
                finally:
                    dst.close()
            finally:
                src.close()

            # Validate the copied database before publishing it.
            temporary = _validated_restore_path(temporary, allow_missing=False)
            verify = sqlite3.connect(
                f"{temporary.as_uri()}?mode=ro", uri=True
            )
            try:
                valid = verify.execute("PRAGMA integrity_check").fetchone() == ("ok",)
                tables = {
                    row[0]
                    for row in verify.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                columns = {
                    row[1]
                    for row in verify.execute("PRAGMA table_info(storage)")
                }
                if (
                    not valid
                    or "storage" not in tables
                    or not {"key", "value"}.issubset(columns)
                ):
                    raise RuntimeError(
                        "Restored copy is not a valid Sentinel SQLite storage database"
                    )
            finally:
                verify.close()

            # Serialize publication to the same destination within this process.
            publication_lock = _restore_publication_lock(target)
            with publication_lock:
                target = _validated_restore_path(target, allow_missing=True)
                current_parent = target.parent.lstat()
                if (
                    not stat.S_ISDIR(current_parent.st_mode)
                    or (current_parent.st_dev, current_parent.st_ino)
                    != parent_identity
                ):
                    raise RuntimeError(
                        "Restore destination parent changed before publication"
                    )
                temporary = _validated_restore_path(temporary, allow_missing=False)
                if (
                    _regular_file_identity(temporary, "Restore staging file")
                    != temporary_identity
                ):
                    raise RuntimeError(
                        "Restore staging file changed before publication"
                    )
                _replace_restore_target(temporary, target)
            return target
        finally:
            temporary.unlink(missing_ok=True)
            try:
                staging_directory.rmdir()
            except OSError:
                pass

    @staticmethod
    def compact_sqlite(database: str | Path) -> None:
        """Best-effort SQLite page cleanup after logical deletion.

        This cannot guarantee physical erasure on SSDs, snapshots, backups, or
        copy-on-write filesystems. Use encryption-key destruction for crypto-erasure.
        """
        path = _validated_restore_path(database, allow_missing=False)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("SQLite compaction target must be a regular file")
        identity = (info.st_dev, info.st_ino)
        connection = sqlite3.connect(path)
        try:
            current = _validated_restore_path(path, allow_missing=False)
            current_info = current.lstat()
            if (current_info.st_dev, current_info.st_ino) != identity:
                raise RuntimeError("SQLite compaction target changed while connecting")
            connection.execute("PRAGMA secure_delete = ON")
            connection.commit()
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            connection.execute("VACUUM")
            if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise RuntimeError("SQLite integrity check failed after compaction")
        finally:
            connection.close()
