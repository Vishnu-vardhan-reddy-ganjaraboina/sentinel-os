from __future__ import annotations

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from sentinel.security.action_policy import (
    ActionOrigin,
    ActionPolicy,
    ActionPolicyError,
    ActionRisk,
    ActionRule,
    ActionType,
    ProposedAction,
)
from sentinel.security.approval import ApprovalState, SQLiteApprovalService
from sentinel.security.audit import SQLiteActionAuditRecorder
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager


def make_approval_system(tmp_path):
    security = SecurityManager()
    security.grant(Role.USER, Permission.EXECUTE)
    security.grant(Role.ADMIN, Permission.APPROVE)
    owner = SecurityIdentity("action-owner", "Action Owner", {Role.USER})
    approver = SecurityIdentity("trusted-approver", "Trusted Approver", {Role.ADMIN})
    security.register_identity(
        owner,
        SecurityCredentials("action-owner", "owner-secret"),
    )
    security.register_identity(
        approver,
        SecurityCredentials("trusted-approver", "approver-secret"),
    )
    database = tmp_path / "approval-audit.sqlite3"
    audit = SQLiteActionAuditRecorder(database)
    provider = SQLiteApprovalService(database, security, audit)
    rule = ActionRule(
        action_type=ActionType.CAPABILITY,
        operation="capability:message.send",
        resource="capability:messaging@2",
        risk=ActionRisk.HIGH,
        permission=Permission.EXECUTE,
        argument_schema={
            "type": "object",
            "properties": {
                "recipient": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["recipient", "body"],
            "additionalProperties": False,
            "x-approval-display": ["recipient"],
        },
    )
    policy = ActionPolicy(
        security,
        (rule,),
        audit_recorder=audit,
        approval_verifier=provider,
    )
    action = ProposedAction(
        owner.id,
        ActionType.CAPABILITY,
        "capability:message.send",
        {"recipient": "person@example.test", "body": "private message"},
        resource="capability:messaging@2",
        origin=ActionOrigin.USER,
    )
    return security, owner, approver, audit, provider, rule, policy, action


def test_approval_binds_exact_action_and_records_redacted_lifecycle(tmp_path) -> None:
    _, owner, approver, audit, provider, rule, policy, action = make_approval_system(
        tmp_path
    )

    approval = policy.request_approval(owner, action)
    pending = provider.pending_requests(approver)
    assert len(pending) == 1
    assert pending[0].operation == action.operation
    assert pending[0].resource == action.resource
    assert pending[0].action_fingerprint == action.fingerprint
    assert pending[0].rule_fingerprint == rule.fingerprint
    assert dict(pending[0].display_arguments) == {
        "body": "[REDACTED]",
        "recipient": "person@example.test",
    }

    decided = provider.decide(approval.approval_id, approver, approved=True)
    assert decided.status is ApprovalState.APPROVED
    receipt = policy.authorize_and_issue_receipt(
        owner,
        action,
        approval=approval,
    )
    policy.consume_receipt(receipt, owner, action)
    assert (
        provider.get_request(approval.approval_id, owner).status
        is ApprovalState.CONSUMED
    )

    events = audit.events
    assert [event.phase for event in events if event.approval_reference] == [
        "approval_requested",
        "approval_approved",
        "approval_consumed",
        "authorized",
    ]
    assert events[1].actor_id == approver.id
    assert all(event.correlation_id == action.correlation_id for event in events[:3])
    database_bytes = provider.database.read_bytes()
    assert b"private message" not in database_bytes
    assert b"person@example.test" in database_bytes
    assert b"private message" not in database_bytes


def test_approval_rejects_changed_action_and_then_accepts_exact_action(
    tmp_path,
) -> None:
    _, owner, approver, _, provider, _, policy, action = make_approval_system(tmp_path)
    approval = policy.request_approval(owner, action)
    provider.decide(approval.approval_id, approver, approved=True)
    changed = ProposedAction(
        owner.id,
        action.action_type,
        action.operation,
        {"recipient": "different@example.test", "body": "private message"},
        resource=action.resource,
        origin=action.origin,
    )

    with pytest.raises(ActionPolicyError, match="approval is required"):
        policy.authorize(owner, changed, approval=approval)

    policy.authorize(owner, action, approval=approval)


def test_approval_rejects_wrong_principal_resource_and_origin(tmp_path) -> None:
    _, owner, approver, _, provider, _, policy, action = make_approval_system(tmp_path)
    approval = policy.request_approval(owner, action)
    provider.decide(approval.approval_id, approver, approved=True)

    changed_variants = (
        ProposedAction(
            "other-principal",
            action.action_type,
            action.operation,
            action.arguments,
            resource=action.resource,
            origin=action.origin,
        ),
        ProposedAction(
            owner.id,
            action.action_type,
            action.operation,
            action.arguments,
            resource="capability:messaging@3",
            origin=action.origin,
        ),
        ProposedAction(
            owner.id,
            action.action_type,
            action.operation,
            action.arguments,
            resource=action.resource,
            origin=ActionOrigin.SYSTEM,
        ),
    )
    for changed in changed_variants:
        with pytest.raises(ActionPolicyError):
            policy.authorize(owner, changed, approval=approval)

    policy.authorize(owner, action, approval=approval)


def test_denial_expiry_and_self_approval_fail_closed(tmp_path) -> None:
    security, owner, approver, _, provider, _, policy, action = make_approval_system(
        tmp_path
    )
    denied = policy.request_approval(owner, action)
    result = provider.decide(denied.approval_id, approver, approved=False)
    assert result.status is ApprovalState.DENIED
    with pytest.raises(ActionPolicyError, match="approval is required"):
        policy.authorize(owner, action, approval=denied)

    expiring = policy.request_approval(owner, action, ttl_seconds=0.02)
    time.sleep(0.04)
    with pytest.raises(TimeoutError, match="expired"):
        provider.decide(expiring.approval_id, approver, approved=True)
    assert (
        provider.get_request(expiring.approval_id, owner).status
        is ApprovalState.EXPIRED
    )

    privileged_owner = SecurityIdentity("admin-owner", "Admin Owner", {Role.ADMIN})
    security.register_identity(
        privileged_owner,
        SecurityCredentials("admin-owner", "admin-secret"),
    )
    security.grant(Role.ADMIN, Permission.EXECUTE)
    admin_action = ProposedAction(
        privileged_owner.id,
        action.action_type,
        action.operation,
        action.arguments,
        resource=action.resource,
        origin=action.origin,
    )
    admin_approval = policy.request_approval(privileged_owner, admin_action)
    with pytest.raises(PermissionError, match="cannot approve their own"):
        provider.decide(admin_approval.approval_id, privileged_owner, approved=True)


def test_concurrent_approval_consumption_succeeds_once(tmp_path) -> None:
    _, owner, approver, _, provider, _, policy, action = make_approval_system(tmp_path)
    approval = policy.request_approval(owner, action)
    provider.decide(approval.approval_id, approver, approved=True)

    def consume() -> bool:
        try:
            policy.authorize(owner, action, approval=approval)
        except ActionPolicyError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: consume(), range(6)))

    assert sum(results) == 1
    assert (
        provider.get_request(approval.approval_id, owner).status
        is ApprovalState.CONSUMED
    )


def test_unauthorized_approver_cannot_list_or_decide(tmp_path) -> None:
    security, owner, _, _, provider, _, policy, action = make_approval_system(tmp_path)
    no_approval = SecurityIdentity("reader", "Reader", {Role.USER})
    security.register_identity(
        no_approval,
        SecurityCredentials("reader", "reader-secret"),
    )
    approval = policy.request_approval(owner, action)

    with pytest.raises(PermissionError, match="approver"):
        provider.pending_requests(no_approval)
    with pytest.raises(PermissionError, match="approver"):
        provider.decide(approval.approval_id, no_approval, approved=True)


def test_approval_request_rejects_tampered_audit_chain(tmp_path) -> None:
    _, owner, _, _, provider, _, policy, action = make_approval_system(tmp_path)
    policy.request_approval(owner, action)
    with closing(sqlite3.connect(provider.database)) as connection, connection:
        connection.execute(
            "UPDATE action_audit SET event_json = '{}' WHERE sequence = 1"
        )

    with pytest.raises(ActionPolicyError, match="could not be recorded") as error:
        policy.request_approval(owner, action)
    assert isinstance(error.value.__cause__, RuntimeError)
    assert "integrity" in str(error.value.__cause__)
