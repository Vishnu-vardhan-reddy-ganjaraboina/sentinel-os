"""Durable, action-bound human approval requests backed by SQLite."""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from threading import RLock
from types import MappingProxyType
from typing import Any
from uuid import uuid4

from sentinel.security.action_policy import (
    ActionApproval,
    ActionAuditEvent,
    ActionOrigin,
    ActionRisk,
    ActionType,
    ProposedAction,
)
from sentinel.security.audit import SQLiteActionAuditRecorder
from sentinel.security.constants import Permission
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager

_MAX_APPROVAL_TTL = 900


class ApprovalState(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"
    CONSUMED = "consumed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """Safe approval view; raw action arguments and secrets are not retained."""

    approval_id: str
    principal_id: str
    action_type: ActionType
    operation: str
    resource: str | None
    origin: ActionOrigin
    action_fingerprint: str
    rule_fingerprint: str
    risk: ActionRisk
    status: ApprovalState
    created_at: datetime
    expires_at: datetime
    display_arguments: Mapping[str, Any]
    approver_id: str | None = None
    decided_at: datetime | None = None


class SQLiteApprovalService:
    """Persist approval lifecycle and atomically consume exact approvals.

    The pending view contains operation metadata and fingerprints, not
    arguments. A human interface must use a trusted, policy-defined display
    mechanism for any argument details; arbitrary arguments are never
    persisted here.
    """

    def __init__(
        self,
        database: str | Path,
        security: SecurityManager,
        audit_recorder: SQLiteActionAuditRecorder,
    ) -> None:
        if not isinstance(security, SecurityManager):
            raise TypeError("security must be a SecurityManager.")
        if not isinstance(audit_recorder, SQLiteActionAuditRecorder):
            raise TypeError("audit_recorder must be a SQLiteActionAuditRecorder.")
        self.database = Path(database).expanduser().resolve()
        if self.database != audit_recorder.database:
            raise ValueError("approval and action audit must share one database.")
        self._security = security
        self._audit = audit_recorder
        self._lock = RLock()
        with closing(self._connect()) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS action_approvals (
                    approval_id TEXT PRIMARY KEY,
                    principal_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    resource TEXT,
                    origin TEXT NOT NULL,
                    action_fingerprint TEXT NOT NULL,
                    rule_fingerprint TEXT NOT NULL,
                    risk TEXT NOT NULL,
                    status TEXT NOT NULL,
                    correlation_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    approver_id TEXT,
                    decided_at TEXT,
                    consumed_at TEXT,
                    display_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(action_approvals)")
            }
            if "display_json" not in columns:
                connection.execute(
                    "ALTER TABLE action_approvals ADD COLUMN "
                    "display_json TEXT NOT NULL DEFAULT '{}'"
                )

    @property
    def security(self) -> SecurityManager:
        """Return the authority used for approver and owner checks."""
        return self._security

    @property
    def audit_recorder(self) -> SQLiteActionAuditRecorder:
        """Return the durable audit recorder shared with approval state."""
        return self._audit

    def request(
        self,
        identity: SecurityIdentity,
        action: ProposedAction,
        *,
        rule_fingerprint: str,
        risk: ActionRisk,
        ttl_seconds: float,
        display_arguments: Mapping[str, Any],
    ) -> ActionApproval:
        """Create a pending request for the exact immutable action."""
        ttl = _validate_ttl(ttl_seconds)
        if not isinstance(identity, SecurityIdentity):
            raise TypeError("identity must be a SecurityIdentity.")
        if not isinstance(action, ProposedAction):
            raise TypeError("action must be a ProposedAction.")
        if action.principal_id != identity.id:
            raise PermissionError("Action principal does not match the identity.")
        if risk not in {ActionRisk.HIGH, ActionRisk.CRITICAL}:
            raise ValueError("Only high-risk actions require human approval.")
        if not isinstance(rule_fingerprint, str) or not rule_fingerprint:
            raise ValueError("rule_fingerprint must be a non-empty string.")
        if not isinstance(display_arguments, Mapping) or any(
            not isinstance(key, str)
            or not isinstance(value, (str, int, float, bool, type(None)))
            for key, value in display_arguments.items()
        ):
            raise TypeError("display_arguments must contain JSON scalar values.")
        if self._security.get_identity(identity.id) is not identity:
            raise PermissionError("Identity is not registered.")

        now = datetime.now(UTC)
        expiry = now + timedelta(seconds=ttl)
        approval_id = uuid4().hex
        view = _ApprovalRow(
            approval_id=approval_id,
            principal_id=identity.id,
            action_type=action.action_type,
            operation=action.operation,
            resource=action.resource,
            origin=action.origin,
            action_fingerprint=action.fingerprint,
            rule_fingerprint=rule_fingerprint,
            risk=risk,
            status=ApprovalState.PENDING,
            correlation_id=action.correlation_id,
            created_at=now,
            expires_at=expiry,
            approver_id=None,
            decided_at=None,
            display_json=json.dumps(
                dict(display_arguments),
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ),
        )
        with self._lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._require_valid_audit_chain(connection)
                self._insert_row(connection, view)
                self._record_event(
                    connection,
                    view,
                    phase="approval_requested",
                    allowed=True,
                    actor_id=identity.id,
                )
            except Exception:
                connection.rollback()
                raise
            else:
                connection.commit()
        return ActionApproval(approval_id)

    def pending_requests(
        self,
        approver: SecurityIdentity,
    ) -> tuple[ApprovalRequest, ...]:
        """List pending requests for an authenticated approver."""
        self._require_approver(approver)
        self._expire_pending()
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM action_approvals WHERE status = ? "
                "ORDER BY created_at, approval_id",
                (ApprovalState.PENDING.value,),
            ).fetchall()
        return tuple(_public_request(_row(row)) for row in rows)

    def get_request(
        self,
        approval_id: str,
        identity: SecurityIdentity,
    ) -> ApprovalRequest | None:
        """Return a request only to its owner or an authorized approver."""
        if not isinstance(identity, SecurityIdentity):
            raise TypeError("identity must be a SecurityIdentity.")
        if self._security.get_identity(identity.id) is not identity:
            return None
        is_owner = False
        row = self._load_row(approval_id)
        if row is None:
            return None
        is_owner = row.principal_id == identity.id
        if not is_owner and not self._security.authorize(
            identity,
            Permission.APPROVE,
        ):
            return None
        return _public_request(row)

    def decide(
        self,
        approval_id: str,
        approver: SecurityIdentity,
        *,
        approved: bool,
    ) -> ApprovalRequest:
        """Approve or deny a pending request exactly once."""
        self._require_approver(approver)
        if not isinstance(approved, bool):
            raise TypeError("approved must be a boolean.")
        now = datetime.now(UTC)
        with self._lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._require_valid_audit_chain(connection)
                current = self._select_row(connection, approval_id)
                if current is None:
                    raise KeyError("Approval request was not found.")
                if current.status is not ApprovalState.PENDING:
                    raise PermissionError("Approval request is no longer pending.")
                if current.expires_at <= now:
                    expired = _with_status(current, ApprovalState.EXPIRED, now)
                    self._update_row(connection, expired)
                    self._record_event(
                        connection,
                        expired,
                        phase="approval_expired",
                        allowed=False,
                        actor_id=approver.id,
                    )
                    connection.commit()
                    raise TimeoutError("Approval request has expired.")
                if approver.id == current.principal_id and approved:
                    raise PermissionError(
                        "An action owner cannot approve their own request."
                    )
                state = ApprovalState.APPROVED if approved else ApprovalState.DENIED
                decided = _with_decision(current, state, approver.id, now)
                self._update_row(connection, decided)
                self._record_event(
                    connection,
                    decided,
                    phase=("approval_approved" if approved else "approval_denied"),
                    allowed=approved,
                    actor_id=approver.id,
                )
            except Exception:
                if connection.in_transaction:
                    connection.rollback()
                raise
            else:
                connection.commit()
        return _public_request(decided)

    def cancel(
        self,
        approval_id: str,
        identity: SecurityIdentity,
    ) -> ApprovalRequest:
        """Cancel a pending request owned by the authenticated principal."""
        if self._security.get_identity(identity.id) is not identity:
            raise PermissionError("Identity is not registered.")
        now = datetime.now(UTC)
        with self._lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._require_valid_audit_chain(connection)
                current = self._select_row(connection, approval_id)
                if current is None or current.principal_id != identity.id:
                    raise KeyError("Approval request was not found.")
                if current.status is not ApprovalState.PENDING:
                    raise PermissionError("Approval request is no longer pending.")
                cancelled = _with_status(current, ApprovalState.CANCELLED, now)
                self._update_row(connection, cancelled)
                self._record_event(
                    connection,
                    cancelled,
                    phase="approval_cancelled",
                    allowed=True,
                    actor_id=identity.id,
                )
            except Exception:
                connection.rollback()
                raise
            else:
                connection.commit()
        return _public_request(cancelled)

    def consume(
        self,
        approval: ActionApproval,
        *,
        principal_id: str,
        action_fingerprint: str,
        rule_fingerprint: str,
    ) -> bool:
        """Consume one approved record only for its exact action and policy."""
        if not isinstance(approval, ActionApproval):
            return False
        now = datetime.now(UTC)
        with self._lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._require_valid_audit_chain(connection)
                current = self._select_row(connection, approval.approval_id)
                if current is None or current.status is not ApprovalState.APPROVED:
                    connection.rollback()
                    return False
                if current.expires_at <= now:
                    expired = _with_status(current, ApprovalState.EXPIRED, now)
                    self._update_row(connection, expired)
                    self._record_event(
                        connection,
                        expired,
                        phase="approval_expired",
                        allowed=False,
                        actor_id="system",
                    )
                    connection.commit()
                    return False
                if (
                    current.principal_id != principal_id
                    or current.action_fingerprint != action_fingerprint
                    or current.rule_fingerprint != rule_fingerprint
                ):
                    connection.rollback()
                    return False
                consumed = _with_status(current, ApprovalState.CONSUMED, now)
                self._update_row(connection, consumed, consumed_at=now)
                self._record_event(
                    connection,
                    consumed,
                    phase="approval_consumed",
                    allowed=True,
                    actor_id=principal_id,
                )
            except Exception:
                connection.rollback()
                return False
            else:
                connection.commit()
                return True

    def _expire_pending(self) -> None:
        now = datetime.now(UTC)
        with self._lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._require_valid_audit_chain(connection)
                rows = connection.execute(
                    "SELECT * FROM action_approvals WHERE status = ?",
                    (ApprovalState.PENDING.value,),
                ).fetchall()
                for values in rows:
                    current = _row(values)
                    if current.expires_at <= now:
                        expired = _with_status(current, ApprovalState.EXPIRED, now)
                        self._update_row(connection, expired)
                        self._record_event(
                            connection,
                            expired,
                            phase="approval_expired",
                            allowed=False,
                            actor_id="system",
                        )
            except Exception:
                connection.rollback()
                raise
            else:
                connection.commit()

    def _require_approver(self, identity: SecurityIdentity) -> None:
        if (
            not isinstance(identity, SecurityIdentity)
            or self._security.get_identity(identity.id) is not identity
            or not self._security.authorize(identity, Permission.APPROVE)
        ):
            raise PermissionError("An authenticated approver is required.")

    def _require_valid_audit_chain(self, connection: sqlite3.Connection) -> None:
        if not self._audit.verify_in_transaction(connection):
            raise RuntimeError("Action audit integrity verification failed.")

    def _insert_row(self, connection: sqlite3.Connection, row: _ApprovalRow) -> None:
        connection.execute(
            "INSERT INTO action_approvals "
            "(approval_id, principal_id, action_type, operation, resource, origin, "
            "action_fingerprint, rule_fingerprint, risk, status, correlation_id, "
            "created_at, expires_at, approver_id, decided_at, consumed_at, "
            "display_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            _sql_values(row),
        )

    def _update_row(
        self,
        connection: sqlite3.Connection,
        row: _ApprovalRow,
        *,
        consumed_at: datetime | None = None,
    ) -> None:
        connection.execute(
            "UPDATE action_approvals SET status = ?, approver_id = ?, "
            "decided_at = ?, consumed_at = ? WHERE approval_id = ?",
            (
                row.status.value,
                row.approver_id,
                None if row.decided_at is None else row.decided_at.isoformat(),
                None if consumed_at is None else consumed_at.isoformat(),
                row.approval_id,
            ),
        )

    def _record_event(
        self,
        connection: sqlite3.Connection,
        row: _ApprovalRow,
        *,
        phase: str,
        allowed: bool,
        actor_id: str,
    ) -> None:
        self._audit.record_in_transaction(
            connection,
            ActionAuditEvent(
                timestamp=datetime.now(UTC),
                principal_id=row.principal_id,
                action_type="approval",
                operation=row.operation,
                resource=row.resource,
                action_fingerprint=row.action_fingerprint,
                phase=phase,
                allowed=allowed,
                detail=None if allowed else phase,
                correlation_id=row.correlation_id,
                actor_id=actor_id,
                approval_reference=row.approval_id,
                rule_fingerprint=row.rule_fingerprint,
            ),
        )

    def _load_row(self, approval_id: str) -> _ApprovalRow | None:
        with closing(self._connect()) as connection:
            return self._select_row(connection, approval_id)

    @staticmethod
    def _select_row(
        connection: sqlite3.Connection,
        approval_id: str,
    ) -> _ApprovalRow | None:
        row = connection.execute(
            "SELECT * FROM action_approvals WHERE approval_id = ?",
            (approval_id,),
        ).fetchone()
        return None if row is None else _row(row)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.database, timeout=5.0)


@dataclass(frozen=True, slots=True)
class _ApprovalRow:
    approval_id: str
    principal_id: str
    action_type: ActionType
    operation: str
    resource: str | None
    origin: ActionOrigin
    action_fingerprint: str
    rule_fingerprint: str
    risk: ActionRisk
    status: ApprovalState
    correlation_id: str
    created_at: datetime
    expires_at: datetime
    approver_id: str | None
    decided_at: datetime | None
    display_json: str


def _validate_ttl(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("ttl_seconds must be a number.")
    try:
        valid = math.isfinite(value) and 0 < value <= _MAX_APPROVAL_TTL
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(
            f"ttl_seconds must be positive and at most {_MAX_APPROVAL_TTL}."
        )
    return float(value)


def _sql_values(row: _ApprovalRow) -> tuple[object, ...]:
    return (
        row.approval_id,
        row.principal_id,
        row.action_type.value,
        row.operation,
        row.resource,
        row.origin.value,
        row.action_fingerprint,
        row.rule_fingerprint,
        row.risk.value,
        row.status.value,
        row.correlation_id,
        row.created_at.isoformat(),
        row.expires_at.isoformat(),
        row.approver_id,
        None if row.decided_at is None else row.decided_at.isoformat(),
        None,
        row.display_json,
    )


def _row(values: tuple[object, ...]) -> _ApprovalRow:
    return _ApprovalRow(
        approval_id=str(values[0]),
        principal_id=str(values[1]),
        action_type=ActionType(str(values[2])),
        operation=str(values[3]),
        resource=None if values[4] is None else str(values[4]),
        origin=ActionOrigin(str(values[5])),
        action_fingerprint=str(values[6]),
        rule_fingerprint=str(values[7]),
        risk=ActionRisk(str(values[8])),
        status=ApprovalState(str(values[9])),
        correlation_id=str(values[10]),
        created_at=datetime.fromisoformat(str(values[11])),
        expires_at=datetime.fromisoformat(str(values[12])),
        approver_id=None if values[13] is None else str(values[13]),
        decided_at=(
            None if values[14] is None else datetime.fromisoformat(str(values[14]))
        ),
        display_json=str(values[16]) if len(values) > 16 else "{}",
    )


def _public_request(row: _ApprovalRow) -> ApprovalRequest:
    return ApprovalRequest(
        approval_id=row.approval_id,
        principal_id=row.principal_id,
        action_type=row.action_type,
        operation=row.operation,
        resource=row.resource,
        origin=row.origin,
        action_fingerprint=row.action_fingerprint,
        rule_fingerprint=row.rule_fingerprint,
        risk=row.risk,
        status=row.status,
        created_at=row.created_at,
        expires_at=row.expires_at,
        approver_id=row.approver_id,
        decided_at=row.decided_at,
        display_arguments=MappingProxyType(json.loads(row.display_json)),
    )


def _with_status(
    row: _ApprovalRow,
    status: ApprovalState,
    when: datetime,
) -> _ApprovalRow:
    return _with_decision(row, status, row.approver_id, when)


def _with_decision(
    row: _ApprovalRow,
    status: ApprovalState,
    approver_id: str | None,
    when: datetime,
) -> _ApprovalRow:
    return _ApprovalRow(
        approval_id=row.approval_id,
        principal_id=row.principal_id,
        action_type=row.action_type,
        operation=row.operation,
        resource=row.resource,
        origin=row.origin,
        action_fingerprint=row.action_fingerprint,
        rule_fingerprint=row.rule_fingerprint,
        risk=row.risk,
        status=status,
        correlation_id=row.correlation_id,
        created_at=row.created_at,
        expires_at=row.expires_at,
        approver_id=approver_id,
        decided_at=when,
        display_json=row.display_json,
    )
