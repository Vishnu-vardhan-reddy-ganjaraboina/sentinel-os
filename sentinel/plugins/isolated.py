"""Plugin lifecycle proxy that dispatches hooks to isolated worker processes."""

from __future__ import annotations

from collections.abc import Mapping

from sentinel.execution.isolated_worker import IsolatedWorker
from sentinel.plugins.constants import PluginState, PluginType
from sentinel.plugins.plugin import SentinelPlugin
from sentinel.security.action_policy import (
    ActionApproval,
    ActionOrigin,
    ActionPolicy,
)
from sentinel.security.identity import SecurityIdentity


class IsolatedPlugin(SentinelPlugin):
    """A plugin proxy whose optional lifecycle hooks run in child processes.

    Hook references must be importable functions from modules explicitly
    allowlisted by the worker. Each hook receives ``plugin_name`` as a keyword.
    This is process isolation, not a filesystem/network sandbox.
    """

    _HOOKS = {"load", "enable", "disable", "unload"}

    def __init__(
        self,
        name: str,
        *,
        worker: IsolatedWorker,
        hooks: Mapping[str, str],
        identity: SecurityIdentity,
        action_policy: ActionPolicy,
        plugin_type: PluginType = PluginType.USER,
        version: str = "1.0.0",
        timeout: float = 30.0,
    ) -> None:
        if not isinstance(worker, IsolatedWorker):
            raise TypeError("worker must be an IsolatedWorker.")
        if not isinstance(identity, SecurityIdentity):
            raise TypeError("identity must be a SecurityIdentity.")
        if not isinstance(action_policy, ActionPolicy):
            raise TypeError("action_policy must be an ActionPolicy.")
        if worker.action_policy is not action_policy:
            raise ValueError("Plugin and worker must use the same ActionPolicy.")
        if timeout <= 0:
            raise ValueError("timeout must be greater than zero.")
        if not set(hooks).issubset(self._HOOKS):
            raise ValueError("hooks may only define load/enable/disable/unload.")
        if any(
            not isinstance(value, str) or ":" not in value
            for value in hooks.values()
        ):
            raise ValueError("Each hook must use 'module:qualified_name'.")
        super().__init__(name, plugin_type=plugin_type, version=version)
        self._worker = worker
        self._identity = identity
        self._action_policy = action_policy
        self._hooks = dict(hooks)
        self._timeout = timeout

    def _dispatch(
        self,
        operation: str,
        identity: SecurityIdentity | None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        if identity is not self._identity:
            raise PermissionError(
                "Plugin lifecycle requires its registered owner identity."
            )
        reference = self._hooks.get(operation)
        if reference is not None:
            self._worker._execute_plugin_hook(
                reference,
                identity=identity,
                approval=approval,
                origin=origin,
                plugin_name=self.name,
                plugin_version=self.version,
                hook=operation,
                timeout=self._timeout,
            )

    def load(
        self,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        if self.state is not PluginState.REGISTERED:
            super().load()  # Raise the canonical lifecycle error before dispatch.
        self._dispatch("load", identity, approval, origin)
        super().load()

    def enable(
        self,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        if self.state is not PluginState.LOADED:
            super().enable()
        self._dispatch("enable", identity, approval, origin)
        super().enable()

    def disable(
        self,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        if self.state is not PluginState.ENABLED:
            super().disable()
        self._dispatch("disable", identity, approval, origin)
        super().disable()

    def unload(
        self,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        if self.state not in {PluginState.LOADED, PluginState.DISABLED}:
            super().unload()
        self._dispatch("unload", identity, approval, origin)
        super().unload()
