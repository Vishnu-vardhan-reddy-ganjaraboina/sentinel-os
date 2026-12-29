from __future__ import annotations

import os
import shutil
import sqlite3

import pytest

from sentinel.memory import (
    BaseMemoryEntry,
    MemoryMaintenanceAuthorizer,
    MemoryMaintenanceOperation,
    MemoryMaintenanceService,
    PersistentMemoryStore,
)
from sentinel.security.action_policy import (
    ActionPolicy,
    ActionRisk,
    ActionRule,
    ActionType,
    InMemoryActionAuditRecorder,
)
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager
from sentinel.storage.backends.sqlite import SQLiteBackend


def _service(*, risk: ActionRisk = ActionRisk.LOW):
    security = SecurityManager()
    security.grant(Role.ADMIN, {Permission.CONFIGURE, Permission.DELETE})
    identity = SecurityIdentity("maintenance-admin", "Maintenance Admin", {Role.ADMIN})
    credentials = SecurityCredentials("maintenance-admin", "maintenance-secret")
    security.register_identity(identity, credentials)
    session = security.create_session(credentials)
    assert session is not None
    audit = InMemoryActionAuditRecorder()
    rules = tuple(
        ActionRule(
            action_type=ActionType.WORKFLOW,
            operation=operation.policy_operation,
            risk=risk,
            permission=(
                Permission.DELETE
                if operation is MemoryMaintenanceOperation.CLEAR_SYSTEM
                else Permission.CONFIGURE
            ),
            resource_prefix="memory:",
        )
        for operation in MemoryMaintenanceOperation
    )
    policy = ActionPolicy(security, rules, audit_recorder=audit)
    authorizer = MemoryMaintenanceAuthorizer(policy)
    return security, identity, session, audit, MemoryMaintenanceService(authorizer)


def _database(path):
    backend = SQLiteBackend(path)
    PersistentMemoryStore(backend).add(
        BaseMemoryEntry("record-1", {"message": "maintenance-test"}, ttl=None)
    )
    backend.close()


def test_backup_and_restore_are_authorized_audited_and_non_overwriting(tmp_path):
    _security, identity, session, audit, service = _service()
    source = tmp_path / "source.db"
    backup = tmp_path / "backup.db"
    restored = tmp_path / "restored.db"
    _database(source)

    assert service.backup_database(session, source, backup) == backup
    assert service.restore_database(session, backup, restored) == restored

    restored_backend = SQLiteBackend(restored)
    assert PersistentMemoryStore(restored_backend).get("record-1").content == {
        "message": "maintenance-test"
    }
    restored_backend.close()

    assert [event.phase for event in audit.events if event.allowed] == [
        "authorized",
        "completed",
        "authorized",
        "completed",
    ]
    assert all(event.principal_id == identity.id for event in audit.events)
    assert all(str(source) not in (event.resource or "") for event in audit.events)

    with pytest.raises(FileExistsError):
        service.backup_database(session, source, backup)


def test_backup_failure_is_audited_without_publishing_destination(tmp_path):
    _security, _identity, session, audit, service = _service()
    source = tmp_path / "not-sqlite.db"
    source.write_bytes(b"not a database")
    destination = tmp_path / "backup.db"

    with pytest.raises(sqlite3.DatabaseError):
        service.backup_database(session, source, destination)

    assert not destination.exists()
    assert audit.events[-1].phase == "failed"
    assert audit.events[-1].allowed is True


def test_restore_rejects_corrupt_backup_and_preserves_destination(tmp_path):
    _security, _identity, session, audit, service = _service()
    backup = tmp_path / "corrupt.db"
    destination = tmp_path / "existing.db"
    backup.write_bytes(b"corrupt")
    destination.write_bytes(b"preserve-me")

    with pytest.raises(sqlite3.DatabaseError):
        service.restore_database(session, backup, destination)

    assert destination.read_bytes() == b"preserve-me"
    assert audit.events[-1].phase == "failed"


def test_restore_never_overwrites_existing_destination(tmp_path):
    _security, _identity, session, audit, service = _service()
    backup = tmp_path / "backup.db"
    destination = tmp_path / "existing.db"
    _database(backup)
    destination.write_bytes(b"preserve-me")

    with pytest.raises(FileExistsError):
        service.restore_database(session, backup, destination)

    assert destination.read_bytes() == b"preserve-me"
    assert audit.events[-1].phase == "failed"


