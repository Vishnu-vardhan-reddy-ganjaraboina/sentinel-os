from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import pytest

from sentinel.execution.isolated_worker import IsolatedWorker
from sentinel.plugins.constants import PluginState
from sentinel.plugins.exceptions import PluginLoadError
from sentinel.plugins.secure_runtime import (
    PluginMetadata,
    SecurePluginRuntimeService,
)
from sentinel.runtime import AuthenticatedIdentityResolver
from sentinel.security.action_policy import (
    ActionApproval,
    ActionPolicy,
    ActionRisk,
    ActionRule,
    ActionType,
    InMemoryActionAuditRecorder,
)
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.service import SecurityService
from sentinel.security.session import SecuritySession
from tests.security_fixtures import plugin_hook_rule


@dataclass(frozen=True)
class PluginRuntimeFixture:
    service: SecurePluginRuntimeService
    owner_session: SecuritySession
    other_session: SecuritySession
    audit: InMemoryActionAuditRecorder



def _thaw_json(value: Any) -> Any:
    """Convert frozen JSON containers back to ordinary JSON containers."""
    if isinstance(value, Mapping):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(item) for item in value]
    return value

def _build_fixture(
    *,
    include_worker_rule: bool = True,
    worker_risk: ActionRisk = ActionRisk.LOW,
) -> PluginRuntimeFixture:
    security = SecurityService()
    security.grant(Role.USER, (Permission.EXECUTE,))

    owner = SecurityIdentity(
        "secure-plugin-owner",
        "Secure Plugin Owner",
        {Role.USER},
    )
    other = SecurityIdentity(
        "secure-plugin-other",
        "Secure Plugin Other",
        {Role.USER},
    )

    security.register_identity(
        owner,
        SecurityCredentials("secure-plugin-owner", "owner-secret"),
    )
    security.register_identity(
        other,
        SecurityCredentials("secure-plugin-other", "other-secret"),
    )

    owner_session = security.create_session_for_identity(owner)
    other_session = security.create_session_for_identity(other)

    plugin_operations = (
        "plugin:register@1",
        "plugin:unregister@1",
        "plugin:load@1",
        "plugin:enable@1",
        "plugin:disable@1",
        "plugin:unload@1",
    )
    rules = [
        ActionRule(
            ActionType.PLUGIN,
            operation,
            risk=ActionRisk.LOW,
            resource_prefix="plugin:",
        )
        for operation in plugin_operations
    ]

    if include_worker_rule:
        base_worker_rule = plugin_hook_rule("secure-test", "load")
        rules.append(
            ActionRule(
                base_worker_rule.action_type,
                base_worker_rule.operation,
                risk=worker_risk,
                resource=base_worker_rule.resource,
                argument_schema=_thaw_json(base_worker_rule.argument_schema),
                permission=base_worker_rule.permission,
                resource_prefix=base_worker_rule.resource_prefix,
            )
        )

    audit = InMemoryActionAuditRecorder()
    policy = ActionPolicy(
        security.security_manager,
        tuple(rules),
        audit_recorder=audit,
    )

    worker = IsolatedWorker(
        allowed_modules={"tests.execution.worker_fixtures"},
        action_policy=policy,
    )
    resolver = AuthenticatedIdentityResolver(security).resolve
    service = SecurePluginRuntimeService(
        worker,
        security,
        policy,
        resolver,
    )

    return PluginRuntimeFixture(
        service,
        owner_session,
        other_session,
        audit,
    )


def _register_plugin(fixture: PluginRuntimeFixture) -> PluginMetadata:
    return fixture.service.register(
        fixture.owner_session.token,
        "secure-test",
        "1.0.0",
        {
            "load": "tests.execution.worker_fixtures:plugin_hook",
        },
    )


