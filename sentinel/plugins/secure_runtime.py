"""Authenticated plugin lifecycle service using isolated worker hooks."""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Event, RLock
from typing import Any, NoReturn, TypeVar, cast

from jsonschema import Draft202012Validator

from sentinel.execution.exceptions import TaskCancelledError
from sentinel.execution.isolated_worker import IsolatedWorker
from sentinel.kernel.service import Service
from sentinel.plugins.constants import PluginState, PluginType
from sentinel.plugins.dispatch import PluginDispatchAuthority
from sentinel.plugins.isolated import IsolatedPlugin
from sentinel.plugins.manager import PluginManager
from sentinel.plugins.manifest import (
    PluginManifest,
    PluginOperationDeclaration,
    PluginTrustStore,
)
from sentinel.plugins.signatures import (
    PluginSignatureError,
    PublisherTrustStore,
    parse_plugin_manifest_json,
)
from sentinel.plugins.state_store import SQLitePluginStateStore, StoredPlugin
from sentinel.security.action_policy import (
    ActionApproval,
    ActionAuditEvent,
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
    trust_classification: str = "trusted_isolated"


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
        trust_store: PluginTrustStore | None = None,
        state_store: SQLitePluginStateStore | None = None,
        publisher_trust_store: PublisherTrustStore | None = None,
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
        if trust_store is not None and not isinstance(trust_store, PluginTrustStore):
            raise TypeError("trust_store must be a PluginTrustStore or None.")
        if state_store is not None and not isinstance(
            state_store,
            SQLitePluginStateStore,
        ):
            raise TypeError("state_store must be a SQLitePluginStateStore or None.")
        if publisher_trust_store is not None and not isinstance(
            publisher_trust_store, PublisherTrustStore
        ):
            raise TypeError("publisher_trust_store must be a PublisherTrustStore.")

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
        dispatch_authority = PluginDispatchAuthority()
        worker._configure_plugin_dispatch_consumer(  # noqa: SLF001
            dispatch_authority.consumer()
        )
        self._dispatch_issuer = dispatch_authority.issuer()
        self._security = security_service
        self._policy = action_policy
        self._resolve = identity_resolver
        self._trust_store = trust_store or PluginTrustStore()
        self._publisher_trust_store = publisher_trust_store or PublisherTrustStore()
        self._state_store = state_store
        self._manager = PluginManager()
        self._owners: dict[str, str] = {}
        self._manifests: dict[str, PluginManifest] = {}
        self._hook_hashes: dict[str, dict[str, str]] = {}
        self._dependency_hashes: dict[str, dict[str, str]] = {}
        self._quarantined: set[str] = set()
        self._restore_errors = 0
        self._lock = RLock()
        self._closed = False

    def initialize(self) -> None:
        with self._lock:
            self._closed = False
        if self._publisher_trust_store.configured():
            self._record_publisher_trust_loaded()
        self._restore_persisted()

    def shutdown(self) -> None:
        # Worker hooks are synchronous child-process calls; no worker process
        # remains owned by this service between lifecycle operations.
        with self._lock:
            self._closed = True

    def health(self) -> Mapping[str, object]:
        with self._lock:
            trusted_versions, revoked_versions = self._trust_store.counts()
            return {
                "healthy": not self._closed,
                "registered_plugins": len(self._owners),
                "trusted_versions": trusted_versions,
                "revoked_versions": revoked_versions,
                "restore_errors": self._restore_errors,
                "durable": self._state_store is not None,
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
        return self.register_manifest(
            session_token,
            PluginManifest(
                plugin_id=plugin_id,
                name=plugin_id,
                version=version,
                hooks=hooks,
            ),
            approval=approval,
        )

    def register_manifest(
        self,
        session_token: str,
        manifest: PluginManifest,
        *,
        approval: ActionApproval | None = None,
    ) -> PluginMetadata:
        """Register a validated manifest only when host trust matches it."""
        identity = self._authenticated(session_token)
        if not isinstance(manifest, PluginManifest):
            raise TypeError("manifest must be a PluginManifest.")
        state_store = self._state_store_required()
        plugin_id = manifest.plugin_id
        version = manifest.version
        hook_snapshot = dict(manifest.hooks)
        publisher_digest = self._verify_publisher_signature(identity, manifest)
        self._trust_store.verify(manifest)
        self._trust_store.verify_dependencies(manifest)
        expected_hashes = self._trust_store.expected_hashes(manifest)
        expected_dependencies = self._trust_store.expected_dependencies(manifest)
        expected_operations = self._trust_store.expected_operations(manifest)
        registration_arguments: dict[str, object] = {
            "plugin_id": plugin_id,
            "version": version,
            "name": manifest.name,
            "hooks": hook_snapshot,
            "hook_hashes": expected_hashes,
            "dependency_hashes": expected_dependencies,
            "operations": expected_operations,
            "required_permissions": list(manifest.required_permissions),
            "declared_operations": list(manifest.declared_operations),
            "runtime_requirements": list(manifest.runtime_requirements),
            "schema_version": manifest.schema_version,
        }
        if publisher_digest is not None:
            registration_arguments.update(
                publisher_id=manifest.publisher_id,
                key_id=manifest.key_id,
                manifest_digest=publisher_digest,
            )
        action = self._action(
            identity,
            "plugin:register@1",
            plugin_id,
            version,
            registration_arguments,
        )

        def admit() -> PluginMetadata:
            # Global admission lock order: PluginTrustStore -> PublisherTrustStore.
            # Lifecycle and typed-operation dispatch already enter the plugin trust
            # guard before acquiring publisher authorization for permit issuance.
            # Keep registration consistent to prevent a cross-thread lock cycle.
            with self._trusted_execution_guard(
                manifest,
                allow_unregistered=True,
            ) as hook_hashes:
                with self._publisher_authorization_guard():
                    publisher_digest = self._verify_publisher_signature(
                        identity, manifest
                    )
                    dependency_hashes = self._trust_store.verify_dependencies(manifest)
                    with self._lock:
                        if plugin_id in self._owners:
                            raise ValueError("Plugin ID is already registered.")

                        state_store.register(manifest, identity.id)
                        plugin = IsolatedPlugin(
                            plugin_id,
                            worker=self._worker,
                            hooks=hook_snapshot,
                            dispatch_issuer=self._dispatch_issuer,
                            hook_hashes=hook_hashes,
                            dependency_hashes=dependency_hashes,
                            identity=identity,
                            action_policy=self._policy_required(),
                            plugin_type=PluginType.EXTENSION,
                            version=version,
                            publisher_id=manifest.publisher_id,
                            key_id=manifest.key_id,
                            manifest_digest=publisher_digest,
                            dispatch_guard=lambda: self._publisher_dispatch_guard(
                                identity, manifest
                            ),
                        )
                        try:
                            self._manager.register(plugin)
                        except BaseException:
                            state_store.unregister(plugin_id, version)
                            raise
                        self._owners[plugin_id] = identity.id
                        self._manifests[plugin_id] = manifest
                        self._hook_hashes[plugin_id] = hook_hashes
                        self._dependency_hashes[plugin_id] = dependency_hashes
                        return self._metadata(plugin, identity.id)
        return self._perform(identity, action, admit, approval=approval)

    def register_manifest_json(
        self,
        session_token: str,
        manifest_json: str | bytes,
        *,
        approval: ActionApproval | None = None,
    ) -> PluginMetadata:
        """Parse strict signed-manifest JSON before entering registration."""
        manifest = parse_plugin_manifest_json(manifest_json)
        return self.register_manifest(session_token, manifest, approval=approval)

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
                if plugin.state not in {
                    PluginState.REGISTERED,
                    PluginState.UNLOADED,
                }:
                    raise RuntimeError(
                        "Plugin must be unloaded before it can be unregistered."
                    )
                self._state_store_required().unregister(
                    plugin.name,
                    plugin.version,
                )
                self._manager.unregister(plugin.name)
                self._owners.pop(plugin.name, None)
                self._manifests.pop(plugin.name, None)
                self._hook_hashes.pop(plugin.name, None)
                self._dependency_hashes.pop(plugin.name, None)
                self._quarantined.discard(plugin.name)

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

    def operation_version(
        self,
        session_token: str,
        plugin_id: str,
        operation_id: str,
    ) -> str | None:
        """Return the owner-visible trusted version of a declared operation."""
        identity = self._authenticated(session_token)
        plugin = self._owned_plugin(identity, plugin_id)
        manifest = self._manifests.get(plugin.name)
        if manifest is None:
            return None
        declaration = manifest.operations.get(operation_id)
        if declaration is None:
            return None
        self._trust_store.operation(manifest, operation_id)
        return declaration.version

    def request_operation_approval(
        self,
        session_token: str,
        plugin_id: str,
        operation_id: str,
        arguments: Mapping[str, object],
        *,
        ttl_seconds: float = 300,
    ) -> ActionApproval:
        identity = self._authenticated(session_token)
        plugin = self._owned_plugin(identity, plugin_id)
        manifest = self._manifests[plugin.name]
        action = self._plugin_operation_action(
            identity,
            plugin,
            manifest,
            operation_id,
            arguments,
        )
        return self._policy_required().request_approval(
            identity,
            action,
            ttl_seconds=ttl_seconds,
        )

    def execute_operation(
        self,
        session_token: str,
        plugin_id: str,
        operation_id: str,
        arguments: Mapping[str, object],
        *,
        approval: ActionApproval | None = None,
        cancel_event: Event | None = None,
    ) -> object:
        """Execute exactly one host-trusted, typed plugin operation."""
        identity = self._authenticated(session_token)
        plugin = self._owned_plugin(identity, plugin_id)
        if plugin.state is not PluginState.ENABLED:
            raise PermissionError("Plugin operations require an enabled plugin.")
        manifest = self._manifests[plugin.name]
        declaration = manifest.operations.get(operation_id)
        if declaration is None:
            raise PermissionError("Plugin operation is not registered.")
        trusted_operation = self._trust_store.operation(manifest, operation_id)
        argument_snapshot = _canonical_operation_input(
            declaration.input_schema,
            arguments,
        )
        action = self._plugin_operation_action(
            identity,
            plugin,
            manifest,
            operation_id,
            argument_snapshot,
        )

        def invoke() -> object:
            with self._trusted_execution_guard(manifest, require_enabled=True):
                with self._publisher_authorization_guard():
                    self._verify_publisher_signature(identity, manifest)
                    if self._is_revoked(plugin.name, plugin.version):
                        raise PermissionError("Plugin trust has been revoked.")
                    current = self._trust_store.operation(manifest, operation_id)
                    dependency_hashes = self._trust_store.verify_dependencies(manifest)
                    permit = self._dispatch_issuer.issue(
                        identity=identity,
                        plugin_id=plugin.name,
                        version=plugin.version,
                        hook=f"operation:{operation_id}",
                        reference=current.callable_reference,
                        digest=current.source_sha256,
                        origin=ActionOrigin.USER,
                        publisher_id=manifest.publisher_id,
                        key_id=manifest.key_id,
                        manifest_digest=plugin.manifest_digest,
                    )
                result = self._worker._execute_plugin_operation(  # noqa: SLF001
                    current.callable_reference,
                    identity=identity,
                    origin=ActionOrigin.USER,
                    plugin_id=plugin.name,
                    plugin_version=plugin.version,
                    operation_id=operation_id,
                    arguments=argument_snapshot,
                    expected_source_sha256=current.source_sha256,
                    dependency_hashes=dependency_hashes,
                    permit=permit,
                    timeout=30.0,
                    cancel_event=cancel_event,
                    publisher_id=manifest.publisher_id,
                    key_id=manifest.key_id,
                    manifest_digest=plugin.manifest_digest,
                )
                validated_result = _validate_operation_output(
                    declaration.output_schema,
                    result,
                )
                if cancel_event is not None and cancel_event.is_set():
                    raise TaskCancelledError(
                        "Plugin operation cancelled before result publication.",
                        side_effect_possible=True,
                    )
                return validated_result

        # The copy is intentionally compared to the record used for execution;
        # a changed host trust mapping fails before dispatch.
        if (
            trusted_operation.callable_reference
            != self._trust_store.operation(manifest, operation_id).callable_reference
        ):
            raise PermissionError("Plugin operation trust changed before admission.")
        return self._perform(identity, action, invoke, approval=approval)

    def revoke(
        self,
        session_token: str,
        plugin_id: str,
        reason: str,
        *,
        approval: ActionApproval | None = None,
    ) -> PluginMetadata:
        """Durably revoke one registered version and block future dispatch."""
        identity = self._authenticated(session_token)
        plugin = self._owned_plugin(identity, plugin_id, check_trust=False)
        action = self._action(
            identity,
            "plugin:revoke@1",
            plugin.name,
            plugin.version,
            {"plugin_id": plugin.name, "version": plugin.version, "reason": reason},
        )

        def persist_revocation() -> PluginMetadata:
            store = self._state_store_required()
            store.revoke(plugin.name, plugin.version, reason)
            self._trust_store.revoke(plugin.name, plugin.version)
            with self._lock:
                self._quarantined.add(plugin.name)
            return self._metadata(plugin, identity.id, "revoked")

        return self._perform(
            identity,
            action,
            persist_revocation,
            approval=approval,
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
        plugin_id = self._validate_plugin_id(plugin_id)
        version = self._validate_version(version)
        manifest = PluginManifest(
            plugin_id=plugin_id,
            name=plugin_id,
            version=version,
            hooks=hooks,
        )
        return self.request_manifest_registration_approval(
            session_token,
            manifest,
            ttl_seconds=ttl_seconds,
        )

    def request_manifest_registration_approval(
        self,
        session_token: str,
        manifest: PluginManifest,
        *,
        ttl_seconds: float = 300,
    ) -> ActionApproval:
        """Request approval bound to a manifest and its trusted entrypoints."""
        identity = self._authenticated(session_token)
        if not isinstance(manifest, PluginManifest):
            raise TypeError("manifest must be a PluginManifest.")
        hook_hashes = self._trust_store.verify(manifest)
        dependency_hashes = self._trust_store.verify_dependencies(manifest)
        expected_operations = self._trust_store.expected_operations(manifest)
        action = self._action(
            identity,
            "plugin:register@1",
            manifest.plugin_id,
            manifest.version,
            {
                "plugin_id": manifest.plugin_id,
                "version": manifest.version,
                "name": manifest.name,
                "hooks": dict(manifest.hooks),
                "hook_hashes": hook_hashes,
                "dependency_hashes": dependency_hashes,
                "operations": expected_operations,
                "required_permissions": list(manifest.required_permissions),
                "declared_operations": list(manifest.declared_operations),
                "runtime_requirements": list(manifest.runtime_requirements),
                "schema_version": manifest.schema_version,
            },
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
        reason: str | None = None,
        ttl_seconds: float = 300,
    ) -> ActionApproval:
        if operation not in _LIFECYCLE_OPERATIONS | {"unregister", "revoke"}:
            raise ValueError("Unsupported plugin lifecycle operation.")

        identity = self._authenticated(session_token)
        plugin = self._owned_plugin(
            identity,
            plugin_id,
            check_trust=operation != "revoke",
        )
        arguments: dict[str, object] = {
            "plugin_id": plugin.name,
            "version": plugin.version,
        }
        if operation == "revoke":
            if reason is None:
                raise ValueError("A reason is required for plugin revocation.")
            arguments["reason"] = reason
        action = self._action(
            identity,
            f"plugin:{operation}@1",
            plugin.name,
            plugin.version,
            arguments,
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

            classification = (
                "revoked"
                if self._is_revoked(plugin.name, plugin.version)
                else plugin.trust_classification
            )
            return self._metadata(plugin, identity.id, classification)
    def list_plugins(self, session_token: str) -> tuple[PluginMetadata, ...]:
        identity = self._authenticated(session_token)

        with self._lock:
            plugins = self._manager.plugins()

            return tuple(
                self._metadata(
                    plugin,
                    identity.id,
                    (
                        "revoked"
                        if self._is_revoked(
                            plugin.name,
                            plugin.version,
                        )
                        else plugin.trust_classification
                    ),
                )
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
            manifest = self._manifests[plugin.name]
            state_store = self._state_store_required()
            with self._trusted_execution_guard(manifest):
                self._verify_publisher_signature(identity, manifest)
                state_store.begin_transition(
                    plugin.name,
                    plugin.version,
                    operation,
                )
                try:
                    getattr(self._manager, operation)(
                        plugin.name,
                        identity=identity,
                        approval=worker_approval,
                        origin=ActionOrigin.USER,
                    )
                except BaseException:
                    try:
                        state_store.update_state(
                            plugin.name,
                            plugin.version,
                            plugin.state.value,
                        )
                    except Exception:
                        with self._lock:
                            self._quarantined.add(plugin.name)
                    raise
                try:
                    state_store.update_state(
                        plugin.name,
                        plugin.version,
                        plugin.state.value,
                    )
                except Exception:
                    with self._lock:
                        self._quarantined.add(plugin.name)
                    raise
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
        except TaskCancelledError:
            policy.record_outcome(
                identity,
                action,
                succeeded=False,
                detail="cancelled",
                approval=approval,
            )
            raise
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
        *,
        check_trust: bool = True,
    ) -> IsolatedPlugin:
        plugin_id = self._validate_plugin_id(plugin_id)
        with self._lock:
            if self._owners.get(plugin_id) != identity.id:
                raise PermissionError("Plugin is unavailable to this principal.")
            if plugin_id in self._quarantined:
                if check_trust:
                    raise PermissionError("Plugin is quarantined.")
            plugin = self._manager.get(plugin_id)
            manifest = self._manifests.get(plugin_id)
        if not isinstance(plugin, IsolatedPlugin):
            raise PermissionError("Secure plugin instance is unavailable.")
        if manifest is None:
            raise PermissionError("Plugin manifest is unavailable.")
        if check_trust:
            if self._is_revoked(plugin.name, plugin.version):
                raise PermissionError("Plugin trust has been revoked.")
            self._verify_publisher_signature(identity, manifest)
            with self._trusted_execution_guard(manifest):
                pass
        return plugin

    def _policy_required(self) -> ActionPolicy:
        if self._policy is None:
            raise PermissionError("Plugin ActionPolicy is unavailable.")
        return self._policy

    def _ensure_open(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("Plugin service is shutting down.")

    def _state_store_required(self) -> SQLitePluginStateStore:
        if self._state_store is None:
            raise RuntimeError("Durable plugin state storage is unavailable.")
        return self._state_store

    @contextmanager
    def _trusted_execution_guard(
        self,
        manifest: PluginManifest,
        *,
        require_enabled: bool = False,
        allow_unregistered: bool = False,
    ) -> Iterator[dict[str, str]]:
        store = self._state_store_required()
        if allow_unregistered:
            state_guard = store.execution_guard(
                manifest.plugin_id,
                manifest.version,
                require_enabled=require_enabled,
                allow_unregistered=True,
            )
        else:
            state_guard = store.execution_guard(
                manifest.plugin_id,
                manifest.version,
                require_enabled=require_enabled,
            )
        with state_guard:
            with self._trust_store.execution_guard(manifest) as hook_hashes:
                # Check pinned dependencies at every lifecycle admission. The
                # worker independently hashes the bytes it executes.
                self._trust_store.verify_dependencies(manifest)
                yield hook_hashes

    @contextmanager
    def _publisher_authorization_guard(self) -> Iterator[None]:
        """Hold publisher trust stable through a short admission decision."""
        with self._publisher_trust_store.authorization_guard():
            yield

    @contextmanager
    def _publisher_dispatch_guard(
        self,
        identity: SecurityIdentity,
        manifest: PluginManifest,
    ) -> Iterator[None]:
        """Revalidate publisher trust atomically with lifecycle permit issuance."""
        with self._publisher_authorization_guard():
            self._verify_publisher_signature(identity, manifest)
            yield

    def _verify_publisher_signature(
        self,
        identity: SecurityIdentity,
        manifest: PluginManifest,
    ) -> str | None:
        envelope = (
            manifest.publisher_id,
            manifest.key_id,
            manifest.signature_algorithm,
            manifest.signature,
        )
        if all(value is None for value in envelope):
            return None
        try:
            digest = self._publisher_trust_store.verify(manifest)
        except PluginSignatureError as exc:
            self._record_signature_event(
                identity,
                manifest,
                False,
                "0" * 64,
                exc.reason,
            )
            raise PluginSignatureError(
                "Plugin publisher signature is not trusted."
            ) from exc
        self._record_signature_event(identity, manifest, True, digest, "verified")
        return digest

    def _record_signature_event(
        self,
        identity: SecurityIdentity,
        manifest: PluginManifest,
        allowed: bool,
        fingerprint: str,
        reason: str,
    ) -> None:
        publisher = manifest.publisher_id or "legacy-host-approved"
        key_id = manifest.key_id or "none"
        event = ActionAuditEvent(
            timestamp=datetime.now(UTC),
            principal_id=identity.id,
            action_type=ActionType.PLUGIN.value,
            operation=f"plugin:signature:{reason}:{publisher}:{key_id}",
            resource=f"plugin:{manifest.plugin_id}@{manifest.version}",
            action_fingerprint=fingerprint,
            phase="plugin_signature_verification",
            allowed=allowed,
            detail=reason,
            actor_id=identity.id,
        )
        try:
            self._policy_required().audit_recorder.record(event)
        except Exception as exc:
            raise PluginSignatureError(
                "Plugin trust audit recording failed; registration was denied."
            ) from exc

    def _record_publisher_trust_loaded(self) -> None:
        event = ActionAuditEvent(
            timestamp=datetime.now(UTC),
            principal_id="sentinel:runtime",
            action_type=ActionType.PLUGIN.value,
            operation="plugin:publisher_trust:loaded",
            resource=None,
            action_fingerprint=self._publisher_trust_store.audit_fingerprint(),
            phase="publisher_trust_loaded",
            allowed=True,
            detail="verified",
            actor_id="sentinel:runtime",
        )
        try:
            self._policy_required().audit_recorder.record(event)
        except Exception as exc:
            raise PluginSignatureError(
                "Publisher trust audit recording failed; plugin startup was denied."
            ) from exc

    def _restore_persisted(self) -> None:
        store = self._state_store
        if store is None:
            return
        records = store.records()
        for record in records:
            try:
                manifest = _manifest_from_record(record)
                if self._is_revoked(record.plugin_id, record.version):
                    continue
                security = self._security
                if security is None:
                    continue
                identity = security.security_manager.get_identity(record.owner_id)
                if identity is None:
                    continue
                if record.state.startswith("transitioning_"):
                    store.update_state(
                        record.plugin_id,
                        record.version,
                        "recovery_required",
                    )
                    self._restore_errors += 1
                    continue
                if record.state in {"recovery_required", "invalid", "revoked"}:
                    self._restore_errors += 1
                    continue
                # Authenticate the persisted envelope before any host-trust source
                # lookup. Recheck under the publisher guard after acquiring the
                # PluginTrustStore guard so revocation and admission are linearized.
                self._verify_publisher_signature(identity, manifest)
                # Global in-memory lock order: PluginTrustStore -> PublisherTrustStore.
                # The state-store guard commits before yielding and retains no DB lock.
                with self._trusted_execution_guard(manifest) as hook_hashes:
                    with self._publisher_authorization_guard():
                        publisher_digest = self._verify_publisher_signature(
                            identity,
                            manifest,
                        )
                        dependency_hashes = self._trust_store.verify_dependencies(
                            manifest
                        )
                        with self._lock:
                            if record.plugin_id in self._owners:
                                # The runtime indexes one active version per plugin ID.
                                # A second durable version is conflicting state, not a
                                # harmless duplicate: quarantine it and report recovery.
                                store.update_state(
                                    record.plugin_id,
                                    record.version,
                                    "invalid",
                                )
                                self._restore_errors += 1
                                continue
                            plugin = IsolatedPlugin(
                                record.plugin_id,
                                worker=self._worker,
                                hooks=dict(manifest.hooks),
                                dispatch_issuer=self._dispatch_issuer,
                                hook_hashes=hook_hashes,
                                dependency_hashes=dependency_hashes,
                                identity=identity,
                                action_policy=self._policy_required(),
                                plugin_type=PluginType.EXTENSION,
                                version=record.version,
                                publisher_id=manifest.publisher_id,
                                key_id=manifest.key_id,
                                manifest_digest=publisher_digest,
                                dispatch_guard=functools.partial(
                                    self._publisher_dispatch_guard,
                                    identity,
                                    manifest,
                                ),
                            )
                            if record.state not in {
                                PluginState.REGISTERED.value,
                                PluginState.LOADED.value,
                                PluginState.ENABLED.value,
                                PluginState.DISABLED.value,
                                PluginState.UNLOADED.value,
                            }:
                                store.update_state(
                                    record.plugin_id,
                                    record.version,
                                    "invalid",
                                )
                                self._restore_errors += 1
                                continue
                            # Never replay lifecycle hooks during boot. Restore only
                            # the data registration in the inactive REGISTERED state.
                            if record.state != PluginState.REGISTERED.value:
                                store.update_state(
                                    record.plugin_id,
                                    record.version,
                                    PluginState.REGISTERED.value,
                                )
                            self._manager.register(plugin)
                            self._owners[record.plugin_id] = record.owner_id
                            self._manifests[record.plugin_id] = manifest
                            self._hook_hashes[record.plugin_id] = hook_hashes
                            self._dependency_hashes[record.plugin_id] = (
                                dependency_hashes
                            )
            except PermissionError:
                # Revocation and current trust mismatch always fail closed.
                if not self._is_revoked(record.plugin_id, record.version):
                    self._restore_errors += 1
                    try:
                        store.update_state(
                            record.plugin_id,
                            record.version,
                            "invalid",
                        )
                    except Exception:
                        pass
                continue
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                self._restore_errors += 1
                try:
                    store.update_state(
                        record.plugin_id,
                        record.version,
                        "invalid",
                    )
                except Exception:
                    pass

    def _is_revoked(self, plugin_id: str, version: str) -> bool:
        if self._trust_store.is_revoked(plugin_id, version):
            return True
        store = self._state_store
        return store is not None and store.is_revoked(plugin_id, version)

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

    def _plugin_operation_action(
        self,
        identity: SecurityIdentity,
        plugin: IsolatedPlugin,
        manifest: PluginManifest,
        operation_id: str,
        arguments: Mapping[str, object],
    ) -> ProposedAction:
        declaration = manifest.operations.get(operation_id)
        if declaration is None:
            raise PermissionError("Plugin operation is not registered.")
        trusted = self._trust_store.operation(manifest, operation_id)
        snapshot = _canonical_operation_input(declaration.input_schema, arguments)
        dependency_hashes = self._trust_store.expected_dependencies(manifest)
        action_arguments: dict[str, object] = {
            "plugin_id": plugin.name,
            "plugin_version": plugin.version,
            "operation_id": operation_id,
            "operation_version": declaration.version,
            "callable_reference": trusted.callable_reference,
            "source_sha256": trusted.source_sha256,
            "dependency_hashes": dependency_hashes,
            "arguments": snapshot,
        }
        if plugin.manifest_digest is not None:
            action_arguments.update(
                publisher_id=plugin.publisher_id,
                key_id=plugin.key_id,
                manifest_digest=plugin.manifest_digest,
            )
        return self._action(
            identity,
            f"plugin:operation:{operation_id}@1",
            plugin.name,
            plugin.version,
            action_arguments,
        )

    @staticmethod
    def _metadata(
        plugin: IsolatedPlugin,
        owner_id: str,
        trust_classification: str | None = None,
    ) -> PluginMetadata:
        return PluginMetadata(
            name=plugin.name,
            version=plugin.version,
            plugin_type=plugin.plugin_type.value,
            state=plugin.state.value,
            owner_id=owner_id,
            trust_classification=(
                plugin.trust_classification
                if trust_classification is None
                else trust_classification
            ),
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


def _manifest_from_record(record: StoredPlugin) -> PluginManifest:
    raw = _strict_manifest_json_object(record.manifest_json)
    signature_fields = (
        "publisher_id",
        "key_id",
        "signature_algorithm",
        "signature",
    )
    if any(raw.get(field) is not None for field in signature_fields):
        manifest = parse_plugin_manifest_json(record.manifest_json)
        if manifest.plugin_id != record.plugin_id or manifest.version != record.version:
            raise ValueError("Persisted plugin identity does not match its record.")
        return manifest

    historical_base = {
        "schema_version",
        "plugin_id",
        "name",
        "version",
        "hooks",
        "required_permissions",
        "declared_operations",
        "runtime_requirements",
    }
    modern_base = {
        "manifest_schema_version",
        "plugin_id",
        "name",
        "version",
        "hooks",
        "required_permissions",
        "declared_operations",
        "runtime_requirements",
        "hook_hashes",
        "dependency_hashes",
        "publisher_id",
        "key_id",
        "signature_algorithm",
        "signature",
    }
    modern_optional = {"trust_level_request"}
    keys = frozenset(raw)
    if keys not in {
        frozenset(historical_base),
        frozenset(historical_base | {"operations"}),
        frozenset(modern_base),
        frozenset(modern_base | {"operations"}),
        frozenset(modern_base | modern_optional),
        frozenset(modern_base | modern_optional | {"operations"}),
    }:
        raise ValueError("Persisted plugin manifest is malformed.")
    if raw["plugin_id"] != record.plugin_id or raw["version"] != record.version:
        raise ValueError("Persisted plugin identity does not match its record.")
    if not isinstance(raw["hooks"], dict):
        raise TypeError("Persisted plugin hooks are malformed.")
    operations_raw = raw.get("operations", {})
    if not isinstance(operations_raw, dict):
        raise TypeError("Persisted plugin operations are malformed.")
    operations: dict[str, PluginOperationDeclaration] = {}
    for operation_id, item in operations_raw.items():
        if not isinstance(operation_id, str) or not isinstance(item, dict):
            raise ValueError("Persisted plugin operation is malformed.")
        historical_operation = {"version", "input_schema", "output_schema"}
        modern_operation = historical_operation | {
            "callable_reference",
            "source_sha256",
        }
        if frozenset(item) not in {
            frozenset(historical_operation),
            frozenset(modern_operation),
        }:
            raise ValueError("Persisted plugin operation fields are malformed.")
        if (
            not isinstance(item.get("version"), str)
            or not isinstance(item.get("input_schema"), dict)
            or not isinstance(item.get("output_schema"), dict)
            or not isinstance(item.get("callable_reference", ""), str)
            or not isinstance(item.get("source_sha256", ""), str)
        ):
            raise ValueError("Persisted plugin operation is malformed.")
        operations[operation_id] = PluginOperationDeclaration(
            operation_id,
            item["version"],
            item["input_schema"],
            item["output_schema"],
            item.get("callable_reference", ""),
            item.get("source_sha256", ""),
        )
    schema_version = raw.get("manifest_schema_version", raw.get("schema_version"))
    if isinstance(schema_version, bool) or not isinstance(schema_version, int):
        raise ValueError("Persisted plugin manifest schema version is malformed.")
    plugin_id = raw.get("plugin_id")
    name = raw.get("name")
    version = raw.get("version")
    required_permissions = raw.get("required_permissions")
    declared_operations = raw.get("declared_operations")
    runtime_requirements = raw.get("runtime_requirements")
    trust_level_request = _optional_record_string(raw, "trust_level_request")
    hook_hashes = raw.get("hook_hashes", {})
    dependency_hashes = raw.get("dependency_hashes", {})
    publisher_id = _optional_record_string(raw, "publisher_id")
    key_id = _optional_record_string(raw, "key_id")
    signature_algorithm = _optional_record_string(raw, "signature_algorithm")
    signature = _optional_record_string(raw, "signature")
    if (
        not isinstance(plugin_id, str)
        or not isinstance(name, str)
        or not isinstance(version, str)
        or not isinstance(required_permissions, list)
        or not all(isinstance(item, str) for item in required_permissions)
        or not isinstance(declared_operations, list)
        or not all(isinstance(item, str) for item in declared_operations)
        or not isinstance(runtime_requirements, list)
        or not all(isinstance(item, str) for item in runtime_requirements)
        or (
            trust_level_request is not None
            and not isinstance(trust_level_request, str)
        )
        or not isinstance(hook_hashes, dict)
        or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in hook_hashes.items()
        )
        or not isinstance(dependency_hashes, dict)
        or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in dependency_hashes.items()
        )
        or any(
            value is not None and not isinstance(value, str)
            for value in (publisher_id, key_id, signature_algorithm, signature)
        )
    ):
        raise ValueError("Persisted plugin manifest fields are malformed.")
    return PluginManifest(
        plugin_id=plugin_id,
        name=name,
        version=version,
        hooks=raw["hooks"],
        required_permissions=tuple(required_permissions),
        declared_operations=tuple(declared_operations),
        runtime_requirements=tuple(runtime_requirements),
        schema_version=schema_version,
        trust_level_request=trust_level_request,
        operations=operations,
        hook_hashes=hook_hashes,
        dependency_hashes=dependency_hashes,
        publisher_id=publisher_id,
        key_id=key_id,
        signature_algorithm=signature_algorithm,
        signature=signature,
    )


def _optional_record_string(
    record: Mapping[str, object],
    field: str,
) -> str | None:
    value = record.get(field)
    if value is not None and not isinstance(value, str):
        raise ValueError("Persisted plugin manifest fields are malformed.")
    return value


def _strict_manifest_json_object(payload: str) -> dict[str, object]:
    """Decode persisted JSON without duplicate keys or non-finite numbers."""
    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                raise ValueError("Persisted plugin manifest has duplicate keys.")
            result[key] = value
        return result

    def reject_constant(_value: str) -> NoReturn:
        raise ValueError("Persisted plugin manifest has a non-finite value.")

    try:
        raw = json.loads(
            payload,
            object_pairs_hook=pairs,
            parse_constant=reject_constant,
        )
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
        raise ValueError("Persisted plugin manifest JSON is invalid.") from exc
    if not isinstance(raw, dict):
        raise ValueError("Persisted plugin manifest must be an object.")
    return raw


def _canonical_operation_input(
    schema: Mapping[str, object],
    arguments: Mapping[str, object],
) -> dict[str, object]:
    if not isinstance(arguments, Mapping):
        raise TypeError("plugin operation arguments must be an object.")
    try:
        encoded = json.dumps(
            dict(arguments),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        value = json.loads(encoded)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("plugin operation arguments must be JSON data.") from exc
    if not isinstance(value, dict):
        raise ValueError("plugin operation arguments must be an object.")
    validator = Draft202012Validator(cast(Mapping[str, Any], _plain_schema(schema)))
    errors = tuple(validator.iter_errors(value))
    if errors:
        raise ValueError("plugin operation arguments do not match the schema.")
    return value


def _validate_operation_output(
    schema: Mapping[str, object],
    result: object,
) -> object:
    try:
        encoded = json.dumps(
            result,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        )
        snapshot = json.loads(encoded)
    except (TypeError, ValueError, RecursionError) as exc:
        raise RuntimeError("Plugin operation returned invalid JSON output.") from exc
    if tuple(
        Draft202012Validator(
            cast(Mapping[str, Any], _plain_schema(schema))
        ).iter_errors(snapshot)
    ):
        raise RuntimeError("Plugin operation output does not match its schema.")
    return snapshot


def _plain_schema(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _plain_schema(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_plain_schema(item) for item in value]
    return value
