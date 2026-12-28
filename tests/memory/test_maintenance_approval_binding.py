from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sentinel.memory.lifecycle import RetentionPolicy
from sentinel.memory.maintenance import (
    MemoryMaintenanceAuthorizer,
    MemoryMaintenanceService,
)
from sentinel.memory.persistent_store import PersistentMemoryStore
from sentinel.security.action_policy import (
    ActionPolicy,
    ActionPolicyError,
    ActionRisk,
    ActionRule,
    ActionType,
)
from sentinel.security.approval import ApprovalState, SQLiteApprovalService
from sentinel.security.audit import SQLiteActionAuditRecorder
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager
from sentinel.storage.backends.sqlite import SQLiteBackend


def _approval_system(tmp_path):
    security = SecurityManager()
    security.grant(Role.ADMIN, {Permission.CONFIGURE, Permission.APPROVE})

    requester = SecurityIdentity(
        "retention-requester", "Retention Requester", {Role.ADMIN}
    )
    approver = SecurityIdentity(
        "retention-approver", "Retention Approver", {Role.ADMIN}
    )
    requester_credentials = SecurityCredentials(
        "retention-requester", "requester-secret"
    )
    approver_credentials = SecurityCredentials("retention-approver", "approver-secret")
    security.register_identity(requester, requester_credentials)
    security.register_identity(approver, approver_credentials)
    session = security.create_session(requester_credentials)
    assert session is not None

    approval_db = tmp_path / "approval-audit.sqlite3"
    audit = SQLiteActionAuditRecorder(approval_db)
    provider = SQLiteApprovalService(approval_db, security, audit)
    rule = ActionRule(
        action_type=ActionType.WORKFLOW,
        operation="memory.maintenance.apply_retention",
        risk=ActionRisk.HIGH,
        permission=Permission.CONFIGURE,
        resource_prefix="memory:",
    )
    policy = ActionPolicy(
        security,
        (rule,),
        audit_recorder=audit,
        approval_verifier=provider,
    )
    service = MemoryMaintenanceService(MemoryMaintenanceAuthorizer(policy))
    return session, approver, provider, policy, service


def test_retention_approval_uses_prepared_exact_proposal(
    tmp_path, request: pytest.FixtureRequest
):
    session, approver, provider, policy, service = _approval_system(tmp_path)
    backend = SQLiteBackend(tmp_path / "memory.sqlite3")
    request.addfinalizer(backend.close)
    store = PersistentMemoryStore(backend)
    retention = RetentionPolicy()
    approved_at = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)

    proposal = service.prepare_retention_action(
        session, store, retention, now=approved_at
    )
    approval = policy.request_approval(session.identity, proposal)
    decided = provider.decide(approval.approval_id, approver, approved=True)
    assert decided.status is ApprovalState.APPROVED

    # A changed effective timestamp must not consume the approval.
    with pytest.raises(ActionPolicyError, match="approval is required"):
        service.apply_retention(
            session,
            store,
            retention,
            now=approved_at + timedelta(seconds=1),
            approval=approval,
        )
    assert provider.get_request(approval.approval_id, session.identity).status is (
        ApprovalState.APPROVED
    )

    # The original proposal inputs still match, so the same approval succeeds once.
    service.apply_retention(
        session, store, retention, now=approved_at, approval=approval
    )
    assert provider.get_request(approval.approval_id, session.identity).status is (
        ApprovalState.CONSUMED
    )