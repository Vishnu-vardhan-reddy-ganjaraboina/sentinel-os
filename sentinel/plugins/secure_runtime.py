"""Authenticated plugin lifecycle service using isolated worker hooks."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from threading import RLock
from typing import TypeVar

from sentinel.execution.isolated_worker import IsolatedWorker
from sentinel.kernel.service import Service
from sentinel.plugins.constants import PluginType
from sentinel.plugins.isolated import IsolatedPlugin
from sentinel.plugins.manager import PluginManager
from sentinel.security.action_policy import (
    ActionApproval,
    ActionOrigin,
    ActionPolicy,
    ActionType,
    ProposedAction,
)
from sentinel.security.identity import SecurityIdentity
from sentinel.security.service import SecurityService

_PLUGIN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_PLUGIN_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_LIFECYCLE_OPERATIONS = frozenset({"load", "enable", "disable", "unload"})

_ResultT = TypeVar("_ResultT")


@dataclass(frozen=True, slots=True)
class PluginMetadata:
    """Non-executable, immutable plugin information."""

    name: str
    version: str
    plugin_type: str
    state: str
    owner_id: str


class SecurePluginRuntimeService(Service):
    """Session-authenticated plugin lifecycle operations.

    Public registration accepts data-only hook references. Executable plugin
    objects remain private to this service and run through IsolatedWorker.
    """

    def __init__(
        self,
        worker: IsolatedWorker,
        security_service: SecurityService | None,
        action_policy: ActionPolicy | None,
        identity_resolver: Callable[[str], SecurityIdentity | None] | None,
    ) -> None:
        super().__init__("plugins", dependencies=("execution",))

        if not isinstance(worker, IsolatedWorker):
            raise TypeError("worker must be an IsolatedWorker.")
        if security_service is not None and not isinstance(
            security_service, SecurityService
        ):
            raise TypeError("security_service must be a SecurityService or None.")
        if action_policy is not None and not isinstance(action_policy, ActionPolicy):
            raise TypeError("action_policy must be an ActionPolicy or None.")
        if identity_resolver is not None and not callable(identity_resolver):
            raise TypeError("identity_resolver must be callable or None.")

        if (
            security_service is not None
            and action_policy is not None
            and action_policy.security is not security_service.security_manager
        ):
            raise ValueError("Plugin security services must share one manager.")

        if (
            action_policy is not None
            and worker.action_policy is not action_policy
        ):
            raise ValueError("Plugin and worker must share the same ActionPolicy.")

        self._worker = worker
        self._security = security_service
        self._policy = action_policy
        self._resolve = identity_resolver
        self._manager = PluginManager()
        self._owners: dict[str, str] = {}
        self._lock = RLock()
        self._closed = False

    def initialize(self) -> None:
        with self._lock:
            self._closed = False

    def shutdown(self) -> None:
        # Worker hooks are synchronous child-process calls; no worker process
        # remains owned by this service between lifecycle operations.
        with self._lock:
            self._closed = True

    def health(self) -> Mapping[str, object]:
        with self._lock:
            return {
                "healthy": not self._closed,
                "registered_plugins": len(self._owners),
                "authenticated": (
                    self._security is not None
                    and self._policy is not None
                    and self._resolve is not None
                ),
            }

    def register(
        self,
        session_token: str,
        plugin_id: str,
        version: str,
        hooks: Mapping[str, str],
        *,
        approval: ActionApproval | None = None,
    ) -> PluginMetadata:
        """Register a data-only plugin definition owned by this session."""

        identity = self._authenticated(session_token)
        plugin_id = self._validate_plugin_id(plugin_id)
        version = self._validate_version(version)
        hook_snapshot = self._validate_hooks(hooks)

        action = self._action(
            identity,
            "plugin:register@1",
            plugin_id,
            version,
            {"plugin_id": plugin_id, "version": version, "hooks": hook_snapshot},
        )

        def admit() -> PluginMetadata:
            with self._lock:
                if plugin_id in self._owners:
                    raise ValueError("Plugin ID is already registered.")

                plugin = IsolatedPlugin(
                    plugin_id,
                    worker=self._worker,
                    hooks=hook_snapshot,
                    identity=identity,
                    action_policy=self._policy_required(),
                    plugin_type=PluginType.EXTENSION,
                    version=version,
                )
                self._manager.register(plugin)
                self._owners[plugin_id] = identity.id
                return self._metadata(plugin, identity.id)

        return self._perform(identity, action, admit, approval=approval)

    def unregister(
        self,
        session_token: str,
        plugin_id: str,
        *,
        approval: ActionApproval | None = None,
    ) -> None:
        identity = self._authenticated(session_token)
        plugin = self._owned_plugin(identity, plugin_id)
        action = self._action(
            identity,
            "plugin:unregister@1",
            plugin.name,
            plugin.version,
            {"plugin_id": plugin.name, "version": plugin.version},
        )

        def remove() -> None:
            with self._lock:
                self._manager.unregister(plugin.name)
                self._owners.pop(plugin.name, None)

        self._perform(identity, action, remove, approval=approval)

    def load(
        self,
        session_token: str,
        plugin_id: str,
        *,
        approval: ActionApproval | None = None,
        worker_approval: ActionApproval | None = None,
    ) -> PluginMetadata:
        return self._lifecycle(
            session_token,
            plugin_id,
            "load",
            approval=approval,
            worker_approval=worker_approval,
        )

    def enable(
        self,
        session_token: str,
        plugin_id: str,
        *,
        approval: ActionApproval | None = None,
        worker_approval: ActionApproval | None = None,
    ) -> PluginMetadata:
        return self._lifecycle(
            session_token,
            plugin_id,
            "enable",
            approval=approval,
            worker_approval=worker_approval,
        )

    def disable(
        self,
        session_token: str,
        plugin_id: str,
        *,
        approval: ActionApproval | None = None,
        worker_approval: ActionApproval | None = None,
    ) -> PluginMetadata:
        return self._lifecycle(
            session_token,
            plugin_id,
            "disable",
            approval=approval,
            worker_approval=worker_approval,
        )

    def unload(
        self,
        session_token: str,
        plugin_id: str,
        *,
        approval: ActionApproval | None = None,
        worker_approval: ActionApproval | None = None,
    ) -> PluginMetadata:
        return self._lifecycle(
            session_token,
            plugin_id,
            "unload",
            approval=approval,
            worker_approval=worker_approval,
        )

    def request_registration_approval(
        self,
        session_token: str,
        plugin_id: str,
        version: str,
        hooks: Mapping[str, str],
        *,
        ttl_seconds: float = 300,
    ) -> ActionApproval:
        identity = self._authenticated(session_token)
        plugin_id = self._validate_plugin_id(plugin_id)
        version = self._validate_version(version)
        hook_snapshot = self._validate_hooks(hooks)
        action = self._action(
            identity,
            "plugin:register@1",
            plugin_id,
            version,
            {"plugin_id": plugin_id, "version": version, "hooks": hook_snapshot},
        )
        return self._policy_required().request_approval(
            identity, action, ttl_seconds=ttl_seconds
        )

    def request_lifecycle_approval(
        self,
        session_token: str,
        plugin_id: str,
        operation: str,
        *,
        ttl_seconds: float = 300,
    ) -> ActionApproval:
        if operation not in _LIFECYCLE_OPERATIONS | {"unregister"}:
            raise ValueError("Unsupported plugin lifecycle operation.")

        identity = self._authenticated(session_token)
        plugin = self._owned_plugin(identity, plugin_id)
        action = self._action(
            identity,
            f"plugin:{operation}@1",
            plugin.name,
            plugin.version,
            {"plugin_id": plugin.name, "version": plugin.version},
        )
        return self._policy_required().request_approval(
            identity, action, ttl_seconds=ttl_seconds
        )

    def get_plugin(
        self,
        session_token: str,
        plugin_id: str,
    ) -> PluginMetadata | None:
        identity = self._authenticated(session_token)

        with self._lock:
            if self._owners.get(plugin_id) != identity.id:
                return None

            try:
                plugin = self._manager.get(plugin_id)
            except KeyError:
                return None

            if not isinstance(plugin, IsolatedPlugin):
                return None

            return self._metadata(plugin, identity.id)
    def list_plugins(self, session_token: str) -> tuple[PluginMetadata, ...]:
        identity = self._authenticated(session_token)

        with self._lock:
            plugins = self._manager.plugins()

            return tuple(
                self._metadata(plugin, identity.id)
                for plugin in plugins
                if isinstance(plugin, IsolatedPlugin)
                and self._owners.get(plugin.name) == identity.id
            )
    def _lifecycle(
        self,
        session_token: str,
        plugin_id: str,
        operation: str,
        *,
        approval: ActionApproval | None,
        worker_approval: ActionApproval | None,
    ) -> PluginMetadata:
        identity = self._authenticated(session_token)
        plugin = self._owned_plugin(identity, plugin_id)
        action = self._action(
            identity,
            f"plugin:{operation}@1",
            plugin.name,
            plugin.version,
            {"plugin_id": plugin.name, "version": plugin.version},
        )

        def invoke() -> PluginMetadata:
            getattr(self._manager, operation)(
                plugin.name,
                identity=identity,
                approval=worker_approval,
                origin=ActionOrigin.USER,
            )
            current = self._manager.get(plugin.name)

            if not isinstance(current, IsolatedPlugin):
                raise RuntimeError("Secure plugin instance is unavailable.")

            return self._metadata(current, identity.id)

        return self._perform(identity, action, invoke, approval=approval)

    def _perform(
        self,
        identity: SecurityIdentity,
        action: ProposedAction,
        callback: Callable[[], _ResultT],
        *,
        approval: ActionApproval | None,
    ) -> _ResultT:
        policy = self._policy_required()
        receipt = policy.authorize_and_issue_receipt(
            identity, action, approval=approval
        )
        policy.consume_receipt(receipt, identity, action)
        policy.record_execution_started(identity, action, approval=approval)

        try:
            result = callback()
        except BaseException:
            policy.record_outcome(
                identity,
                action,
                succeeded=False,
                detail="execution_failed",
                approval=approval,
            )
            raise

        policy.record_outcome(
            identity,
            action,
            succeeded=True,
            detail="completed",
            approval=approval,
        )
        return result

    def _authenticated(self, token: str) -> SecurityIdentity:
        self._ensure_open()
        if (
            self._security is None
            or self._policy is None
            or self._resolve is None
            or not isinstance(token, str)
            or not token
        ):
            raise PermissionError("Authenticated plugin services are unavailable.")

        identity = self._resolve(token)
        if (
            not isinstance(identity, SecurityIdentity)
            or self._security.security_manager.get_identity(identity.id) is not identity
            or self._policy.security is not self._security.security_manager
        ):
            raise PermissionError("An active authenticated session is required.")
        return identity

    def _owned_plugin(
        self,
        identity: SecurityIdentity,
        plugin_id: str,
    ) -> IsolatedPlugin:
        plugin_id = self._validate_plugin_id(plugin_id)
        with self._lock:
            if self._owners.get(plugin_id) != identity.id:
                raise PermissionError("Plugin is unavailable to this principal.")
            plugin = self._manager.get(plugin_id)
        if not isinstance(plugin, IsolatedPlugin):
            raise PermissionError("Secure plugin instance is unavailable.")
        return plugin

    def _policy_required(self) -> ActionPolicy:
        if self._policy is None:
            raise PermissionError("Plugin ActionPolicy is unavailable.")
        return self._policy

    def _ensure_open(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("Plugin service is shutting down.")

    @staticmethod
    def _action(
        identity: SecurityIdentity,
        operation: str,
        plugin_id: str,
        version: str,
        arguments: dict[str, object],
    ) -> ProposedAction:
        return ProposedAction(
            principal_id=identity.id,
            action_type=ActionType.PLUGIN,
            operation=operation,
            resource=f"plugin:{plugin_id}@{version}",
            origin=ActionOrigin.USER,
            arguments=arguments,
        )

    @staticmethod
    def _metadata(plugin: IsolatedPlugin, owner_id: str) -> PluginMetadata:
        return PluginMetadata(
            name=plugin.name,
            version=plugin.version,
            plugin_type=plugin.plugin_type.value,
            state=plugin.state.value,
            owner_id=owner_id,
        )

    @staticmethod
    def _validate_plugin_id(value: str) -> str:
        if not isinstance(value, str) or not _PLUGIN_ID.fullmatch(value):
            raise ValueError("plugin_id must be a stable identifier.")
        return value

    @staticmethod
    def _validate_version(value: str) -> str:
        if not isinstance(value, str) or not _PLUGIN_VERSION.fullmatch(value):
            raise ValueError("version must be a stable version.")
        return value

    @staticmethod
    def _validate_hooks(hooks: Mapping[str, str]) -> dict[str, str]:
        if not isinstance(hooks, Mapping):
            raise TypeError("hooks must be a mapping.")
        snapshot = dict(hooks)
        if any(
            not isinstance(name, str)
            or name not in _LIFECYCLE_OPERATIONS
            or not isinstance(reference, str)
            or ":" not in reference
            for name, reference in snapshot.items()
        ):
            raise ValueError(
                "hooks must map lifecycle names to module:callable references."
            )
        return snapshot