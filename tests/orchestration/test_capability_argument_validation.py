from __future__ import annotations

from typing import Any

import pytest

from sentinel.brain.intent import Intent
from sentinel.brain.intent_resolver import IntentResolver
from sentinel.brain.manager import BrainManager
from sentinel.capabilities.capability import BaseCapability
from sentinel.capabilities.constants import CapabilityCategory
from sentinel.capabilities.manager import CapabilityManager
from sentinel.capabilities.metadata import CapabilityMetadata
from sentinel.orchestration.exceptions import OrchestrationExecutionError
from sentinel.orchestration.manager import OrchestrationManager
from sentinel.security.action_policy import (
    ActionPolicy,
    ActionRisk,
    ActionRule,
    ActionType,
    InMemoryActionAuditRecorder,
)
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.exceptions import AuthorizationError
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager


class ValidationTestCapability(BaseCapability):
    """Capability that records whether execution was reached."""

    def __init__(self, input_schema: dict[str, Any]) -> None:
        super().__init__(
            CapabilityMetadata(
                capability_id="test.validation",
                name="Validation Test",
                description="Tests orchestration argument validation.",
                category=CapabilityCategory.CUSTOM,
                input_schema=input_schema,
            )
        )
        self.run_called = False

    def run(self, **kwargs: Any) -> dict[str, Any]:
        self.run_called = True
        return dict(kwargs)


class FixedIntentResolver(IntentResolver):
    """Resolver returning a predetermined capability and arguments."""

    def __init__(self, arguments: dict[str, Any]) -> None:
        self.arguments = arguments

    def resolve(
        self,
        input: str,
        context: dict[str, Any] | None = None,
    ) -> Intent:
        return Intent(
            name="test_request",
            input=input,
            capability_id="test.validation",
            arguments=self.arguments,
            context=context or {},
        )


def make_security(
    authorized: bool,
) -> tuple[SecurityManager, SecurityIdentity]:
    security = SecurityManager()
    if authorized:
        security.grant(Role.USER, [Permission.EXECUTE])

    identity = SecurityIdentity(
        "test.user",
        "Test User",
        {Role.USER},
    )
    security.register_identity(
        identity,
        SecurityCredentials("test.user", "test-password"),
    )
    return security, identity


def make_manager(
    capability: ValidationTestCapability,
    arguments: dict[str, Any],
    authorized: bool,
) -> OrchestrationManager:
    capabilities = CapabilityManager()
    capabilities.register(capability)
    security, identity = make_security(authorized)
    brain = BrainManager(
        intent_resolver=FixedIntentResolver(arguments),
    )
    return OrchestrationManager(
        brain=brain,
        capabilities=capabilities,
        security=security,
        identity=identity,
        action_policy=ActionPolicy(
            security,
            (
                ActionRule(
                    ActionType.CAPABILITY,
                    "capability:test.validation",
                    risk=ActionRisk.LOW,
                    resource_prefix="capability:test.validation@",
                ),
            ),
            audit_recorder=InMemoryActionAuditRecorder(),
        ),
    )


def test_invalid_arguments_never_execute_capability() -> None:
    capability = ValidationTestCapability(
        {
            "type": "object",
            "properties": {"message": {"type": "string"}},
            "required": ["message"],
            "additionalProperties": False,
        }
    )
    manager = make_manager(
        capability,
        {"message": 123},
        authorized=True,
    )

    with pytest.raises(
        OrchestrationExecutionError,
        match="Invalid arguments for capability",
    ):
        manager.execute_goal(
            request_id="req.invalid.arguments",
            input="test invalid arguments",
        )

    assert capability.run_called is False


def test_authorization_precedes_schema_validation() -> None:
    capability = ValidationTestCapability(
        {"type": "not-a-valid-json-schema-type"}
    )
    manager = make_manager(
        capability,
        {},
        authorized=False,
    )

    with pytest.raises(AuthorizationError):
        manager.execute_goal(
            request_id="req.unauthorized.invalid.schema",
            input="test authorization order",
        )

    assert capability.run_called is False


def test_capability_disabled_during_authorization() -> None:
    capability = ValidationTestCapability(
        {
            "type": "object",
            "properties": {"message": {"type": "string"}},
            "required": ["message"],
            "additionalProperties": False,
        }
    )
    manager = make_manager(
        capability,
        {"message": "hello"},
        authorized=True,
    )

    action_policy = manager._action_policy
    assert action_policy is not None
    original_authorize = action_policy.authorize

    def disable_after_authorization_check(*args, **kwargs):
        result = original_authorize(*args, **kwargs)
        capability.disable()
        return result

    action_policy.authorize = disable_after_authorization_check

    with pytest.raises(OrchestrationExecutionError):
        manager.execute_goal(
            request_id="req.capability.disabled",
            input="test capability disabled during authorization",
        )

    assert capability.run_called is False



def test_permission_revoked_before_atomic_admission_prevents_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capability = ValidationTestCapability({"type": "object"})
    manager = make_manager(capability, {}, authorized=True)

    security = manager._security
    original_authorize_and_admit = security.authorize_and_admit

    def revoke_before_admission(
        identity: SecurityIdentity,
        permission: Permission,
        admission: Any,
    ) -> Any:
        security.revoke(Role.USER, Permission.EXECUTE)
        return original_authorize_and_admit(
            identity,
            permission,
            admission,
        )

    monkeypatch.setattr(
        security,
        "authorize_and_admit",
        revoke_before_admission,
    )

    with pytest.raises(AuthorizationError):
        manager.execute_goal(
            request_id="req.permission.revoked",
            input="test permission revoked before admission",
        )

    assert capability.run_called is False


def test_identity_unregistered_before_atomic_admission_prevents_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capability = ValidationTestCapability({"type": "object"})
    manager = make_manager(capability, {}, authorized=True)

    security = manager._security
    original_authorize_and_admit = security.authorize_and_admit

    def unregister_before_admission(
        identity: SecurityIdentity,
        permission: Permission,
        admission: Any,
    ) -> Any:
        security.unregister_identity(identity.id, "test.user")
        return original_authorize_and_admit(
            identity,
            permission,
            admission,
        )

    monkeypatch.setattr(
        security,
        "authorize_and_admit",
        unregister_before_admission,
    )

    with pytest.raises(AuthorizationError):
        manager.execute_goal(
            request_id="req.identity.unregistered",
            input="test identity unregistered before admission",
        )

    assert capability.run_called is False

def test_replacement_after_validation_never_executes_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = {
        "type": "object",
        "properties": {"message": {"type": "string"}},
        "required": ["message"],
        "additionalProperties": False,
    }

    original = ValidationTestCapability(schema)
    replacement = ValidationTestCapability(schema)

    manager = make_manager(
        original,
        {"message": "hello"},
        authorized=True,
    )

    capabilities = manager._capabilities

    registry = capabilities.registry
    original_issue_grant = registry._issue_dispatch_grant

    def replace_before_admission(capability, arguments_json):
        capabilities.unregister(capability.id)
        capabilities.register(replacement)
        return original_issue_grant(capability, arguments_json)

    monkeypatch.setattr(
        registry,
        "_issue_dispatch_grant",
        replace_before_admission,
    )
    with pytest.raises(OrchestrationExecutionError):
        manager.execute_goal(
            request_id="req.capability.replaced",
            input="test capability replacement",
        )

    assert original.run_called is False
    assert replacement.run_called is False