def test_windows_atomic_publication_does_not_require_hard_links(
    tmp_path,
    monkeypatch,
):
    import os

    if os.name != "nt":
        pytest.skip("Windows atomic-rename behavior")

    staged = tmp_path / "staged.tmp"
    destination = tmp_path / "published.db"
    staged.write_bytes(b"complete staged contents")

    def reject_hard_link(*_args, **_kwargs):
        raise AssertionError("Windows publication must not require os.link")

    monkeypatch.setattr(os, "link", reject_hard_link)
    MemoryMaintenanceService._publish_without_overwrite(staged, destination)

    assert destination.read_bytes() == b"complete staged contents"
    assert not staged.exists()


def test_high_risk_restore_requires_approval_before_side_effect(tmp_path):
    _security, _identity, session, audit, service = _service(risk=ActionRisk.HIGH)
    backup = tmp_path / "backup.db"
    destination = tmp_path / "restored.db"
    _database(backup)

    with pytest.raises(PermissionError, match="Explicit action approval"):
        service.restore_database(session, backup, destination)

    assert not destination.exists()
    assert audit.events[-1].allowed is False


def test_compaction_is_authorized_audited_and_preserves_storage(tmp_path):
    _security, identity, session, audit, service = _service()
    database = tmp_path / "compact.db"
    _database(database)

    service.compact_database(session, database)

    check = SQLiteBackend(database)
    assert PersistentMemoryStore(check).exists("record-1")
    check.close()
    assert audit.events[-2].phase == "authorized"
    assert audit.events[-1].phase == "completed"
    assert audit.events[-1].principal_id == identity.id


def test_schema_migration_is_authorized_and_audited(tmp_path):
    _security, identity, session, audit, service = _service()
    backend = SQLiteBackend(tmp_path / "migration.db")
    store = PersistentMemoryStore(backend)
    store.add(BaseMemoryEntry("legacy", {"value": "preserved"}, ttl=None))

    assert service.migrate_schema(session, store) == 2
    assert store.get("legacy").content == {"value": "preserved"}
    assert backend.get("sentinel:memory:schema_version") == "2"
    assert audit.events[-2].phase == "authorized"
    assert audit.events[-1].phase == "completed"
    assert audit.events[-1].principal_id == identity.id
    backend.close()


def test_retention_is_authorized_audited_and_counts_removed_records(tmp_path):
    from datetime import UTC, datetime, timedelta

    from sentinel.memory import RetentionPolicy

    _security, identity, session, audit, service = _service()
    backend = SQLiteBackend(tmp_path / "retention.db")
    store = PersistentMemoryStore(backend)
    old = BaseMemoryEntry("old-retention", "stale", ttl=None)
    old._created_at = datetime.now(UTC) - timedelta(days=45)
    store.add(old)
    store.add(BaseMemoryEntry("keep-retention", "fresh", ttl=None))

    removed = service.apply_retention(
        session,
        store,
        RetentionPolicy(
            max_age=timedelta(days=30),
            purge_archived_after=None,
            purge_deleted_after=None,
        ),
    )

    assert removed == 1
    assert not store.exists("old-retention")
    assert store.exists("keep-retention")
    assert audit.events[-2].phase == "authorized"
    assert audit.events[-1].phase == "completed"
    assert audit.events[-1].principal_id == identity.id
    backend.close()


def test_compaction_failure_records_failed_outcome(tmp_path):
    _security, _identity, session, audit, service = _service()
    database = tmp_path / "invalid.db"
    database.write_bytes(b"not a sqlite database")

    with pytest.raises(sqlite3.DatabaseError):
        service.compact_database(session, database)

    assert audit.events[-1].phase == "failed"
    assert audit.events[-1].allowed is True



def test_maintenance_path_rejects_symlink_file(tmp_path):
    target = tmp_path / "real-export.json"
    target.write_text("{}", encoding="utf-8")
    link = tmp_path / "linked-export.json"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable")

    with pytest.raises(ValueError, match="symlinks or reparse points"):
        MemoryMaintenanceService._path(link, "source")


