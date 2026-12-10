from __future__ import annotations

import pytest

from sentinel.memory import (
    MemoryMaintenanceAuthorizer,
    MemoryMaintenanceOperation,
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
from sentinel.security.session import SecuritySession


def _setup(*, risk: ActionRisk = ActionRisk.LOW):
    security = SecurityManager()
    security.grant(Role.ADMIN, Permission.CONFIGURE)
    security.grant(Role.ADMIN, Permission.DELETE)
    identity = SecurityIdentity("maintenance-user", "Maintenance User", {Role.ADMIN})
    credentials = SecurityCredentials("maintenance-user", "maintenance-secret")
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
    return security, identity, session, audit, MemoryMaintenanceAuthorizer(policy)


def test_owner_export_is_bound_to_active_session_owner() -> None:
    _security, identity, session, audit, authorizer = _setup()

    rule = authorizer.authorize(
        session,
        MemoryMaintenanceOperation.EXPORT_OWNER,
    )

    assert rule.operation == "memory.maintenance.export_owner"
    assert audit.events[-1].allowed is True
    assert audit.events[-1].principal_id == identity.id
    assert audit.events[-1].resource == f"memory:owner:{identity.id}"


def test_owner_import_rejects_cross_owner_target_before_policy() -> None:
    _security, _identity, session, audit, authorizer = _setup()

    with pytest.raises(PermissionError, match="restricted to its owner"):
        authorizer.authorize(
            session,
            MemoryMaintenanceOperation.IMPORT_OWNER,
            owner_id="another-user",
        )

    assert audit.events == ()


@pytest.mark.parametrize(
    "operation",
    [
        MemoryMaintenanceOperation.BACKUP_DATABASE,
        MemoryMaintenanceOperation.RESTORE_DATABASE,
        MemoryMaintenanceOperation.COMPACT_DATABASE,
        MemoryMaintenanceOperation.APPLY_RETENTION,
        MemoryMaintenanceOperation.MIGRATE_SCHEMA,
        MemoryMaintenanceOperation.CLEAR_SYSTEM,
    ],
)
def test_database_wide_operations_are_system_scoped(operation) -> None:
    _security, _identity, session, audit, authorizer = _setup()

    authorizer.authorize(session, operation)

    assert audit.events[-1].allowed is True
    assert audit.events[-1].resource == "memory:system"


def test_database_wide_operation_rejects_user_owner_override() -> None:
    _security, _identity, session, audit, authorizer = _setup()

    with pytest.raises(PermissionError, match="cannot target a user owner"):
        authorizer.authorize(
            session,
            MemoryMaintenanceOperation.RESTORE_DATABASE,
            owner_id="maintenance-user",
        )

    assert audit.events == ()


def test_revoked_session_cannot_authorize_maintenance() -> None:
    security, _identity, session, audit, authorizer = _setup()
    assert security.revoke_session(session.token) is True

    with pytest.raises(PermissionError, match="active authenticated session"):
        authorizer.authorize(session, MemoryMaintenanceOperation.EXPORT_OWNER)

    assert audit.events == ()


def test_forged_session_snapshot_cannot_authorize_maintenance() -> None:
    _security, identity, session, audit, authorizer = _setup()
    forged = SecuritySession(
        session_id=session.session_id,
        identity=SecurityIdentity(identity.id, identity.name, set(identity.roles)),
        issued_at=session.issued_at,
        expires_at=session.expires_at,
        token=session.token,
    )

    with pytest.raises(PermissionError, match="active authenticated session"):
        authorizer.authorize(forged, MemoryMaintenanceOperation.EXPORT_OWNER)

    assert audit.events == ()


def test_high_risk_maintenance_requires_explicit_approval() -> None:
    _security, _identity, session, audit, authorizer = _setup(risk=ActionRisk.HIGH)

    with pytest.raises(PermissionError, match="Explicit action approval"):
        authorizer.authorize(session, MemoryMaintenanceOperation.RESTORE_DATABASE)

    assert audit.events[-1].allowed is False
    assert audit.events[-1].operation == "memory.maintenance.restore_database"


def test_invalid_operation_type_is_rejected() -> None:
    _security, _identity, session, _audit, authorizer = _setup()

    with pytest.raises(TypeError, match="MemoryMaintenanceOperation"):
        authorizer.authorize(session, "restore_database")  # type: ignore[arg-type]


def test_non_admin_cannot_authorize_database_wide_maintenance() -> None:
    security = SecurityManager()
    security.grant(Role.USER, {Permission.CONFIGURE, Permission.DELETE})
    identity = SecurityIdentity("ordinary-user", "Ordinary User", {Role.USER})
    credentials = SecurityCredentials("ordinary-user", "ordinary-secret")
    security.register_identity(identity, credentials)
    session = security.create_session(credentials)
    assert session is not None
    policy = ActionPolicy(
        security,
        (
            ActionRule(
                action_type=ActionType.WORKFLOW,
                operation=MemoryMaintenanceOperation.BACKUP_DATABASE.policy_operation,
                permission=Permission.CONFIGURE,
                resource_prefix="memory:",
            ),
        ),
        audit_recorder=InMemoryActionAuditRecorder(),
    )
    authorizer = MemoryMaintenanceAuthorizer(policy)

    with pytest.raises(PermissionError, match="administrator identity"):
        authorizer.authorize(session, MemoryMaintenanceOperation.BACKUP_DATABASE)
