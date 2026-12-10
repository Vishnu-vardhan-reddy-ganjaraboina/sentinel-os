from __future__ import annotations

from sentinel.security.constants import Permission
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.service import SecurityService
from sentinel.security.session import SecuritySession

from .context import ControlContext
from .permissions import ControlPermission


class SecurityControlAuthorizer:
    """
    Control Plane authorization adapter backed by Sentinel SecurityService.

    This adapter translates Control Plane permissions into the existing
    Sentinel Security permission model.

    Mapping:
        ControlPermission.READ
            -> Permission.READ

        ControlPermission.CONTROL
            -> Permission.EXECUTE

    """

    __slots__ = ("_security",)

    _PERMISSION_MAP = {
        ControlPermission.READ: Permission.READ,
        ControlPermission.CONTROL: Permission.EXECUTE,
        ControlPermission.APPROVE: Permission.APPROVE,
    }

    def __init__(self, security: SecurityService) -> None:
        if not isinstance(security, SecurityService):
            raise TypeError("security must be a SecurityService.")

        self._security = security

    @classmethod
    def map_permission(
        cls,
        permission: ControlPermission,
    ) -> Permission:
        """Translate a Control Plane permission into a Security permission."""
        try:
            return cls._PERMISSION_MAP[permission]
        except KeyError as exc:
            raise ValueError(
                f"Unsupported control permission: '{permission}'."
            ) from exc

    def authenticate_identity(
        self,
        credentials: SecurityCredentials,
        *,
        correlation_id: str | None = None,
    ) -> SecurityIdentity | None:
        """Authenticate credentials and return the registered identity."""
        return self._security.authenticate_identity(
            credentials,
            correlation_id=correlation_id,
        )

    def authenticate_session(
        self,
        token: str,
        *,
        correlation_id: str | None = None,
    ) -> SecuritySession | None:
        """Resolve a non-revoked bearer session."""
        return self._security.resolve_session(
            token,
            correlation_id=correlation_id,
        )

    def is_allowed(
        self,
        context: ControlContext,
        permission: ControlPermission,
    ) -> bool:
        """Resolve the caller identity and check the required permission."""
        security_permission = self.map_permission(permission)

        identity = context.authenticated_identity
        if (
            identity is None
            or context.caller_id != identity.id
            or self._security.get_identity(identity.id) is not identity
        ):
            return False

        return self._security.authorize(
            identity,
            security_permission,
        )

    def require(
        self,
        context: ControlContext,
        permission: ControlPermission,
    ) -> None:
        """Require the caller to have the requested permission."""
        if not self.is_allowed(context, permission):
            raise PermissionError(
                f"Permission denied: "
                f"'{permission.value}' permission required."
            )
