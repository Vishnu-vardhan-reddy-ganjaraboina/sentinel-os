from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime

import pytest

from sentinel.security.action_policy import (
    ActionAuditEvent,
    ActionOrigin,
    ActionPolicy,
    ActionRisk,
    ActionRule,
    ActionType,
    ProposedAction,
)
from sentinel.security.audit import SQLiteActionAuditRecorder
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager
from sentinel.security.production_bootstrap import create_production_action_policy


def event(index: int) -> ActionAuditEvent:
    return ActionAuditEvent(
        timestamp=datetime.now(UTC),
        principal_id="audit-test-user",
        action_type=ActionType.CAPABILITY.value,
        operation="capability:example.read",
        resource="capability:example.read@1",
        action_fingerprint=f"fingerprint-{index}",
        phase="authorized",
        allowed=True,
        correlation_id=f"correlation-{index}",
    )


def test_sqlite_action_audit_persists_and_verifies_after_reopen(tmp_path) -> None:
    database = tmp_path / "actions.sqlite3"
    first = event(1)

    SQLiteActionAuditRecorder(database).record(first)

    reopened = SQLiteActionAuditRecorder(database)
    assert reopened.events == (first,)
    assert reopened.verify_integrity()


def test_sqlite_action_audit_detects_row_tampering(tmp_path) -> None:
    database = tmp_path / "actions.sqlite3"
    recorder = SQLiteActionAuditRecorder(database)
    recorder.record(event(1))
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "UPDATE action_audit SET event_json = ? WHERE sequence = 1",
            ('{"operation":"altered"}',),
        )

    assert not recorder.verify_integrity()


def test_sqlite_action_audit_refuses_to_append_after_tampering(tmp_path) -> None:
    database = tmp_path / "actions.sqlite3"
    recorder = SQLiteActionAuditRecorder(database)
    recorder.record(event(1))
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "UPDATE action_audit SET event_json = ? WHERE sequence = 1",
            ('{"operation":"altered"}',),
        )

    with pytest.raises(RuntimeError, match="integrity"):
        recorder.record(event(2))

    assert not recorder.verify_integrity()


def test_sqlite_action_audit_backup_and_restore_verify_integrity(tmp_path) -> None:
    source = tmp_path / "source.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    restored_path = tmp_path / "restored.sqlite3"
    recorder = SQLiteActionAuditRecorder(source)
    recorder.record(event(1))
    recorder.record(event(2))

    assert recorder.backup_to(backup) == backup.resolve()
    restored = SQLiteActionAuditRecorder.restore_from(backup, restored_path)

    assert restored.verify_integrity()
    assert restored.events == recorder.events


def test_sqlite_action_audit_backup_refuses_overwrite(tmp_path) -> None:
    source = SQLiteActionAuditRecorder(tmp_path / "source.sqlite3")
    source.record(event(1))
    destination = tmp_path / "existing.sqlite3"
    destination.write_bytes(b"preserve this")

    with pytest.raises(FileExistsError):
        source.backup_to(destination)

    assert destination.read_bytes() == b"preserve this"


def test_sqlite_action_audit_serializes_concurrent_writers(tmp_path) -> None:
    database = tmp_path / "actions.sqlite3"
    recorders = [SQLiteActionAuditRecorder(database) for _ in range(2)]

    def write(index: int) -> None:
        recorders[index % 2].record(event(index))

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(write, range(64)))

    assert len(recorders[0].events) == 64
    assert recorders[0].verify_integrity()


def test_production_policy_allows_empty_rules_only_with_explicit_deny_all_flag(
    tmp_path,
) -> None:
    security = SecurityManager()
    recorder = SQLiteActionAuditRecorder(tmp_path / "deny-all.sqlite3")

    policy = create_production_action_policy(
        security,
        (),
        tmp_path / "deny-all.sqlite3",
        audit_recorder=recorder,
        allow_empty=True,
    )

    assert policy.rules == ()
    assert policy.audit_recorder is recorder


def test_production_policy_requires_explicit_rules_and_high_risk_approval(
    tmp_path,
) -> None:
    security = SecurityManager()
    with pytest.raises(ValueError, match="explicit rules"):
        create_production_action_policy(security, (), tmp_path / "empty.db")

    high_risk = ActionRule(
        ActionType.CAPABILITY,
        "capability:example.delete",
        risk=ActionRisk.HIGH,
        resource="capability:example.delete@1",
        permission=Permission.EXECUTE,
    )
    with pytest.raises(RuntimeError, match="approval verifier"):
        create_production_action_policy(
            security, (high_risk,), tmp_path / "high-risk.db"
        )


def test_production_policy_uses_durable_audit_recorder(tmp_path) -> None:
    security = SecurityManager()
    rule = ActionRule(
        ActionType.CAPABILITY,
        "capability:example.read",
        risk=ActionRisk.LOW,
        resource="capability:example.read@1",
    )

    policy = create_production_action_policy(
        security, (rule,), tmp_path / "production-audit.sqlite3"
    )

    assert isinstance(policy._audit, SQLiteActionAuditRecorder)
    assert policy._audit.verify_integrity()


def test_policy_lifecycle_persists_correlation_without_raw_arguments(tmp_path) -> None:
    security = SecurityManager()
    security.grant(Role.USER, Permission.EXECUTE)
    identity = SecurityIdentity("audit-user", "Audit User", {Role.USER})
    security.register_identity(
        identity,
        SecurityCredentials("audit-user", "test-secret"),
    )
    recorder = SQLiteActionAuditRecorder(tmp_path / "actions.sqlite3")
    policy = ActionPolicy(
        security,
        (
            ActionRule(
                ActionType.CAPABILITY,
                "capability:account.read",
                risk=ActionRisk.LOW,
                resource="capability:account.read@1",
            ),
        ),
        audit_recorder=recorder,
    )
    action = ProposedAction(
        identity.id,
        ActionType.CAPABILITY,
        "capability:account.read",
        {"credential": "raw-secret-value"},
        "capability:account.read@1",
        ActionOrigin.USER,
    )

    receipt = policy.authorize_and_issue_receipt(identity, action)
    assert policy.consume_receipt(receipt, identity, action)
    policy.record_outcome(identity, action, succeeded=True, detail="completed")

    persisted = recorder.events
    assert len(persisted) == 3
    assert {item.correlation_id for item in persisted} == {action.correlation_id}
    assert "raw-secret-value" not in (tmp_path / "actions.sqlite3").read_text(
        encoding="utf-8", errors="ignore"
    )
    assert recorder.verify_integrity()


def test_production_policy_rejects_relative_audit_database_path() -> None:
    security = SecurityManager()
    rule = ActionRule(
        ActionType.CAPABILITY,
        "capability:example.read",
        risk=ActionRisk.LOW,
        resource="capability:example.read@1",
    )
    with pytest.raises(ValueError, match="absolute filesystem path"):
        create_production_action_policy(security, (rule,), "relative/audit.sqlite3")
