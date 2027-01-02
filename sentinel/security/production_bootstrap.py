"""Environment-based bootstrap for production authentication."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from sentinel.security.action_policy import (
    ActionAuditRecorder,
    ActionPolicy,
    ActionRisk,
    ActionRule,
    ApprovalVerifier,
)
from sentinel.security.audit import SQLiteActionAuditRecorder
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager
from sentinel.security.service import SecurityService


def create_production_security_service(
    environ: Mapping[str, str] | None = None,
    *,
    audit_recorder: ActionAuditRecorder | None = None,
) -> SecurityService:
    """Create a fail-closed SecurityService using environment credentials."""
    source = os.environ if environ is None else environ

    username = source.get("SENTINEL_ADMIN_USERNAME", "")
    secret = source.get("SENTINEL_ADMIN_SECRET", "")

    if not isinstance(username, str) or not username.strip():
        raise RuntimeError(
            "Production authentication requires SENTINEL_ADMIN_USERNAME."
        )

    if not isinstance(secret, str) or not secret.strip():
        raise RuntimeError(
            "Production authentication requires SENTINEL_ADMIN_SECRET."
        )

    service = SecurityService(audit_recorder=audit_recorder)
    service.grant(
        Role.ADMIN,
        {
            Permission.READ,
            Permission.WRITE,
            Permission.EXECUTE,
            Permission.APPROVE,
            Permission.CONFIGURE,
        },
    )
    service.register_identity(
        SecurityIdentity(
            identity_id="sentinel-production-admin",
            name=username,
            roles={Role.ADMIN},
        ),
        SecurityCredentials(username=username, secret=secret),
    )
    service._enable_production_mode()
    return service


def create_production_action_policy(
    security: SecurityManager,
    rules: tuple[ActionRule, ...],
    audit_database: str | os.PathLike[str],
    *,
    approval_verifier: ApprovalVerifier | None = None,
    audit_recorder: SQLiteActionAuditRecorder | None = None,
    allow_empty: bool = False,
) -> ActionPolicy:
    """Build a deny-by-default action policy with durable local auditing.

    Callers must supply explicit rules unless ``allow_empty`` is deliberately
    enabled for a production deny-all policy. A verifier is mandatory whenever
    any rule permits a high-risk action; this function never invents an
    approval or allow-all rule.
    """
    if not isinstance(audit_database, (str, os.PathLike)):
        raise TypeError("audit_database must be an absolute filesystem path.")
    audit_path = Path(audit_database).expanduser()
    if not audit_path.is_absolute():
        raise ValueError("audit_database must be an absolute filesystem path.")
    audit_path = audit_path.resolve()
    if not isinstance(rules, tuple) or not all(
        isinstance(rule, ActionRule) for rule in rules
    ):
        raise TypeError("rules must be a tuple of ActionRule values.")
    if not rules and not allow_empty:
        raise ValueError("Production ActionPolicy requires explicit rules.")
    if not isinstance(allow_empty, bool):
        raise TypeError("allow_empty must be a Boolean.")
    if any(
        rule.risk in {ActionRisk.HIGH, ActionRisk.CRITICAL}
        for rule in rules
    ) and approval_verifier is None:
        raise RuntimeError(
            "High-risk production actions require a trusted approval verifier."
        )
    if audit_recorder is None:
        audit_recorder = SQLiteActionAuditRecorder(audit_path)
    elif not isinstance(audit_recorder, SQLiteActionAuditRecorder):
        raise TypeError(
            "audit_recorder must be a SQLiteActionAuditRecorder."
        )
    elif audit_recorder.database != audit_path:
        raise ValueError(
            "audit_recorder must target the configured audit database."
        )

    return ActionPolicy(
        security,
        rules,
        audit_recorder=audit_recorder,
        approval_verifier=approval_verifier,
    )
