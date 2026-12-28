from __future__ import annotations

import pytest

from sentinel.plugins.dispatch import PluginDispatchAuthority, PluginHookPermit
from sentinel.security.action_policy import ActionOrigin
from tests.security_fixtures import identity


def _issue(authority: PluginDispatchAuthority) -> PluginHookPermit:
    return authority.issuer().issue(
        identity=identity,
        plugin_id="dispatch-test",
        version="1.0.0",
        hook="load",
        reference="tests.execution.worker_fixtures:plugin_hook",
        digest="a" * 64,
        origin=ActionOrigin.USER,
    )


def _consume(
    authority: PluginDispatchAuthority,
    permit: PluginHookPermit,
) -> None:
    authority.consumer().consume(
        permit,
        identity=identity,
        plugin_id="dispatch-test",
        version="1.0.0",
        hook="load",
        reference="tests.execution.worker_fixtures:plugin_hook",
        digest="a" * 64,
        origin=ActionOrigin.USER,
    )


def test_plugin_dispatch_permit_is_one_use() -> None:
    authority = PluginDispatchAuthority()
    permit = _issue(authority)

    _consume(authority, permit)

    with pytest.raises(PermissionError, match="invalid or spent"):
        _consume(authority, permit)


def test_plugin_dispatch_permit_is_bound_to_exact_hook_and_identity() -> None:
    authority = PluginDispatchAuthority()
    permit = _issue(authority)

    with pytest.raises(PermissionError, match="invalid or spent"):
        authority.consumer().consume(
            permit,
            identity=identity,
            plugin_id="another-plugin",
            version="1.0.0",
            hook="load",
            reference="tests.execution.worker_fixtures:plugin_hook",
            digest="a" * 64,
            origin=ActionOrigin.USER,
        )

    # A mismatched consumption spends the nonce; it cannot later be retried.
    with pytest.raises(PermissionError, match="invalid or spent"):
        _consume(authority, permit)


def test_plugin_dispatch_permit_cannot_be_constructed_directly() -> None:
    with pytest.raises(TypeError, match="cannot be constructed"):
        PluginHookPermit(
            object(),
            identity_id=identity.id,
            plugin_id="dispatch-test",
            version="1.0.0",
            hook="load",
            reference="tests.execution.worker_fixtures:plugin_hook",
            digest="a" * 64,
            origin=ActionOrigin.USER,
        )


def test_mutating_a_permit_cannot_change_its_recorded_claims() -> None:
    authority = PluginDispatchAuthority()
    permit = _issue(authority)
    permit.reference = "tests.execution.worker_fixtures:add"

    with pytest.raises(PermissionError, match="invalid or spent"):
        authority.consumer().consume(
            permit,
            identity=identity,
            plugin_id="dispatch-test",
            version="1.0.0",
            hook="load",
            reference="tests.execution.worker_fixtures:add",
            digest="a" * 64,
            origin=ActionOrigin.USER,
        )
