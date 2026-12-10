"""
Authorized public service for the Sentinel Capabilities subsystem.

CapabilityManager remains a trusted composition primitive. Callers that
cross the public service boundary must provide a registered identity with
Permission.EXECUTE before any capability is invoked.
"""

from __future__ import annotations

from typing import Any

from sentinel.capabilities.capability import BaseCapability
from sentinel.capabilities.exceptions import (
    CapabilityExecutionError,
    CapabilityNotFoundError,
)
from sentinel.capabilities.manager import CapabilityManager
from sentinel.capabilities.metadata import CapabilityMetadata
from sentinel.security.action_policy import ActionApproval, ActionPolicy
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager


class CapabilityService:
    """Public capability API with identity-aware execution authorization."""

    def __init__(
        self,
        manager: CapabilityManager | None = None,
        *,
        security: SecurityManager | None = None,
        identity: SecurityIdentity | None = None,
        action_policy: ActionPolicy | None = None,
    ) -> None:
        self._manager = (
            manager
            if manager is not None
            else CapabilityManager(action_policy=action_policy)
        )
        if (
            action_policy is not None
            and self._manager.action_policy is not action_policy
        ):
            raise ValueError("CapabilityManager must use the supplied action policy.")
        if (
            security is not None
            and self._manager.action_policy is not None
            and self._manager.action_policy.security is not security
        ):
            raise ValueError("security must match the capability action policy.")
        self._identity = identity

    def register(self, capability: BaseCapability) -> None:
        """Register a capability."""
        self._manager.register(capability)

    def unregister(self, capability_id: str) -> None:
        """Unregister a capability."""
        self._manager.unregister(capability_id)

    def execute(
        self,
        capability_id: str,
        *,
        approval: ActionApproval | None = None,
        **kwargs: Any,
    ) -> Any:
        """Execute through the manager's mandatory action policy."""
        try:
            return self._manager.execute(
                capability_id,
                identity=self._identity,
                approval=approval,
                **kwargs,
            )
        except CapabilityNotFoundError as exc:
            raise CapabilityExecutionError(
                f"Capability '{capability_id}' is not registered."
            ) from exc

    def exists(self, capability_id: str) -> bool:
        """Return whether a capability is registered."""
        return self._manager.exists(capability_id)

    def list(self) -> list[CapabilityMetadata]:
        """Return registered capabilities."""
        return self._manager.list()

    def clear(self) -> None:
        """Remove all registered capabilities."""
        self._manager.clear()
