import pytest

from sentinel.execution.isolated_worker import IsolatedWorker
from sentinel.plugins.constants import PluginState
from sentinel.plugins.dispatch import PluginDispatchAuthority
from sentinel.plugins.exceptions import PluginLoadError
from sentinel.plugins.isolated import IsolatedPlugin
from sentinel.plugins.manager import PluginManager
from sentinel.security.action_policy import ActionOrigin, InMemoryActionAuditRecorder
from tests.security_fixtures import identity, plugin_hook_rule, policy_for


def test_isolated_plugin_lifecycle_hooks_run_in_worker():
    policy = policy_for(
        *(
            plugin_hook_rule("isolated-test", hook)
            for hook in ("load", "enable", "disable", "unload")
        )
    )
    worker = IsolatedWorker(
        allowed_modules={"tests.execution.worker_fixtures"},
        action_policy=policy,
    )
    dispatch = PluginDispatchAuthority()
    worker._configure_plugin_dispatch_consumer(dispatch.consumer())  # noqa: SLF001
    plugin = IsolatedPlugin(
        "isolated-test",
        worker=worker,
        hooks={
            "load": "tests.execution.worker_fixtures:plugin_hook",
        },
        dispatch_issuer=dispatch.issuer(),
        identity=identity,
        action_policy=policy,
    )
    manager = PluginManager()
    manager.register(plugin)
    manager.load(plugin.name, identity=identity)
    assert plugin.state is PluginState.LOADED
    manager.enable(plugin.name, identity=identity)
    assert plugin.state.value == PluginState.ENABLED.value
    manager.disable(plugin.name, identity=identity)
    manager.unload(plugin.name, identity=identity)
    assert plugin.state.value == PluginState.UNLOADED.value


def test_isolated_plugin_lifecycle_requires_explicit_owner_identity():
    policy = policy_for(plugin_hook_rule("isolated-test", "load"))
    worker = IsolatedWorker(
        allowed_modules={"tests.execution.worker_fixtures"},
        action_policy=policy,
    )
    dispatch = PluginDispatchAuthority()
    worker._configure_plugin_dispatch_consumer(dispatch.consumer())  # noqa: SLF001
    plugin = IsolatedPlugin(
        "isolated-test",
        worker=worker,
        hooks={"load": "tests.execution.worker_fixtures:plugin_hook"},
        dispatch_issuer=dispatch.issuer(),
        identity=identity,
        action_policy=policy,
    )

    try:
        plugin.load()
    except PermissionError as exc:
        assert "owner identity" in str(exc)
    else:
        raise AssertionError("plugin lifecycle ran without owner identity")
    assert plugin.state is PluginState.REGISTERED


def test_model_origin_is_preserved_and_denied_for_plugin_hook(monkeypatch):
    audit = InMemoryActionAuditRecorder()
    policy = policy_for(
        plugin_hook_rule("isolated-test", "load"),
        audit_recorder=audit,
    )
    worker = IsolatedWorker(
        allowed_modules={"tests.execution.worker_fixtures"},
        action_policy=policy,
    )
    dispatch = PluginDispatchAuthority()
    worker._configure_plugin_dispatch_consumer(dispatch.consumer())  # noqa: SLF001
    plugin = IsolatedPlugin(
        "isolated-test",
        worker=worker,
        hooks={"load": "tests.execution.worker_fixtures:plugin_hook"},
        dispatch_issuer=dispatch.issuer(),
        identity=identity,
        action_policy=policy,
    )
    manager = PluginManager()
    manager.register(plugin)
    monkeypatch.setattr(
        worker,
        "_start_worker",
        lambda **kwargs: pytest.fail("model-origin plugin hook was launched"),
    )

    with pytest.raises(PluginLoadError, match="Failed to load plugin"):
        manager.load(
            plugin.name,
            identity=identity,
            origin=ActionOrigin.MODEL,
        )

    assert plugin.state is PluginState.REGISTERED
    assert audit.events[-1].phase == "denied"
