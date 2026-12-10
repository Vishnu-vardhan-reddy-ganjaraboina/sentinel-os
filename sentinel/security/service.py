"""
Service layer for the Sentinel Security subsystem.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import UTC, datetime
from uuid import uuid4

from sentinel.security.action_policy import ActionAuditEvent, ActionAuditRecorder
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager
from sentinel.security.session import SecuritySession


class SecurityService:
    """
    Public service interface for the Security subsystem.
    """

    def __init__(
        self,
        *,
        audit_recorder: ActionAuditRecorder | None = None,
    ) -> None:
        self._manager = SecurityManager()
        self._audit_recorder = audit_recorder
        self._production_mode = False

    @property
    def security_manager(self) -> SecurityManager:
        """Return the authority used by trusted composition code."""
        return self._manager

    def _bind_audit_recorder(self, recorder: ActionAuditRecorder) -> None:
        """Bind the production recorder during trusted system composition."""
        if not callable(getattr(recorder, "record", None)):
            raise TypeError("recorder must provide record().")
        if self._audit_recorder is not None and self._audit_recorder is not recorder:
            existing_path = getattr(self._audit_recorder, "database", None)
            requested_path = getattr(recorder, "database", None)
            if existing_path is None or existing_path != requested_path:
                raise ValueError(
                    "SecurityService already has a different audit recorder."
                )
            return
        self._audit_recorder = recorder

    def _enable_production_mode(self) -> None:
        """Require authenticated administrative actors for later mutations."""
        self._production_mode = True

    def _require_admin_actor(self, actor: SecurityIdentity | None) -> None:
        if not self._production_mode:
            return
        if (
            not isinstance(actor, SecurityIdentity)
            or self._manager.get_identity(actor.id) is not actor
            or not self._manager.authorize(actor, Permission.CONFIGURE)
        ):
            raise PermissionError(
                "Production security changes require an authenticated "
                "CONFIGURE administrator."
            )

    def register_identity(
        self,
        identity: SecurityIdentity,
        credentials: SecurityCredentials,
        *,
        actor: SecurityIdentity | None = None,
    ) -> None:
        """
        Register an identity.
        """
        self._require_admin_actor(actor)
        self._record_security_event(
            phase="administrative_security_change",
            principal_id=identity.id,
            operation="identity.register",
            resource=f"principal:{identity.id}",
            allowed=True,
            actor_id="bootstrap" if actor is None else actor.id,
        )
        self._manager.register_identity(
            identity,
            credentials,
        )

    def unregister_identity(
        self,
        identity_id: str,
        username: str,
        *,
        actor: SecurityIdentity | None = None,
    ) -> None:
        """
        Remove an identity.
        """
        self._require_admin_actor(actor)
        self._record_security_event(
            phase="administrative_security_change",
            principal_id=identity_id,
            operation="identity.unregister",
            resource=f"principal:{identity_id}",
            allowed=True,
            actor_id="bootstrap" if actor is None else actor.id,
        )
        self._manager.unregister_identity(
            identity_id,
            username,
        )

    def get_identity(
        self,
        identity_id: str,
    ) -> SecurityIdentity | None:
        """
        Retrieve an identity.
        """
        return self._manager.get_identity(identity_id)

    def authenticate(
        self,
        credentials: SecurityCredentials,
    ) -> bool:
        """
        Authenticate credentials.
        """
        authenticated = self._manager.authenticate(credentials)
        try:
            self._record_security_event(
                phase=(
                    "authentication_success"
                    if authenticated
                    else "authentication_failure"
                ),
                principal_id="authenticated" if authenticated else "anonymous",
                operation="credentials.authenticate",
                allowed=authenticated,
            )
        except Exception:
            return False
        return authenticated

    def authenticate_identity(
        self,
        credentials: SecurityCredentials,
        *,
        correlation_id: str | None = None,
    ) -> SecurityIdentity | None:
        """
        Authenticate credentials and return the registered identity.
        """
        identity = self._manager.authenticate_identity(credentials)
        try:
            self._record_security_event(
                phase=(
                    "authentication_success"
                    if identity is not None
                    else "authentication_failure"
                ),
                principal_id=identity.id if identity is not None else "anonymous",
                operation="credentials.authenticate",
                allowed=identity is not None,
                correlation_id=correlation_id,
            )
        except Exception:
            return None
        return identity

    def create_session(
        self,
        credentials: SecurityCredentials,
        *,
        ttl_seconds: float = 3600,
    ) -> SecuritySession | None:
        """Authenticate credentials and issue a bounded bearer session."""
        identity = self.authenticate_identity(credentials)
        if identity is None:
            return None
        return self.create_session_for_identity(
            identity,
            ttl_seconds=ttl_seconds,
        )

    def create_session_for_identity(
        self,
        identity: SecurityIdentity,
        *,
        ttl_seconds: float = 3600,
        correlation_id: str | None = None,
    ) -> SecuritySession:
        """Issue a session for an identity authenticated by a trusted request."""
        session = self._manager.create_session_for_identity(
            identity,
            ttl_seconds=ttl_seconds,
        )
        try:
            self._record_security_event(
                phase="session_created",
                principal_id=identity.id,
                operation="session.create",
                resource=f"session:{session.session_id}",
                allowed=True,
                correlation_id=correlation_id,
            )
        except Exception as exc:
            self._manager.revoke_session(session.token)
            raise RuntimeError("Security audit recording failed.") from exc
        return session

    def resolve_session(
        self,
        token: str,
        *,
        correlation_id: str | None = None,
    ) -> SecuritySession | None:
        """Resolve an active token, rejecting expired or revoked sessions."""
        session = self._manager.resolve_session(token)
        expired_session = (
            None
            if session is not None
            else self._manager.consume_expired_session(token)
        )
        audited_session = session or expired_session
        try:
            self._record_security_event(
                phase=(
                    "authentication_success"
                    if session is not None
                    else "session_expired"
                    if expired_session is not None
                    else "authentication_failure"
                ),
                principal_id=(
                    audited_session.identity.id
                    if audited_session is not None
                    else "anonymous"
                ),
                operation="session.resolve",
                resource=(
                    f"session:{audited_session.session_id}"
                    if audited_session is not None
                    else None
                ),
                allowed=session is not None,
                correlation_id=correlation_id,
            )
        except Exception:
            return None
        return session

    def is_active_session(self, session: SecuritySession) -> bool:
        """Check that a previously issued session remains active.

        This is intended for trusted in-process policy gates. External request
        boundaries should resolve the presented bearer token instead.
        """
        return self._manager.is_active_session(session)

    def revoke_session(self, token: str) -> bool:
        """Revoke a bearer token during logout."""
        session = self._manager.resolve_session(token)
        revoked = self._manager.revoke_session(token)
        if revoked:
            try:
                self._record_security_event(
                    phase="session_revoked",
                    principal_id=(
                        session.identity.id if session is not None else "anonymous"
                    ),
                    operation="session.revoke",
                    resource=(
                        f"session:{session.session_id}"
                        if session is not None
                        else None
                    ),
                    allowed=True,
                )
            except Exception as exc:
                raise RuntimeError("Security audit recording failed.") from exc
        return revoked

    def revoke_session_for_identity(
        self,
        identity: SecurityIdentity,
        session_id: str,
        *,
        correlation_id: str | None = None,
    ) -> bool:
        """Revoke an owned session without resubmitting its bearer token."""
        revoked = self._manager.revoke_session_for_identity(identity, session_id)
        if revoked:
            self._record_security_event(
                phase="session_revoked",
                principal_id=identity.id,
                operation="session.revoke",
                resource=f"session:{session_id}",
                allowed=True,
                correlation_id=correlation_id,
            )
        return revoked

    def authorize(
        self,
        identity: SecurityIdentity,
        permission: Permission,
    ) -> bool:
        """
        Check whether an identity has a permission.
        """
        return self._manager.authorize(
            identity,
            permission,
        )

    def grant(
        self,
        role: Role,
        permissions: Iterable[Permission],
        *,
        actor: SecurityIdentity | None = None,
    ) -> None:
        """
        Grant permissions to a role.
        """
        self._require_admin_actor(actor)
        permission_values = (
            (permissions,)
            if isinstance(permissions, Permission)
            else tuple(permissions)
        )
        self._record_security_event(
            phase="administrative_security_change",
            principal_id="system" if actor is None else actor.id,
            operation="permission.grant",
            resource=(
                f"role:{role.value}:"
                + ",".join(sorted(permission.value for permission in permission_values))
            ),
            allowed=True,
            actor_id="bootstrap" if actor is None else actor.id,
        )
        self._manager.grant(role, permission_values)

    def revoke(
        self,
        role: Role,
        permissions: Iterable[Permission],
        *,
        actor: SecurityIdentity | None = None,
    ) -> None:
        """
        Revoke permissions from a role.
        """
        self._require_admin_actor(actor)
        permission_values = (
            (permissions,)
            if isinstance(permissions, Permission)
            else tuple(permissions)
        )
        self._record_security_event(
            phase="administrative_security_change",
            principal_id="system" if actor is None else actor.id,
            operation="permission.revoke",
            resource=(
                f"role:{role.value}:"
                + ",".join(sorted(permission.value for permission in permission_values))
            ),
            allowed=True,
            actor_id="bootstrap" if actor is None else actor.id,
        )
        self._manager.revoke(role, permission_values)

    def clear(self, *, actor: SecurityIdentity | None = None) -> None:
        """
        Remove all identities and permissions.
        """
        self._require_admin_actor(actor)
        self._record_security_event(
            phase="administrative_security_change",
            principal_id="system",
            operation="security.clear",
            allowed=True,
            actor_id="bootstrap" if actor is None else actor.id,
        )
        self._manager.clear()

    def __len__(self) -> int:
        return len(self._manager)

    def _record_security_event(
        self,
        *,
        phase: str,
        principal_id: str,
        operation: str,
        allowed: bool,
        resource: str | None = None,
        correlation_id: str | None = None,
        actor_id: str | None = None,
    ) -> None:
        if self._audit_recorder is None:
            return
        resolved_correlation_id = (
            correlation_id
            if isinstance(correlation_id, str) and correlation_id.strip()
            else uuid4().hex
        )
        fingerprint = hashlib.sha256(
            f"{phase}\0{principal_id}\0{operation}\0{resolved_correlation_id}".encode()
        ).hexdigest()
        self._audit_recorder.record(
            ActionAuditEvent(
                timestamp=datetime.now(UTC),
                principal_id=principal_id,
                action_type="security",
                operation=operation,
                resource=resource,
                action_fingerprint=fingerprint,
                phase=phase,
                allowed=allowed,
                detail=None if allowed else "authentication_failed",
                correlation_id=resolved_correlation_id,
                actor_id=actor_id or principal_id,
            )
        )
