"""
Capability manager for the Sentinel Capabilities subsystem.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from sentinel.capabilities.capability import BaseCapability, _CapabilityDispatchGrant
from sentinel.capabilities.exceptions import (
    CapabilityDisabledError,
    CapabilityExecutionError,
    CapabilityNotFoundError,
)
from sentinel.capabilities.metadata import CapabilityMetadata
from sentinel.capabilities.registry import CapabilityRegistry
from sentinel.capabilities.validation import (
    CapabilityArgumentValidationError,
    validate_capability_arguments,
)
from sentinel.security.action_policy import (
    ActionApproval,
    ActionOrigin,
    ActionPolicy,
    ActionPolicyError,
    ActionType,
    ProposedAction,
)
from sentinel.security.identity import SecurityIdentity


class CapabilityManager:
    """
    Manages capability execution.

    The manager acts as the runtime layer between the registry
    and the rest of Sentinel OS.
    """

    def __init__(
        self,
        registry: CapabilityRegistry | None = None,
        *,
        action_policy: ActionPolicy | None = None,
    ) -> None:
        self._registry = registry if registry is not None else CapabilityRegistry()
        self._action_policy = action_policy

    @property
    def action_policy(self) -> ActionPolicy | None:
        """Return the policy required for direct capability execution."""
        return self._action_policy

    def _bind_action_policy(self, action_policy: ActionPolicy) -> None:
        """Bind a composition-supplied policy without replacing an existing one."""
        if self._action_policy is not None and self._action_policy is not action_policy:
            raise ValueError("CapabilityManager already uses another action policy.")
        self._action_policy = action_policy

    @property
    def registry(self) -> CapabilityRegistry:
        """Return the capability registry."""
        return self._registry

    def register(
        self,
        capability: BaseCapability,
    ) -> None:
        """Register a capability."""
        self._registry.register(capability)

    def unregister(
        self,
        capability_id: str,
    ) -> None:
        """Unregister a capability."""
        self._registry.unregister(capability_id)

    def get(self, capability_id: str) -> CapabilityMetadata:
        """Return safe metadata, never the executable capability instance."""
        return self._registry.get(capability_id)

    def execute(
        self,
        capability_id: str,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        **kwargs: Any,
    ) -> Any:
        """Execute a registered capability by ID."""
        capability = self._registry._get_instance(capability_id)
        return self._execute_instance(
            capability,
            identity=identity,
            approval=approval,
            origin=ActionOrigin.USER,
            **kwargs,
        )

    def _execute_admitted_instance(
        self,
        grant: _CapabilityDispatchGrant,
    ) -> Any:
        """Dispatch only a one-use grant created at final receipt admission."""
        try:
            return grant.capability._execute_admitted(grant)

        except (
            CapabilityDisabledError,
            CapabilityNotFoundError,
        ):
            raise
        except Exception:
            message = f"Capability '{grant.capability.id}' failed."
        raise CapabilityExecutionError(message)

    def execute_instance(
        self,
        capability: BaseCapability,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        **kwargs: Any,
    ) -> Any:
        """Execute through the USER-origin action policy boundary."""
        return self._execute_instance(
            capability,
            identity=identity,
            approval=approval,
            origin=ActionOrigin.USER,
            **kwargs,
        )

    def _execute_with_origin(
        self,
        capability_id: str,
        *,
        identity: SecurityIdentity | None,
        approval: ActionApproval | None,
        origin: ActionOrigin,
        **kwargs: Any,
    ) -> Any:
        """Trusted composition entrypoint for a non-USER origin."""
        capability = self._registry._get_instance(capability_id)
        return self._execute_instance(
            capability,
            identity=identity,
            approval=approval,
            origin=origin,
            **kwargs,
        )

    def _execute_instance(
        self,
        capability: BaseCapability,
        *,
        identity: SecurityIdentity | None,
        approval: ActionApproval | None,
        origin: ActionOrigin,
        **kwargs: Any,
    ) -> Any:
        """Internal dispatch with caller origin supplied by trusted composition."""
        if not isinstance(capability, BaseCapability):
            raise TypeError("capability must be a BaseCapability instance.")
        metadata = self._registry._metadata_for(capability)
        action = ProposedAction(
            principal_id=identity.id if identity is not None else "anonymous",
            action_type=ActionType.CAPABILITY,
            operation=f"capability:{capability.id}",
            resource=f"capability:{metadata.capability_id}@{metadata.version}",
            arguments=kwargs,
            origin=origin,
        )
        if self._action_policy is None:
            raise PermissionError("Capability execution requires an action policy.")
        normalized_arguments = _thaw_json(action.arguments)

        def validate_arguments() -> None:
            validate_capability_arguments(metadata.input_schema, normalized_arguments)

        arguments_json = json.dumps(
            normalized_arguments,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        try:
            receipt = self._action_policy.authorize_and_issue_receipt(
                identity,
                action,
                approval=approval,
                validate=validate_arguments,
            )
        except CapabilityArgumentValidationError:
            self._action_policy.record_outcome(
                identity,
                action,
                succeeded=False,
                detail="invalid_arguments",
                approval=approval,
            )
            raise
        grants: list[_CapabilityDispatchGrant] = []

        def commit_admission() -> bool:
            if identity is None or self._action_policy is None:
                raise ActionPolicyError(
                    "Capability execution requires identity and policy."
                )
            grant = self._registry._issue_dispatch_grant(
                capability,
                arguments_json,
                identity=identity,
                action_policy=self._action_policy,
                approval=approval,
                origin=origin,
            )
            grants.append(grant)
            return True

        try:
            committed = self._action_policy.consume_receipt(
                receipt,
                identity,
                action,
                on_admitted=commit_admission,
            )
            if not committed or len(grants) != 1:
                raise ActionPolicyError(
                    "Capability admission did not commit exactly once."
                )

            policy_identity = identity
            if policy_identity is None:
                raise ActionPolicyError(
                    "An authenticated identity is required."
                )

            self._action_policy.record_execution_started(
                policy_identity,
                action,
                approval=approval,
            )
            result = self._execute_admitted_instance(grants[0])

        except ActionPolicyError:
            raise
        except Exception:
            self._action_policy.record_outcome(
                identity,
                action,
                succeeded=False,
                detail="capability_failed",
                approval=approval,
            )
            raise
        finally:
            for grant in grants:
                self._registry._finalize_grant(grant)

        self._action_policy.record_outcome(
            identity,
            action,
            succeeded=True,
            detail="completed",
            approval=approval,
        )
        return result

    def list(self) -> list[CapabilityMetadata]:
        """Return detached metadata snapshots, never executable instances."""
        return self._registry.list()

    def exists(
        self,
        capability_id: str,
    ) -> bool:
        """Return True if the capability exists."""
        return self._registry.exists(capability_id)

    def clear(self) -> None:
        """Remove all registered capabilities."""
        self._registry.clear()


def _thaw_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(item) for item in value]
    return value