def test_maintenance_path_rejects_symlink_parent(tmp_path):
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    linked_parent = tmp_path / "linked-parent"
    try:
        linked_parent.symlink_to(real_parent, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Directory symlink creation is unavailable")

    with pytest.raises(ValueError, match="symlinks or reparse points"):
        MemoryMaintenanceService._path(
            linked_parent / "export.json", "destination"
        )



def test_maintenance_path_rejects_non_directory_parent(tmp_path):
    parent_file = tmp_path / "not-a-directory"
    parent_file.write_text("keep", encoding="utf-8")

    with pytest.raises(ValueError, match="parent components must be directories"):
        MemoryMaintenanceService._path(parent_file / "export.json", "destination")

    assert parent_file.read_text(encoding="utf-8") == "keep"


def test_maintenance_temporary_path_keeps_exclusive_file(tmp_path):
    destination = tmp_path / "export.json"

    staged = MemoryMaintenanceService._temporary_path(destination)

    try:
        assert staged.parent.parent == destination.parent
        assert staged.parent.is_dir()
        assert staged.is_file()
        staged.write_bytes(b"staged content")

        MemoryMaintenanceService._publish_without_overwrite(
            staged, destination
        )

        assert destination.read_bytes() == b"staged content"
        assert not staged.exists()
    finally:
        staged.unlink(missing_ok=True)


def test_owner_import_rejects_symlink_source(tmp_path):
    source = tmp_path / "owner-export.json"
    linked = tmp_path / "linked-export.json"
    source.write_text("{}", encoding="utf-8")
    try:
        linked.symlink_to(source)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable")

    with pytest.raises(ValueError, match="symlinks or reparse points"):
        MemoryMaintenanceService._read_owner_import(linked)


@pytest.mark.skipif(
    __import__("os").name == "nt", reason="Windows locks open source files"
)
def test_owner_import_detects_parent_replacement_while_reading(
    tmp_path, monkeypatch
):
    import os

    parent = tmp_path / "imports"
    moved_parent = tmp_path / "imports-original"
    parent.mkdir()
    source = parent / "owner-export.json"
    source.write_text("{}", encoding="utf-8")
    original_fdopen = os.fdopen
    replaced = False

    def replace_parent_after_open(descriptor, *args, **kwargs):
        nonlocal replaced
        handle = original_fdopen(descriptor, *args, **kwargs)
        if not replaced:
            parent.rename(moved_parent)
            parent.mkdir()
            (moved_parent / source.name).rename(source)
            replaced = True
        return handle

    monkeypatch.setattr(os, "fdopen", replace_parent_after_open)
    with pytest.raises(ValueError, match="parent changed while reading"):
        MemoryMaintenanceService._read_owner_import(source)

    assert replaced
    assert source.read_text(encoding="utf-8") == "{}"
    assert os.path.isdir(parent)


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows prevents renaming an open staging directory",
)
def test_owner_export_rejects_destination_parent_replacement(
    tmp_path, monkeypatch
):
    import os

    _security, _identity, session, _audit, service = _service()
    backend = SQLiteBackend(tmp_path / "memory.db")
    store = PersistentMemoryStore(backend)
    store.add(BaseMemoryEntry("export-parent-test", "secret"))
    parent = tmp_path / "exports"
    moved_parent = tmp_path / "exports-original"
    parent.mkdir()
    real_fsync = os.fsync
    replaced = False

    def replace_parent_after_flush(descriptor):
        nonlocal replaced
        result = real_fsync(descriptor)
        if not replaced:
            parent.rename(moved_parent)
            parent.mkdir()
            replaced = True
        return result

    monkeypatch.setattr(os, "fsync", replace_parent_after_flush)
    with pytest.raises(
        RuntimeError, match="Owner export destination parent changed"
    ):
        service.export_owner(session, store, parent / "owner.json")

    assert replaced
    assert list(parent.iterdir()) == []
    assert not (moved_parent / "owner.json").exists()
    # The parent was deliberately moved after the staging file was opened;
    # remove the detached private staging directory left under the moved path.
    shutil.rmtree(moved_parent)
    backend.close()
