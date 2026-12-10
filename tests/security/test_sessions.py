from __future__ import annotations

import time

import pytest

from sentinel.security.action_policy import InMemoryActionAuditRecorder
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.service import SecurityService


def create_security() -> tuple[SecurityService, SecurityIdentity, SecurityCredentials]:
    security = SecurityService()
    security.grant(Role.USER, {Permission.READ})
    identity = SecurityIdentity("session-user", "Session User", {Role.USER})
    credentials = SecurityCredentials("session-user", "session-secret")
    security.register_identity(identity, credentials)
    return security, identity, credentials


def test_session_requires_valid_credentials_and_resolves_identity() -> None:
    security, identity, credentials = create_security()

    assert security.create_session(
        SecurityCredentials(credentials.username, "wrong-secret")
    ) is None

    session = security.create_session(credentials)

    assert session is not None
    assert session.identity is identity
    assert security.resolve_session(session.token) == session
    assert session.token not in repr(session)


def test_session_rejects_modified_and_revoked_tokens() -> None:
    security, _, credentials = create_security()
    session = security.create_session(credentials)
    assert session is not None

    assert security.resolve_session(session.token + "x") is None
    assert security.revoke_session(session.token) is True
    assert security.resolve_session(session.token) is None
    assert security.revoke_session(session.token) is False


def test_session_expiry_is_enforced() -> None:
    security, _, credentials = create_security()
    session = security.create_session(credentials, ttl_seconds=0.02)
    assert session is not None

    time.sleep(0.04)

    assert security.resolve_session(session.token) is None


def test_session_expiry_is_audited_with_request_correlation() -> None:
    audit = InMemoryActionAuditRecorder()
    security = SecurityService(audit_recorder=audit)
    security.grant(Role.USER, {Permission.READ})
    identity = SecurityIdentity("expiry-user", "Expiry User", {Role.USER})
    credentials = SecurityCredentials("expiry-user", "expiry-secret")
    security.register_identity(identity, credentials)
    session = security.create_session(credentials, ttl_seconds=0.02)
    assert session is not None
    time.sleep(0.04)

    assert security.resolve_session(
        session.token,
        correlation_id="request-expired-session",
    ) is None
    assert audit.events[-1].phase == "session_expired"
    assert audit.events[-1].principal_id == identity.id
    assert audit.events[-1].correlation_id == "request-expired-session"


def test_unregistering_identity_revokes_sessions() -> None:
    security, identity, credentials = create_security()
    session = security.create_session(credentials)
    assert session is not None

    security.unregister_identity(identity.id, credentials.username)

    assert security.resolve_session(session.token) is None


@pytest.mark.parametrize("ttl", [0, -1, True, 86_401, float("inf")])
def test_session_rejects_invalid_expiry(ttl: float) -> None:
    security, _, credentials = create_security()

    with pytest.raises((TypeError, ValueError)):
        security.create_session(credentials, ttl_seconds=ttl)


def test_session_for_unregistered_identity_is_rejected() -> None:
    security = SecurityService()
    identity = SecurityIdentity("unregistered", "Unregistered", set())

    with pytest.raises(PermissionError, match="not registered"):
        security.create_session_for_identity(identity)


def test_active_session_check_rejects_revoked_and_forged_snapshots() -> None:
    from sentinel.security.session import SecuritySession

    security, identity, credentials = create_security()
    session = security.create_session(credentials)
    assert session is not None
    assert security.is_active_session(session) is True

    forged = SecuritySession(
        session_id=session.session_id,
        identity=SecurityIdentity(identity.id, identity.name, set(identity.roles)),
        issued_at=session.issued_at,
        expires_at=session.expires_at,
        token=session.token,
    )
    assert security.is_active_session(forged) is False

    assert security.revoke_session(session.token) is True
    assert security.is_active_session(session) is False


def test_active_session_check_rejects_unregistered_identity() -> None:
    security, identity, credentials = create_security()
    session = security.create_session(credentials)
    assert session is not None

    security.unregister_identity(identity.id, credentials.username)

    assert security.is_active_session(session) is False