def test_secure_plugin_registration_and_isolated_lifecycle() -> None:
    fixture = _build_fixture()

    registered = _register_plugin(fixture)

    assert registered == PluginMetadata(
        name="secure-test",
        version="1.0.0",
        plugin_type="extension",
        state="registered",
        owner_id="secure-plugin-owner",
    )

    loaded = fixture.service.load(
        fixture.owner_session.token,
        "secure-test",
    )

    assert loaded.state == PluginState.LOADED.value
    assert isinstance(loaded, PluginMetadata)
    assert not hasattr(loaded, "load")

    assert any(
        event.action_type == ActionType.PLUGIN.value
        and event.operation == "plugin:load@1"
        and event.phase == "completed"
        for event in fixture.audit.events
    )
    assert any(
        event.action_type == ActionType.WORKER.value
        and event.phase == "completed"
        for event in fixture.audit.events
    )


def test_secure_plugin_is_scoped_to_registration_owner() -> None:
    fixture = _build_fixture()
    _register_plugin(fixture)

    assert (
        fixture.service.get_plugin(
            fixture.other_session.token,
            "secure-test",
        )
        is None
    )
    assert fixture.service.list_plugins(
        fixture.other_session.token
    ) == ()

    with pytest.raises(PermissionError, match="unavailable"):
        fixture.service.load(
            fixture.other_session.token,
            "secure-test",
        )


def test_secure_plugin_rejects_invalid_session() -> None:
    fixture = _build_fixture()

    with pytest.raises(PermissionError, match="authenticated"):
        fixture.service.list_plugins("invalid-session-token")


def test_secure_plugin_api_does_not_accept_caller_selected_origin() -> None:
    fixture = _build_fixture()
    _register_plugin(fixture)

    with pytest.raises(TypeError):
        fixture.service.load(
            fixture.owner_session.token,
            "secure-test",
            origin="model",  # type: ignore[call-arg]
        )


def test_plugin_lifecycle_denial_prevents_worker_launch() -> None:
    fixture = _build_fixture(include_worker_rule=False)
    _register_plugin(fixture)

    with pytest.raises(PluginLoadError):
        fixture.service.load(
            fixture.owner_session.token,
            "secure-test",
        )

    metadata = fixture.service.get_plugin(
        fixture.owner_session.token,
        "secure-test",
    )
    assert metadata is not None
    assert metadata.state == PluginState.REGISTERED.value

    assert any(
        event.action_type == ActionType.WORKER.value
        and event.phase == "denied"
        for event in fixture.audit.events
    )


def test_plugin_approval_is_not_reused_for_worker_hook() -> None:
    fixture = _build_fixture(worker_risk=ActionRisk.HIGH)
    _register_plugin(fixture)

    plugin_only_approval = ActionApproval("plugin-only-approval")

    with pytest.raises(PluginLoadError):
        fixture.service.load(
            fixture.owner_session.token,
            "secure-test",
            approval=plugin_only_approval,
        )

    metadata = fixture.service.get_plugin(
        fixture.owner_session.token,
        "secure-test",
    )
    assert metadata is not None
    assert metadata.state == PluginState.REGISTERED.value

    assert any(
        event.action_type == ActionType.WORKER.value
        and event.phase == "denied"
        for event in fixture.audit.events
    )


def test_secure_plugin_shutdown_rejects_later_operations() -> None:
    fixture = _build_fixture()
    fixture.service.shutdown()

    with pytest.raises(RuntimeError, match="shutting down"):
        fixture.service.list_plugins(fixture.owner_session.token)

def test_secure_plugin_reinitialization_preserves_registration() -> None:
    fixture = _build_fixture()
    registered = _register_plugin(fixture)
    token = fixture.owner_session.token

    assert fixture.service.list_plugins(token) == (registered,)

    fixture.service.shutdown()

    with pytest.raises(RuntimeError, match="shutting down"):
        fixture.service.list_plugins(token)

    fixture.service.initialize()

    assert fixture.service.health()["healthy"] is True
    assert fixture.service.list_plugins(token) == (registered,)
