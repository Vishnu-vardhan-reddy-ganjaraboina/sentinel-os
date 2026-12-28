import pytest

from sentinel.capabilities.capability import BaseCapability
from sentinel.capabilities.constants import CapabilityCategory
from sentinel.capabilities.manager import CapabilityManager
from sentinel.capabilities.metadata import CapabilityMetadata
from sentinel.orchestration.models import OrchestrationRequest
from sentinel.orchestration.service import OrchestrationService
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


class EchoCapability(BaseCapability):
    """Safe test capability for service integration."""

    def __init__(self) -> None:
        super().__init__(
            CapabilityMetadata(
                capability_id="system.echo",
                name="System Echo",
                description="Returns the supplied message.",
                category=CapabilityCategory.CUSTOM,
            )
        )

    def run(
        self,
        **kwargs: object,
    ) -> dict[str, object]:
        return dict(kwargs)


def create_action_policy(security: SecurityManager) -> ActionPolicy:
    return ActionPolicy(
        security,
        (
            ActionRule(
                ActionType.CAPABILITY,
                "capability:system.echo",
                risk=ActionRisk.LOW,
                resource_prefix="capability:system.echo@",
            ),
        ),
        audit_recorder=InMemoryActionAuditRecorder(),
    )


def test_execute() -> None:
    service = OrchestrationService()

    request = OrchestrationRequest(
        request_id="req.1",
        input="hello",
    )

    result = service.execute(request)

    assert result.success is True


def test_can_execute() -> None:
    service = OrchestrationService()

    request = OrchestrationRequest(
        request_id="req.1",
        input="hello",
    )

    assert service.can_execute(request) is True


def test_can_execute_without_handler() -> None:
    service = OrchestrationService()

    request = OrchestrationRequest(
        request_id="req.1",
        input="hello",
    )

    assert service.can_execute(request) is True


def test_execute_without_handler() -> None:
    service = OrchestrationService()

    request = OrchestrationRequest(
        request_id="req.1",
        input="hello",
    )

    result = service.execute(request)

    assert result.success is True


def test_execute_capability() -> None:
    capabilities = CapabilityManager()
    capabilities.register(EchoCapability())

    security = SecurityManager()

    security.grant(
        Role.USER,
        [Permission.EXECUTE],
    )

    identity = SecurityIdentity(
        "user.1",
        "Test User",
        {Role.USER},
    )
    security.register_identity(
        identity,
        SecurityCredentials("user.1", "test-password"),
    )

    service = OrchestrationService(
        capabilities=capabilities,
        security=security,
        identity=identity,
        action_policy=create_action_policy(security),
    )

    request = OrchestrationRequest(
        request_id="req.1",
        input="hello",
        context={
            "capability_id": "system.echo",
            "capability_arguments": {
                "message": "hello",
            },
        },
    )

    result = service.execute(request)

    assert result.success is True
    assert isinstance(result.data, dict)

    assert result.data["capability_results"][0]["result"] == {
        "message": "hello",
    }


def test_execute_capability_without_permission() -> None:
    capabilities = CapabilityManager()
    capabilities.register(EchoCapability())

    security = SecurityManager()

    identity = SecurityIdentity(
        "user.1",
        "Test User",
        {Role.USER},
    )

    service = OrchestrationService(
        capabilities=capabilities,
        security=security,
        identity=identity,
        action_policy=create_action_policy(security),
    )

    request = OrchestrationRequest(
        request_id="req.denied",
        input="hello",
        context={
            "capability_id": "system.echo",
            "capability_arguments": {
                "message": "hello",
            },
        },
    )

    with pytest.raises(AuthorizationError):
        service.execute(request)


def test_execute_capability_without_identity() -> None:
    capabilities = CapabilityManager()
    capabilities.register(EchoCapability())

    service = OrchestrationService(
        capabilities=capabilities,
    )

    request = OrchestrationRequest(
        request_id="req.no-identity",
        input="hello",
        context={
            "capability_id": "system.echo",
        },
    )

    with pytest.raises(AuthorizationError):
        service.execute(request)


def test_service_execute_goal_is_available_through_public_api() -> None:
    service = OrchestrationService()

    result = service.execute_goal(
        request_id="service.goal.forward",
        input="summarize my request",
        context={"source": "service-test"},
    )

    assert result.success is True
    assert result.request_id == "service.goal.forward"
    assert isinstance(result.data, dict)
    assert result.data["request"] == "summarize my request"
    assert result.data["context"]["data"]["source"] == "service-test"
