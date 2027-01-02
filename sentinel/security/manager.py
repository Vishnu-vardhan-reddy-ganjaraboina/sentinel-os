from __future__ import annotations

import hashlib
import hmac
import math
import secrets
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import RLock
from typing import TypeVar
from uuid import uuid4

from sentinel.security.authenticator import (
    SecurityAuthenticator,
    _CredentialRecord,
)
from sentinel.security.authorizer import SecurityAuthorizer
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.session import SecuritySession

_T = TypeVar("_T")
_MAX_SESSION_SECONDS = 86_400


@dataclass(frozen=True, slots=True)
class _SessionRecord:
    token_digest: bytes
    identity: SecurityIdentity
    issued_at: datetime
    expires_at: datetime
    deadline: float


class SecurityManager:
    """High-level manager for security operations."""

    def __init__(self) -> None:
        self._authenticator = SecurityAuthenticator()
        self._authorizer = SecurityAuthorizer()
        self._identities: dict[str, SecurityIdentity] = {}
        self._identity_ids_by_username: dict[str, str] = {}
        self._sessions: dict[str, _SessionRecord] = {}
        self._expired_sessions: dict[str, _SessionRecord] = {}
        self._lock = RLock()
        self._generation = 0
        self._registration_token = object()


    def register_identity(
        self,
        identity: SecurityIdentity,
        credentials: SecurityCredentials,
    ) -> None:
        """Register an identity and its credentials atomically."""
        with self._lock:
            generation = self._generation

        record = self._authenticator._prepare(credentials)

        with self._lock:
            if generation != self._generation:
                raise RuntimeError(
                    "Security state changed during identity registration."
                )

            previous_identities = self._identities.copy()
            previous_username_map = self._identity_ids_by_username.copy()

            affected_usernames = {
                credentials.username,
                *(
                    username
                    for username, registered_id in (
                        self._identity_ids_by_username.items()
                    )
                    if registered_id == identity.id
                ),
            }

            previous_credentials: dict[str, _CredentialRecord | None] = {
                username: self._authenticator._snapshot(username)
                for username in affected_usernames
            }

            was_registered = self._identities.get(identity.id) is identity
            displaced_identities: set[SecurityIdentity] = set()

            previous_id = self._identity_ids_by_username.get(
                credentials.username
            )

            if previous_id is not None and previous_id != identity.id:
                previous_identity = self._identities.get(previous_id)
                if previous_identity is not None:
                    displaced_identities.add(previous_identity)

            previous_same_id = self._identities.get(identity.id)
            if previous_same_id is not None and previous_same_id is not identity:
                displaced_identities.add(previous_same_id)

            identity._protect_registration(self._registration_token)

            try:
                if previous_id is not None and previous_id != identity.id:
                    self._identities.pop(previous_id, None)

                for username, registered_id in list(
                    self._identity_ids_by_username.items()
                ):
                    if registered_id == identity.id:
                        self._identity_ids_by_username.pop(username, None)
                        self._authenticator.unregister(username)

                self._identities[identity.id] = identity
                self._identity_ids_by_username[credentials.username] = identity.id

                self._authenticator._commit(
                    credentials.username,
                    record,
                )

            except Exception:
                self._identities = previous_identities
                self._identity_ids_by_username = previous_username_map

                for username, previous_record in previous_credentials.items():
                    self._authenticator._restore(username, previous_record)

                if not was_registered:
                    identity._release_registration(self._registration_token)

                raise

            for previous_identity in displaced_identities:
                previous_identity._release_registration(
                    self._registration_token
                )


    def unregister_identity(
        self,
        identity_id: str,
        username: str,
    ) -> None:
        """Remove an identity only when the username belongs to it."""
        with self._lock:
            registered_id = self._identity_ids_by_username.get(username)
            if registered_id != identity_id:
                return

            self._identity_ids_by_username.pop(username, None)
            self._authenticator.unregister(username)

            identity = self._identities.pop(identity_id, None)
            if identity is not None:
                identity._release_registration(self._registration_token)
            self._revoke_identity_sessions_locked(identity_id)

    def is_registered_identity(self, identity: SecurityIdentity) -> bool:
        """Return whether this exact identity object is currently registered.

        Public identity IDs are not proof of authentication. This check uses
        object identity so a caller cannot forge an identity with a copied ID.
        """
        if not isinstance(identity, SecurityIdentity):
            return False
        with self._lock:
            return self._identities.get(identity.id) is identity

    def get_identity(
        self,
        identity_id: str,
    ) -> SecurityIdentity | None:
        """Retrieve an identity."""
        with self._lock:
            return self._identities.get(identity_id)

    def authenticate(
        self,
        credentials: SecurityCredentials,
    ) -> bool:
        """Authenticate credentials."""
        return self._authenticator.authenticate(credentials)

    def authenticate_identity(
        self,
        credentials: SecurityCredentials,
    ) -> SecurityIdentity | None:
        """Authenticate credentials and return their registered identity."""
        authenticated, verified_record = self._authenticator._authenticate_record(
            credentials
        )

        if not authenticated or verified_record is None:
            return None

        with self._lock:
            # Reject authentication if the credential record changed
            # while password verification was running.
            if (
                self._authenticator._snapshot(credentials.username)
                is not verified_record
            ):
                return None

            identity_id = self._identity_ids_by_username.get(credentials.username)
            if identity_id is None:
                return None

            return self._identities.get(identity_id)

    def create_session(
        self,
        credentials: SecurityCredentials,
        *,
        ttl_seconds: float = 3600,
    ) -> SecuritySession | None:
        """Authenticate credentials and issue an in-memory bearer session."""
        identity = self.authenticate_identity(credentials)
        if identity is None:
            return None
        return self.create_session_for_identity(identity, ttl_seconds=ttl_seconds)

    def create_session_for_identity(
        self,
        identity: SecurityIdentity,
        *,
        ttl_seconds: float = 3600,
    ) -> SecuritySession:
        """Issue a session after trusted request authentication."""
        ttl = _validate_session_ttl(ttl_seconds)
        if not isinstance(identity, SecurityIdentity):
            raise TypeError("identity must be a SecurityIdentity.")
        issued_at = datetime.now(UTC)
        expires_at = issued_at + timedelta(seconds=ttl)
        session_id = uuid4().hex
        token = f"{session_id}.{secrets.token_urlsafe(32)}"
        record = _SessionRecord(
            token_digest=hashlib.sha256(token.encode("ascii")).digest(),
            identity=identity,
            issued_at=issued_at,
            expires_at=expires_at,
            deadline=time.monotonic() + ttl,
        )
        with self._lock:
            self._expire_sessions_locked()
            if self._identities.get(identity.id) is not identity:
                raise PermissionError("Identity is not registered.")
            self._sessions[session_id] = record
        return SecuritySession(
            session_id=session_id,
            identity=identity,
            issued_at=issued_at,
            expires_at=expires_at,
            token=token,
        )

    def resolve_session(self, token: str) -> SecuritySession | None:
        """Resolve an unexpired session token to its registered identity."""
        session_id, separator, _secret = token.partition(".") if isinstance(
            token,
            str,
        ) else ("", "", "")
        if not separator or not session_id or not _secret:
            return None
        try:
            candidate = hashlib.sha256(token.encode("ascii")).digest()
        except UnicodeEncodeError:
            return None
        with self._lock:
            self._expire_sessions_locked()
            record = self._sessions.get(session_id)
            if record is None or not hmac.compare_digest(
                candidate,
                record.token_digest,
            ):
                return None
            if self._identities.get(record.identity.id) is not record.identity:
                self._sessions.pop(session_id, None)
                return None
            return SecuritySession(
                session_id=session_id,
                identity=record.identity,
                issued_at=record.issued_at,
                expires_at=record.expires_at,
                token=token,
            )

    def is_active_session(self, session: SecuritySession) -> bool:
        """Return whether this session snapshot still represents an active session.

        Session dataclass equality intentionally excludes bearer tokens and
        identity objects, so security checks must compare those fields
        explicitly rather than relying on value equality.
        """
        if not isinstance(session, SecuritySession):
            return False
        resolved = self.resolve_session(session.token)
        return bool(
            resolved is not None
            and resolved.session_id == session.session_id
            and resolved.identity is session.identity
            and hmac.compare_digest(resolved.token, session.token)
        )

    def consume_expired_session(self, token: str) -> SecuritySession | None:
        """Return one expired-session view for audit attribution, if valid."""
        if not isinstance(token, str):
            return None
        session_id, separator, secret = token.partition(".")
        if not separator or not session_id or not secret:
            return None
        try:
            candidate = hashlib.sha256(token.encode("ascii")).digest()
        except UnicodeEncodeError:
            return None
        with self._lock:
            self._expire_sessions_locked()
            record = self._expired_sessions.pop(session_id, None)
            if record is None or not hmac.compare_digest(
                candidate,
                record.token_digest,
            ):
                return None
            return SecuritySession(
                session_id=session_id,
                identity=record.identity,
                issued_at=record.issued_at,
                expires_at=record.expires_at,
                token=token,
            )

    def revoke_session(self, token: str) -> bool:
        """Revoke a bearer session using its complete secret token."""
        if not isinstance(token, str):
            return False
        session_id, separator, _secret = token.partition(".")
        if not separator or not session_id or not _secret:
            return False
        try:
            candidate = hashlib.sha256(token.encode("ascii")).digest()
        except UnicodeEncodeError:
            return False
        with self._lock:
            record = self._sessions.get(session_id)
            if record is None or not hmac.compare_digest(
                candidate,
                record.token_digest,
            ):
                return False
            del self._sessions[session_id]
            return True

    def revoke_session_for_identity(
        self,
        identity: SecurityIdentity,
        session_id: str,
    ) -> bool:
        """Revoke one session only when it belongs to the authenticated owner."""
        with self._lock:
            record = self._sessions.get(session_id)
            if (
                record is None
                or record.identity is not identity
                or self._identities.get(identity.id) is not identity
            ):
                return False
            del self._sessions[session_id]
            return True

    def authorize(
        self,
        identity: SecurityIdentity,
        permission: Permission,
    ) -> bool:
        """Authorize only a currently registered identity."""
        with self._lock:
            if self._identities.get(identity.id) is not identity:
                return False

            return self._authorizer.authorize(identity, permission)

    def authorize_session(
        self,
        session: SecuritySession,
        permission: Permission,
    ) -> bool:
        """Atomically admit a request using an active session and permission.

        The successful check under the security lock is the request-admission
        linearization point. Revocation or identity removal that acquires the
        lock first prevents admission. A request admitted first may finish
        after a concurrent revocation; callers must not treat revocation as
        cancellation of already-admitted application work.
        """
        if not isinstance(session, SecuritySession):
            return False
        try:
            candidate = hashlib.sha256(session.token.encode("ascii")).digest()
        except (AttributeError, UnicodeEncodeError):
            return False

        with self._lock:
            self._expire_sessions_locked()
            record = self._sessions.get(session.session_id)
            if (
                record is None
                or not hmac.compare_digest(candidate, record.token_digest)
                or record.identity is not session.identity
                or self._identities.get(session.identity.id) is not session.identity
            ):
                return False
            return self._authorizer.authorize(session.identity, permission)

    def authorize_and_admit(
        self,
        identity: SecurityIdentity,
        permission: Permission,
        admission: Callable[[], _T],
    ) -> _T:
        """Authorize an identity and admit work under one security lock.

        The callback must perform admission only. It must not execute
        capability code or perform long-running work.
        """
        with self._lock:
            if self._identities.get(identity.id) is not identity:
                raise PermissionError(
                    "Identity is not authorized to perform this operation."
                )

            if not self._authorizer.authorize(identity, permission):
                raise PermissionError(
                    "Identity is not authorized to perform this operation."
                )

            return admission()


    def add_role(
        self,
        identity: SecurityIdentity,
        role: Role,
    ) -> None:
        """Add a role to an identity registered with this manager."""
        with self._lock:
            if self._identities.get(identity.id) is not identity:
                raise PermissionError(
                    "Identity is not registered with this manager."
                )

            identity._add_role(role, self._registration_token)

    def remove_role(
        self,
        identity: SecurityIdentity,
        role: Role,
    ) -> None:
        """Remove a role from an identity registered with this manager."""
        with self._lock:
            if self._identities.get(identity.id) is not identity:
                raise PermissionError(
                    "Identity is not registered with this manager."
                )

            identity._remove_role(role, self._registration_token)

    def grant(
        self,
        role: Role,
        permissions: Permission | Iterable[Permission],
    ) -> None:
        """Grant one or more permissions to a role."""
        permission_set = (
            {permissions} if isinstance(permissions, Permission) else permissions
        )
        with self._lock:
            self._authorizer.grant(role, permission_set)

    def revoke(
        self,
        role: Role,
        permissions: Permission | Iterable[Permission],
    ) -> None:
        """Revoke one or more permissions from a role."""
        permission_set = (
            {permissions} if isinstance(permissions, Permission) else permissions
        )
        with self._lock:
            self._authorizer.revoke(role, permission_set)


    def clear(self) -> None:
        """Clear all registered identities and permissions."""
        with self._lock:
            self._generation += 1

            for identity in self._identities.values():
                identity._release_registration(self._registration_token)

            self._identities.clear()
            self._identity_ids_by_username.clear()
            self._sessions.clear()
            self._expired_sessions.clear()
            self._authenticator.clear()
            self._authorizer.clear()

    def _expire_sessions_locked(self) -> None:
        now = time.monotonic()
        expired = [
            session_id
            for session_id, record in self._sessions.items()
            if record.deadline <= now
        ]
        for session_id in expired:
            record = self._sessions.pop(session_id, None)
            if record is not None:
                self._expired_sessions[session_id] = record
        while len(self._expired_sessions) > 1024:
            self._expired_sessions.pop(next(iter(self._expired_sessions)))

    def _revoke_identity_sessions_locked(self, identity_id: str) -> None:
        expired = [
            session_id
            for session_id, record in self._sessions.items()
            if record.identity.id == identity_id
        ]
        for session_id in expired:
            self._sessions.pop(session_id, None)
        for session_id, record in tuple(self._expired_sessions.items()):
            if record.identity.id == identity_id:
                self._expired_sessions.pop(session_id, None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._identities)


def _validate_session_ttl(ttl_seconds: float) -> float:
    if isinstance(ttl_seconds, bool) or not isinstance(
        ttl_seconds,
        (int, float),
    ):
        raise TypeError("ttl_seconds must be a number.")
    try:
        valid = math.isfinite(ttl_seconds) and 0 < ttl_seconds <= _MAX_SESSION_SECONDS
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(
            f"ttl_seconds must be positive and no greater than {_MAX_SESSION_SECONDS}."
        )
    return float(ttl_seconds)
