from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sentinel.memory.encrypted_store import EncryptedStorageBackend
from sentinel.memory.lifecycle import RetentionPolicy
from sentinel.memory.maintenance import (
    MemoryMaintenanceAuthorizer,
    MemoryMaintenanceOperation,
    MemoryMaintenanceService,
)
from sentinel.memory.persistent_store import PersistentMemoryStore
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


def _service():
    security = SecurityManager()
    security.grant(Role.ADMIN, {Permission.CONFIGURE, Permission.DELETE})
    identity = SecurityIdentity("binding-admin", "Binding Admin", {Role.ADMIN})
    credentials = SecurityCredentials("binding-admin", "binding-secret")
    security.register_identity(identity, credentials)
    session = security.create_session(credentials)
    assert session is not None
    audit = InMemoryActionAuditRecorder()
    rules = tuple(
        ActionRule(
            action_type=ActionType.WORKFLOW,
            operation=op.policy_operation,
            risk=ActionRisk.LOW,
            permission=(
                Permission.DELETE
                if op is MemoryMaintenanceOperation.CLEAR_SYSTEM
                else Permission.CONFIGURE
            ),
            resource_prefix="memory:",
        )
        for op in MemoryMaintenanceOperation
    )
    policy = ActionPolicy(security, rules, audit_recorder=audit)
    return session, audit, MemoryMaintenanceService(MemoryMaintenanceAuthorizer(policy))


def test_retention_fingerprint_binds_policy_time_and_database_identity(tmp_path):
    session, _audit, service = _service()
    backend = SQLiteBackend(tmp_path / "retention.db")
    store = PersistentMemoryStore(backend)
    target = service._database_path(store)
    moment = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    policy_a = RetentionPolicy(
        max_age=timedelta(days=30),
        purge_archived_after=None,
        purge_deleted_after=None,
    )
    policy_b = RetentionPolicy(
        max_age=timedelta(days=1),
        purge_archived_after=None,
        purge_deleted_after=None,
    )

    first = service._retention_fingerprint(target, policy_a, moment)
    changed_policy = service._retention_fingerprint(target, policy_b, moment)
    action_a, _ = service._authorizer.authorize_with_action(
        session, MemoryMaintenanceOperation.APPLY_RETENTION, target_fingerprint=first
    )
    action_b, _ = service._authorizer.authorize_with_action(
        session,
        MemoryMaintenanceOperation.APPLY_RETENTION,
        target_fingerprint=changed_policy,
    )
    assert action_a.fingerprint != action_b.fingerprint

    other_backend = SQLiteBackend(tmp_path / "other-retention.db")
    other_target = service._database_path(PersistentMemoryStore(other_backend))
    assert first != service._retention_fingerprint(other_target, policy_a, moment)
    assert first != service._retention_fingerprint(
        target,
        policy_a,
        moment + timedelta(seconds=1),
    )
    other_backend.close()
    backend.close()


def test_encrypted_sqlite_store_is_target_bound_for_maintenance(tmp_path):
    session, audit, service = _service()
    path = tmp_path / "encrypted.db"
    raw = SQLiteBackend(path)
    encrypted = EncryptedStorageBackend(raw, EncryptedStorageBackend.generate_key())
    store = PersistentMemoryStore(encrypted)

    assert service._database_path(store) == path.resolve()
    assert service.migrate_schema(session, store) == 2
    assert encrypted.get("sentinel:memory:schema_version") == "2"
    assert service.apply_retention(
        session,
        store,
        RetentionPolicy(
            max_age=None,
            purge_archived_after=None,
            purge_deleted_after=None,
        ),
        now=datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
    ) == 0
    assert [event.phase for event in audit.events] == [
        "authorized",
        "completed",
        "authorized",
        "completed",
    ]
    raw.close()