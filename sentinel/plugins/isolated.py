"""Plugin lifecycle proxy that dispatches hooks to isolated worker processes."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager

from sentinel.execution.isolated_worker import IsolatedWorker
from sentinel.plugins.constants import PluginState, PluginType
from sentinel.plugins.dispatch import PluginDispatchIssuer, PluginHookPermit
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
        dispatch_issuer: PluginDispatchIssuer,
        hook_hashes: Mapping[str, str] | None = None,
        dependency_hashes: Mapping[str, str] | None = None,
        identity: SecurityIdentity,
        action_policy: ActionPolicy,
        plugin_type: PluginType = PluginType.USER,
        version: str = "1.0.0",
        timeout: float = 30.0,
        publisher_id: str | None = None,
        key_id: str | None = None,
        manifest_digest: str | None = None,
        dispatch_guard: Callable[[], AbstractContextManager[object]] | None = None,
    ) -> None:
        if not isinstance(worker, IsolatedWorker):
            raise TypeError("worker must be an IsolatedWorker.")
        if not isinstance(identity, SecurityIdentity):
            raise TypeError("identity must be a SecurityIdentity.")
        if not isinstance(action_policy, ActionPolicy):
            raise TypeError("action_policy must be an ActionPolicy.")
        if not isinstance(dispatch_issuer, PluginDispatchIssuer):
            raise TypeError("dispatch_issuer must be a PluginDispatchIssuer.")
        if worker.action_policy is not action_policy:
            raise ValueError("Plugin and worker must use the same ActionPolicy.")
        if timeout <= 0:
            raise ValueError("timeout must be greater than zero.")
        if dispatch_guard is not None and not callable(dispatch_guard):
            raise TypeError("dispatch_guard must be callable or None.")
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
        self._dispatch_issuer = dispatch_issuer
        self._hooks = dict(hooks)
        self._hook_hashes = {} if hook_hashes is None else dict(hook_hashes)
        self._dependency_hashes = (
            {} if dependency_hashes is None else dict(dependency_hashes)
        )
        self._timeout = timeout
        self.publisher_id = publisher_id
        self.key_id = key_id
        self.manifest_digest = manifest_digest
        self._dispatch_guard = dispatch_guard
        self.trust_classification = (
            "publisher_authenticated"
            if publisher_id is not None
            else "host_approved_hash"
        )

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
            digest = self._hook_hashes.get(operation)
            def issue_permit() -> PluginHookPermit:
                return self._dispatch_issuer.issue(
                    identity=identity,
                    plugin_id=self.name,
                    version=self.version,
                    hook=operation,
                    reference=reference,
                    digest=digest,
                    origin=origin,
                    publisher_id=self.publisher_id,
                    key_id=self.key_id,
                    manifest_digest=self.manifest_digest,
                )

            if self._dispatch_guard is None:
                permit = issue_permit()
            else:
                # The guard covers only trust revalidation and permit issuance;
                # it is released before the worker executes plugin code.
                with self._dispatch_guard():
                    permit = issue_permit()
            self._worker._execute_plugin_hook(
                reference,
                identity=identity,
                approval=approval,
                origin=origin,
                plugin_name=self.name,
                plugin_version=self.version,
                hook=operation,
                expected_source_sha256=digest,
                dependency_hashes=self._dependency_hashes,
                permit=permit,
                timeout=self._timeout,
                publisher_id=self.publisher_id,
                key_id=self.key_id,
                manifest_digest=self.manifest_digest,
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
