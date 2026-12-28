"""
Runtime composition for Sentinel OS.
"""

from __future__ import annotations

import base64
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import TypeVar

from sentinel.automation.secure_runtime import SecureWorkflowRuntimeService
from sentinel.brain.providers import OpenAICompatibleReasoningProvider
from sentinel.brain.reasoning import ReasoningProvider
from sentinel.brain.runtime import BrainRuntimeService
from sentinel.capabilities.manager import CapabilityManager
from sentinel.devices.secure_runtime import SecureDeviceRuntimeService
from sentinel.execution.isolated_worker import IsolatedWorker, WorkerLimits
from sentinel.execution.runtime import ExecutionRuntimeService
from sentinel.execution.task_invocation import TaskOperation
from sentinel.infrastructure.configuration import Configuration
from sentinel.infrastructure.data_paths import resolve_database_path
from sentinel.infrastructure.secure_scheduler import SecureSchedulerRuntimeService
from sentinel.kernel.service import Service
from sentinel.knowledge.embeddings import (
    DummyEmbeddingProvider,
    EmbeddingProvider,
)
from sentinel.knowledge.knowledge_service import KnowledgeService
from sentinel.knowledge.persistent_vector_store import (
    PersistentVectorStore,
)
from sentinel.knowledge.runtime import KnowledgeRuntimeService
from sentinel.knowledge.sentence_transformer_embeddings import (
    SentenceTransformerEmbeddingProvider,
)
from sentinel.knowledge.vector_store import InMemoryVectorStore, VectorStore
from sentinel.memory.access import MemoryAccessMode
from sentinel.memory.runtime import MemoryRuntimeService
from sentinel.memory.service import MemoryService
from sentinel.orchestration.runtime import OrchestrationRuntimeService
from sentinel.plugins.manifest import (
    PluginTrustStore,
    TrustedPluginOperation,
    TrustedPluginRecord,
)
from sentinel.plugins.secure_runtime import SecurePluginRuntimeService
from sentinel.plugins.signatures import PublisherTrustStore, TrustedPublisherKey
from sentinel.plugins.state_store import SQLitePluginStateStore
from sentinel.security.action_policy import (
    ActionAuditRecorder,
    ActionPolicy,
    ApprovalVerifier,
)
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager
from sentinel.security.service import SecurityService
from sentinel.storage.backends.sqlite import SQLiteBackend
from sentinel.storage.runtime import StorageRuntimeService
from sentinel.sync.key_provider import SigningKeyProvider
from sentinel.sync.secure_runtime import SecureSyncRuntimeService

_ServiceT = TypeVar("_ServiceT", bound=Service)


def _parse_publisher_time(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Publisher validity must be an ISO-8601 string.")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Publisher validity timestamps must include a timezone.")
    return parsed


class AuthenticatedIdentityResolver:
    """Resolve an active authenticated session through SecurityService."""

    __slots__ = ("_security_service",)

    def __init__(self, security_service: SecurityService) -> None:
        if not isinstance(security_service, SecurityService):
            raise TypeError("security_service must be a SecurityService.")
        self._security_service = security_service

    def resolve(self, session_token: str) -> SecurityIdentity | None:
        """Return the identity of a valid session, or None when rejected."""
        if not isinstance(session_token, str) or not session_token:
            return None
        session = self._security_service.resolve_session(session_token)
        return None if session is None else session.identity


class Runtime:
    """
    Composed Sentinel runtime.

    Runtime owns the service graph produced by RuntimeComposer.
    Lifecycle remains owned by Bootstrap and Kernel.
    """

    def __init__(
        self,
        services: tuple[Service, ...],
        *,
        security_service: SecurityService | None = None,
        security_manager: SecurityManager | None = None,
        action_policy: ActionPolicy | None = None,
        approval_verifier: ApprovalVerifier | None = None,
    ) -> None:
        if not isinstance(services, tuple):
            raise TypeError("services must be a tuple of Service instances.")

        if not all(isinstance(service, Service) for service in services):
            raise TypeError("services must contain only Service instances.")

        names = [service.name for service in services]

        if len(names) != len(set(names)):
            raise ValueError("Runtime service names must be unique.")

        if security_service is not None and not isinstance(
            security_service,
            SecurityService,
        ):
            raise TypeError("security_service must be a SecurityService or None.")
        if action_policy is not None and not isinstance(action_policy, ActionPolicy):
            raise TypeError("action_policy must be an ActionPolicy or None.")
        if (
            action_policy is not None
            and security_service is not None
            and action_policy.security is not security_service.security_manager
        ):
            raise ValueError("Runtime security services must share one manager.")
        policy_verifier = (
            None if action_policy is None else action_policy.approval_verifier
        )
        if (
            approval_verifier is not None
            and policy_verifier is not None
            and approval_verifier is not policy_verifier
        ):
            raise ValueError("Runtime and ActionPolicy approval providers differ.")

        if security_manager is not None and not isinstance(
            security_manager, SecurityManager
        ):
            raise TypeError("security_manager must be a SecurityManager or None.")
        if (
            security_manager is not None
            and security_service is not None
            and security_service.security_manager is not security_manager
        ):
            raise ValueError("Runtime security services must share one manager.")
        if (
            security_manager is not None
            and action_policy is not None
            and action_policy.security is not security_manager
        ):
            raise ValueError("Runtime security manager and ActionPolicy differ.")

        self._services = services
        self._security_service = security_service
        self._security_manager = (
            security_manager
            if security_manager is not None
            else security_service.security_manager
            if security_service is not None
            else None if action_policy is None else action_policy.security
        )
        self._identity_resolver = (
            None
            if security_service is None
            else AuthenticatedIdentityResolver(security_service)
        )
        self._action_policy = action_policy
        self._approval_verifier = (
            policy_verifier if approval_verifier is None else approval_verifier
        )

    @property
    def services(self) -> tuple[Service, ...]:
        """Return the composed runtime services."""
        return self._services

    @property
    def security_service(self) -> SecurityService | None:
        """Return the shared authenticated identity and permission service."""
        return self._security_service

    @property
    def security_manager(self) -> SecurityManager | None:
        """Return the manager shared by policy and identity services."""
        return self._security_manager

    @property
    def identity_resolver(self) -> AuthenticatedIdentityResolver | None:
        """Return the trusted session-backed identity resolver."""
        return self._identity_resolver

    @property
    def action_policy(self) -> ActionPolicy | None:
        """Return the shared deny-by-default action policy, if configured."""
        return self._action_policy

    @property
    def approval_verifier(self) -> ApprovalVerifier | None:
        """Return the provider used for action-bound approvals, if configured."""
        return self._approval_verifier

    @property
    def audit_recorder(self) -> ActionAuditRecorder | None:
        """Return the policy's configured audit recorder, if any."""
        if self._action_policy is None:
            return None
        return self._action_policy.audit_recorder

    @property
    def isolated_worker(self) -> IsolatedWorker | None:
        """Return the worker owned by the Execution runtime service."""
        return self.execution.isolated_worker

    def get(
        self,
        name: str,
    ) -> Service:
        """
        Return a composed runtime service by name.

        Raises:
            TypeError:
                If name is not a string.
            ValueError:
                If name is empty.
            KeyError:
                If the service does not exist.
        """
        if not isinstance(name, str):
            raise TypeError("name must be a string.")

        name = name.strip()

        if not name:
            raise ValueError("name must not be empty.")

        for service in self._services:
            if service.name == name:
                return service

        raise KeyError(f"Service '{name}' is not registered.")

    def get_typed(
        self,
        name: str,
        service_type: type[_ServiceT],
    ) -> _ServiceT:
        """
        Return a composed service validated against an expected type.

        Raises:
            TypeError:
                If service_type is invalid or the service is not an
                instance of the requested type.
        """
        if not isinstance(service_type, type):
            raise TypeError("service_type must be a type.")

        service = self.get(name)

        if not isinstance(service, service_type):
            raise TypeError(
                f"Service '{name}' is not an instance of {service_type.__name__}."
            )

        return service

    @property
    def execution(self) -> ExecutionRuntimeService:
        """Return the Execution runtime service."""
        return self.get_typed(
            "execution",
            ExecutionRuntimeService,
        )

    @property
    def workflows(self) -> SecureWorkflowRuntimeService:
        """Return the authenticated, declarative workflow runtime service."""
        return self.get_typed("workflows", SecureWorkflowRuntimeService)

    @property
    def scheduler(self) -> SecureSchedulerRuntimeService:
        """Return the owner-bound scheduler for secured workflows."""
        return self.get_typed("scheduler", SecureSchedulerRuntimeService)

    @property
    def plugins(self) -> SecurePluginRuntimeService:
        """Return the authenticated, isolated plugin runtime service."""
        return self.get_typed("plugins", SecurePluginRuntimeService)

    @property
    def devices(self) -> SecureDeviceRuntimeService:
        """Return the authenticated, metadata-only device service."""
        return self.get_typed("devices", SecureDeviceRuntimeService)

    @property
    def sync(self) -> SecureSyncRuntimeService:
        """Return the opt-in, authenticated cross-device sync service."""
        return self.get_typed("sync", SecureSyncRuntimeService)

    @property
    def orchestration(self) -> OrchestrationRuntimeService:
        """Return the Orchestration runtime service."""
        return self.get_typed(
            "orchestration",
            OrchestrationRuntimeService,
        )

    @property
    def memory(self) -> MemoryRuntimeService:
        """Return the Memory runtime service."""
        return self.get_typed(
            "memory",
            MemoryRuntimeService,
        )

    @property
    def knowledge(self) -> KnowledgeRuntimeService:
        """Return the Knowledge runtime service."""
        return self.get_typed(
            "knowledge",
            KnowledgeRuntimeService,
        )

    @property
    def brain(self) -> BrainRuntimeService:
        """Return the optional model reasoning service."""
        return self.get_typed("brain", BrainRuntimeService)

    @property
    def storage(self) -> StorageRuntimeService:
        """Return the configured Storage runtime service."""
        return self.get_typed("storage", StorageRuntimeService)

    def __iter__(self) -> Iterator[Service]:
        """Iterate over the composed runtime services."""
        return iter(self._services)

    def __len__(self) -> int:
        """Return the number of composed runtime services."""
        return len(self._services)

    def __repr__(self) -> str:
        """Return a useful runtime representation."""
        names = ", ".join(service.name for service in self._services)
        return f"Runtime(services=({names}))"


class RuntimeComposer:
    """Construct and wire Sentinel Kernel runtime services."""

    def __init__(
        self,
        *,
        capabilities: CapabilityManager | None = None,
        security: SecurityManager | None = None,
        security_service: SecurityService | None = None,
        identity: SecurityIdentity | None = None,
        action_policy: ActionPolicy | None = None,
        signing_key_provider: SigningKeyProvider | None = None,
        approval_verifier: ApprovalVerifier | None = None,
        isolated_worker: IsolatedWorker | None = None,
        task_operations: tuple[TaskOperation, ...] = (),
        memory: MemoryService | None = None,
        memory_access_mode: MemoryAccessMode = MemoryAccessMode.SECURE,
        knowledge: KnowledgeService | None = None,
        knowledge_vector_store: VectorStore | None = None,
        configuration: Configuration | None = None,
        max_active_tasks: int = 1024,
    ) -> None:
        self._capabilities = capabilities
        if action_policy is None and isolated_worker is not None:
            action_policy = isolated_worker.action_policy
        if security_service is not None and not isinstance(
            security_service,
            SecurityService,
        ):
            raise TypeError("security_service must be a SecurityService instance.")
        if (
            security is not None
            and security_service is not None
            and security is not security_service.security_manager
        ):
            raise ValueError("security and security_service must share one manager.")
        self._security_service = security_service
        self._security = (
            security
            if security is not None
            else action_policy.security
            if action_policy is not None
            else security_service.security_manager
            if security_service is not None
            else SecurityManager()
        )
        if action_policy is not None and self._security is not action_policy.security:
            raise ValueError("action_policy must use the runtime SecurityManager.")
        self._identity = identity
        if signing_key_provider is not None and not isinstance(
            signing_key_provider, SigningKeyProvider
        ):
            raise TypeError(
                "signing_key_provider must be a SigningKeyProvider."
            )
        self._signing_key_provider = signing_key_provider
        self._action_policy = action_policy
        self._approval_verifier = approval_verifier
        if (
            action_policy is not None
            and approval_verifier is not None
            and action_policy.approval_verifier is not approval_verifier
        ):
            raise ValueError("approval_verifier must be the policy's verifier.")
        if action_policy is not None and approval_verifier is None:
            self._approval_verifier = action_policy.approval_verifier
        self._task_operations = task_operations
        if isolated_worker is not None and not isinstance(
            isolated_worker,
            IsolatedWorker,
        ):
            raise TypeError("isolated_worker must be an IsolatedWorker instance.")
        if (
            isolated_worker is not None
            and action_policy is not None
            and isolated_worker.action_policy is not action_policy
        ):
            raise ValueError("isolated_worker must use the runtime ActionPolicy.")
        self._isolated_worker = isolated_worker
        if not isinstance(memory_access_mode, MemoryAccessMode):
            raise TypeError("memory_access_mode must be a MemoryAccessMode.")
        self._memory = memory
        self._memory_access_mode = memory_access_mode
        self._knowledge = knowledge
        self._knowledge_vector_store = knowledge_vector_store
        self._configuration = configuration
        self._max_active_tasks = max_active_tasks

    def compose(self) -> Runtime:
        """
        Construct the core Sentinel runtime.

        The returned Runtime contains the shared Memory and Knowledge
        dependencies used by the core runtime services.
        """
        environment = (
            None
            if self._configuration is None
            else self._configuration.get("runtime.environment")
        )
        production = (
            isinstance(environment, str)
            and environment.strip().lower() == "production"
        )
        if (
            production
            and self._memory_access_mode is not MemoryAccessMode.SECURE
        ):
            raise RuntimeError(
                "Production runtime requires the secure memory access mode."
            )

        shared_memory = (
            self._memory
            if self._memory is not None
            else self._create_memory_service(self._configuration)
        )
        if production and not shared_memory.has_encrypted_persistent_storage:
            raise RuntimeError(
                "Injected production memory must use owner-aware encrypted "
                "persistent storage."
            )
        shared_memory._configure_access_mode(self._memory_access_mode)

        resolved_vector_store = (
            self._knowledge_vector_store
            if self._knowledge_vector_store is not None
            else self._create_knowledge_vector_store(
                self._configuration,
            )
        )

        embedding_provider = (
            self._create_embedding_provider(self._configuration)
            if self._knowledge is None
            else None
        )

        knowledge_runtime = KnowledgeRuntimeService(
            knowledge=self._knowledge,
            embedding_provider=embedding_provider,
            vector_store=resolved_vector_store,
        )

        shared_knowledge = knowledge_runtime.knowledge

        worker = self._isolated_worker
        if worker is None:
            worker = self._create_isolated_worker(
                self._configuration,
                self._action_policy,
            )

        execution_runtime = ExecutionRuntimeService(
            action_policy=self._action_policy,
            isolated_worker=worker,
            task_operations=self._task_operations,
            max_active_tasks=self._max_active_tasks,
        )
        database = (
            None
            if self._action_policy is None
            else getattr(self._action_policy.audit_recorder, "database", None)
        )
        resolver = (
            None
            if self._security_service is None
            else AuthenticatedIdentityResolver(self._security_service).resolve
        )
        workflow_database, scheduler_database = self._resolve_operational_databases(
            self._configuration,
            audit_database=database,
        )
        plugin_state_store = self._create_plugin_state_store(
            self._configuration,
            audit_database=database,
            operational_databases=(workflow_database, scheduler_database),
        )
        plugin_runtime = SecurePluginRuntimeService(
            worker,
            self._security_service,
            self._action_policy,
            resolver,
            self._create_plugin_trust_store(self._configuration),
            plugin_state_store,
            publisher_trust_store=self._create_plugin_publisher_trust_store(
                self._configuration
            ),
        )
        workflow_runtime = SecureWorkflowRuntimeService(
            execution_runtime,
            self._security_service,
            self._action_policy,
            resolver,
            workflow_database,
            plugins=plugin_runtime,
        )
        scheduler_runtime = SecureSchedulerRuntimeService(
            workflow_runtime,
            self._security_service,
            self._action_policy,
            scheduler_database,
        )
        services: tuple[Service, ...] = (
            execution_runtime,
            plugin_runtime,
            workflow_runtime,
            scheduler_runtime,
            OrchestrationRuntimeService(
                capabilities=self._capabilities,
                security=self._security,
                identity=self._identity,
                action_policy=self._action_policy,
                memory=shared_memory,
                knowledge=shared_knowledge,
                require_session=(
                    self._memory_access_mode is MemoryAccessMode.SECURE
                ),
            ),
            MemoryRuntimeService(
                memory=shared_memory,
            ),
            knowledge_runtime,
        )

        device_runtime = SecureDeviceRuntimeService(
            self._security_service,
            self._action_policy,
            resolver,
        )
        services = (*services, device_runtime)

        reasoning_provider = self._create_reasoning_provider(
            self._configuration,
        )
        if reasoning_provider is not None:
            services = (
                *services,
                BrainRuntimeService(
                    reasoning_provider,
                    security_service=self._security_service,
                    action_policy=self._action_policy,
                ),
            )

        if self._configuration is not None and self._configuration.exists("storage"):
            backend = self._configuration.get("storage.backend", "memory")
            database = self._configuration.get(
                "storage.database",
                "data/sentinel.db",
            )
            if str(backend).strip().lower() == "sqlite":
                database = resolve_database_path(
                    self._configuration,
                    "storage.database",
                    "data/sentinel.db",
                )
            directory = self._configuration.get(
                "storage.directory",
                "data/storage",
            )
            storage_runtime = StorageRuntimeService(
                backend=backend,
                database=database,
                directory=directory,
            )
            services = (*services, storage_runtime)

            if self._configuration.get("sync.enabled", False):
                if self._security_service is None or self._action_policy is None:
                    raise ValueError(
                        "Enabled sync requires shared security services."
                    )
                if self._action_policy.approval_verifier is None:
                    raise ValueError(
                        "Enabled sync requires an approval provider for peer changes."
                    )

                required_operations = (
                    "sync:trust_peer@1",
                    "sync:untrust_peer@1",
                )
                for operation in required_operations:
                    matching_rule = any(
                        getattr(rule.action_type, "value", None) == "device"
                        and rule.operation == operation
                        and getattr(rule.risk, "value", None) in {"high", "critical"}
                        and getattr(rule.permission, "value", None) == "configure"
                        and rule.resource is None
                        and rule.resource_prefix == "sync-peer:"
                        for rule in self._action_policy.rules
                    )
                    if not matching_rule:
                        raise ValueError(
                            "Enabled sync requires an explicit HIGH/CRITICAL DEVICE "
                            f"rule for {operation} with CONFIGURE and sync-peer: scope."
                        )

                apply_rule = any(
                    getattr(rule.action_type, "value", None) == "device"
                    and rule.operation == "sync:apply_message@1"
                    and getattr(rule.risk, "value", None) == "medium"
                    and getattr(rule.permission, "value", None) == "execute"
                    and rule.resource is None
                    and rule.resource_prefix == "sync-peer:"
                    for rule in self._action_policy.rules
                )
                if not apply_rule:
                    raise ValueError(
                        "Enabled sync requires an explicit MEDIUM DEVICE rule "
                        "for sync:apply_message@1 with EXECUTE and sync-peer: scope."
                    )

                create_rule = any(
                    getattr(rule.action_type, "value", None) == "device"
                    and rule.operation == "sync:create_message@1"
                    and getattr(rule.risk, "value", None) == "medium"
                    and getattr(rule.permission, "value", None) == "execute"
                    and rule.resource is None
                    and rule.resource_prefix == "sync-peer:"
                    for rule in self._action_policy.rules
                )
                if not create_rule:
                    raise ValueError(
                        "Enabled sync requires an explicit MEDIUM DEVICE rule "
                        "for sync:create_message@1 with EXECUTE and sync-peer: scope."
                    )

                sync_runtime = SecureSyncRuntimeService(
                    storage=storage_runtime,
                    device_id=self._configuration.get("sync.device_id"),
                    security_service=self._security_service,
                    action_policy=self._action_policy,
                    identity_resolver=resolver,
                    signing_key_provider=self._signing_key_provider,
                )
                services = (*services, sync_runtime)

        return Runtime(
            services,
            security_service=self._security_service,
            security_manager=self._security,
            action_policy=self._action_policy,
            approval_verifier=self._approval_verifier,
        )

    @staticmethod
    def _create_plugin_trust_store(
        configuration: Configuration | None,
    ) -> PluginTrustStore:
        """Load explicit host trust records; absent configuration trusts none."""
        if configuration is None:
            return PluginTrustStore()
        configured = configuration.get("plugins.trusted_plugins", [])
        if not isinstance(configured, list):
            raise ValueError("plugins.trusted_plugins must be a list.")
        records: list[TrustedPluginRecord] = []
        for item in configured:
            if not isinstance(item, dict):
                raise ValueError("Each trusted plugin record must be a mapping.")
            plugin_id = item.get("plugin_id")
            version = item.get("version")
            hook_references = item.get("hooks")
            hook_hashes = item.get("hook_hashes")
            dependency_hashes = item.get("dependency_hashes", {})
            operation_config = item.get("operations", {})
            if (
                not isinstance(plugin_id, str)
                or not isinstance(version, str)
                or not isinstance(hook_references, dict)
                or any(
                    not isinstance(hook, str) or not isinstance(reference, str)
                    for hook, reference in hook_references.items()
                )
                or not isinstance(hook_hashes, dict)
                or any(
                    not isinstance(hook, str) or not isinstance(digest, str)
                    for hook, digest in hook_hashes.items()
                )
                or not isinstance(dependency_hashes, dict)
                or any(
                    not isinstance(module, str) or not isinstance(digest, str)
                    for module, digest in dependency_hashes.items()
                )
                or not isinstance(operation_config, dict)
            ):
                raise ValueError("Trusted plugin record fields are invalid.")
            trusted_operations: dict[str, TrustedPluginOperation] = {}
            for operation_id, operation in operation_config.items():
                if (
                    not isinstance(operation_id, str)
                    or not isinstance(operation, dict)
                    or not isinstance(operation.get("version"), str)
                    or not isinstance(operation.get("callable"), str)
                    or not isinstance(operation.get("sha256"), str)
                    or not isinstance(operation.get("input_schema"), dict)
                    or not isinstance(operation.get("output_schema"), dict)
                ):
                    raise ValueError("Trusted plugin operation fields are invalid.")
                trusted_operations[operation_id] = TrustedPluginOperation(
                    operation_id,
                    operation["version"],
                    operation["callable"],
                    operation["sha256"],
                    operation["input_schema"],
                    operation["output_schema"],
                )
            records.append(
                TrustedPluginRecord(
                    plugin_id,
                    version,
                    hook_references,
                    hook_hashes,
                    dependency_hashes,
                    trusted_operations,
                )
            )
        revoked_values = configuration.get("plugins.revoked_plugins", [])
        if not isinstance(revoked_values, list):
            raise ValueError("plugins.revoked_plugins must be a list.")
        revoked: list[tuple[str, str]] = []
        for item in revoked_values:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("plugin_id"), str)
                or not isinstance(item.get("version"), str)
            ):
                raise ValueError("Revoked plugin entries are invalid.")
            revoked.append((item["plugin_id"], item["version"]))
        return PluginTrustStore(tuple(records), revoked=tuple(revoked))

    @staticmethod
    def _create_plugin_publisher_trust_store(
        configuration: Configuration | None,
    ) -> PublisherTrustStore:
        """Load host-provisioned Ed25519 public keys; private keys are rejected."""
        if configuration is None:
            return PublisherTrustStore()
        configured = configuration.get("plugins.trusted_publishers", [])
        if not isinstance(configured, list):
            raise ValueError("plugins.trusted_publishers must be a list.")
        keys: list[TrustedPublisherKey] = []
        for item in configured:
            if not isinstance(item, dict):
                raise ValueError("Each trusted publisher key must be a mapping.")
            allowed_fields = {
                "publisher_id", "key_id", "public_key", "allowed_plugins",
                "active", "revoked", "not_before", "not_after",
            }
            if set(item) - allowed_fields or not {
                "publisher_id", "key_id", "public_key", "allowed_plugins"
            }.issubset(item):
                raise ValueError("Trusted publisher key fields are invalid.")
            encoded = item["public_key"]
            allowed = item["allowed_plugins"]
            if (
                not isinstance(item.get("publisher_id"), str)
                or not isinstance(item.get("key_id"), str)
                or not isinstance(encoded, str)
                or not isinstance(allowed, list)
                or not all(isinstance(scope, str) for scope in allowed)
                or not isinstance(item.get("active", True), bool)
                or not isinstance(item.get("revoked", False), bool)
            ):
                raise ValueError("Trusted publisher key fields are invalid.")
            try:
                public_key = base64.b64decode(encoded, validate=True)
                not_before = _parse_publisher_time(item.get("not_before"))
                not_after = _parse_publisher_time(item.get("not_after"))
            except (ValueError, TypeError) as exc:
                raise ValueError("Trusted publisher key fields are invalid.") from exc
            keys.append(
                TrustedPublisherKey(
                    publisher_id=item["publisher_id"],
                    key_id=item["key_id"],
                    public_key=public_key,
                    allowed_plugins=tuple(allowed),
                    active=item.get("active", True),
                    revoked=item.get("revoked", False),
                    not_before=not_before,
                    not_after=not_after,
                )
            )
        revoked_publishers = configuration.get(
            "plugins.revoked_publishers", []
        )
        if not isinstance(revoked_publishers, list):
            raise ValueError("plugins.revoked_publishers must be a list.")
        return PublisherTrustStore(
            tuple(keys),
            revoked_publishers=tuple(revoked_publishers),
        )

    @staticmethod
    def _create_plugin_state_store(
        configuration: Configuration | None,
        *,
        audit_database: str | Path | None,
        operational_databases: tuple[Path | None, Path | None],
    ) -> SQLitePluginStateStore | None:
        """Create durable state storage whenever production or explicitly set."""
        if configuration is None:
            return None
        environment = configuration.get("runtime.environment")
        production = (
            isinstance(environment, str)
            and environment.strip().lower() == "production"
        )
        if not production and not configuration.exists("plugins.database_path"):
            return None
        database = resolve_database_path(
            configuration,
            "plugins.database_path",
            "data/sentinel-plugins.sqlite3",
        ).expanduser().resolve()
        other_databases = [
            None if audit_database is None else Path(audit_database).resolve(),
            *(
                None if path is None else path.resolve()
                for path in operational_databases
            ),
        ]
        if database in {path for path in other_databases if path is not None}:
            raise ValueError(
                "Plugin state must use a separate database from audit, workflow, "
                "and scheduler state."
            )
        return SQLitePluginStateStore(database)

    @staticmethod
    def _create_isolated_worker(
        configuration: Configuration | None,
        action_policy: ActionPolicy | None,
    ) -> IsolatedWorker:
        """Build a fail-closed worker using only explicit configuration."""
        if configuration is None:
            return IsolatedWorker(
                allowed_modules=set(),
                action_policy=action_policy,
            )

        allowed_modules = configuration.get(
            "execution.worker.allowed_modules",
            [],
        )
        environment_allowlist = configuration.get(
            "execution.worker.environment_allowlist",
            [],
        )
        if not isinstance(allowed_modules, list) or any(
            not isinstance(module, str) or not module.strip()
            for module in allowed_modules
        ):
            raise ValueError(
                "execution.worker.allowed_modules must be a list of module names."
            )
        if not isinstance(environment_allowlist, list) or any(
            not isinstance(name, str) or not name.strip()
            for name in environment_allowlist
        ):
            raise ValueError(
                "execution.worker.environment_allowlist must be a list of names."
            )
        limits_config = configuration.get("execution.worker.limits", {})
        if not isinstance(limits_config, dict):
            raise ValueError("execution.worker.limits must be a mapping.")
        try:
            limits = WorkerLimits(**limits_config)
        except (TypeError, ValueError) as exc:
            raise ValueError("execution.worker.limits is invalid.") from exc

        cwd_value = configuration.get("execution.worker.cwd")
        if cwd_value is not None and not isinstance(cwd_value, (str, Path)):
            raise ValueError("execution.worker.cwd must be a path or None.")
        grace = configuration.get(
            "execution.worker.terminate_grace_seconds",
            1.0,
        )
        bubblewrap = configuration.get("execution.worker.bubblewrap", False)
        if isinstance(grace, bool) or not isinstance(grace, (int, float)):
            raise ValueError(
                "execution.worker.terminate_grace_seconds must be numeric."
            )
        if not isinstance(bubblewrap, bool):
            raise ValueError("execution.worker.bubblewrap must be a Boolean.")

        workspace_parent_value = configuration.get(
            "execution.worker.workspace_parent"
        )
        if workspace_parent_value is not None and not isinstance(
            workspace_parent_value, (str, Path)
        ):
            raise ValueError(
                "execution.worker.workspace_parent must be a path or None."
            )
        if bubblewrap:
            if cwd_value is not None:
                raise ValueError(
                    "execution.worker.cwd cannot be used with Bubblewrap; "
                    "configure execution.worker.workspace_parent."
                )
            if workspace_parent_value is None:
                raise ValueError(
                    "execution.worker.workspace_parent is required "
                    "when Bubblewrap is enabled."
                )
        elif workspace_parent_value is not None:
            raise ValueError(
                "execution.worker.workspace_parent requires Bubblewrap."
            )

        return IsolatedWorker(
            allowed_modules=set(allowed_modules),
            limits=limits,
            cwd=cwd_value,
            workspace_parent=workspace_parent_value,
            terminate_grace_seconds=float(grace),
            bubblewrap=bubblewrap,
            environment_allowlist=environment_allowlist,
            action_policy=action_policy,
        )

    @staticmethod
    def _create_reasoning_provider(
        configuration: Configuration | None,
    ) -> ReasoningProvider | None:
        """Build a model provider only when reasoning is explicitly enabled."""
        if configuration is None:
            return None
        enabled = configuration.get("brain.reasoning.enabled", False)
        if not isinstance(enabled, bool):
            raise ValueError("brain.reasoning.enabled must be a Boolean.")
        if not enabled:
            return None

        provider_name = configuration.get(
            "brain.reasoning.provider", "openai-compatible"
        )
        model = configuration.get("brain.reasoning.model")
        base_url = configuration.get(
            "brain.reasoning.base_url", "https://api.openai.com/v1"
        )
        api_key_env = configuration.get("brain.reasoning.api_key_env", "OPENAI_API_KEY")
        if provider_name != "openai-compatible":
            raise ValueError("Unsupported brain reasoning provider.")
        if not isinstance(model, str) or not model.strip():
            raise ValueError(
                "brain.reasoning.model is required when reasoning is enabled."
            )
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("brain.reasoning.base_url must be a non-empty string.")
        if not isinstance(api_key_env, str) or not api_key_env.isidentifier():
            raise ValueError("brain.reasoning.api_key_env must be an environment name.")

        timeout = configuration.get("brain.reasoning.timeout_seconds", 30.0)
        output_tokens = configuration.get("brain.reasoning.max_output_tokens", 1024)
        request_chars = configuration.get("brain.reasoning.max_request_chars", 64000)
        response_bytes = configuration.get(
            "brain.reasoning.max_response_bytes",
            1_000_000,
        )
        retries = configuration.get("brain.reasoning.max_retries", 0)
        return OpenAICompatibleReasoningProvider(
            model,
            api_key=os.environ.get(api_key_env, ""),
            base_url=base_url,
            timeout_seconds=timeout,
            max_output_tokens=output_tokens,
            max_request_chars=request_chars,
            max_response_bytes=response_bytes,
            max_retries=retries,
        )

    @staticmethod
    def _create_embedding_provider(
        configuration: Configuration | None,
    ) -> EmbeddingProvider:
        """Create the configured Knowledge embedding provider.

        The default remains deterministic and lightweight. The local
        sentence-transformer model is loaded only when explicitly selected.
        """
        if configuration is None:
            return DummyEmbeddingProvider()

        provider_value = configuration.get(
            "knowledge.embedding.provider",
            "dummy",
        )
        if not isinstance(provider_value, str):
            raise ValueError("knowledge.embedding.provider must be a string.")

        provider = provider_value.strip().lower()

        if provider == "dummy":
            return DummyEmbeddingProvider()

        if provider == "sentence-transformers":
            model = configuration.get(
                "knowledge.embedding.model",
                SentenceTransformerEmbeddingProvider.DEFAULT_MODEL,
            )
            device = configuration.get(
                "knowledge.embedding.device",
                "cpu",
            )
            batch_size = configuration.get(
                "knowledge.embedding.batch_size",
                32,
            )

            if not isinstance(model, str) or not model.strip():
                raise ValueError(
                    "knowledge.embedding.model must be a non-empty string."
                )
            if not isinstance(device, str) or not device.strip():
                raise ValueError(
                    "knowledge.embedding.device must be a non-empty string."
                )
            if (
                isinstance(batch_size, bool)
                or not isinstance(batch_size, int)
                or batch_size <= 0
            ):
                raise ValueError(
                    "knowledge.embedding.batch_size must be a positive integer."
                )

            return SentenceTransformerEmbeddingProvider(
                model_name=model,
                device=device,
                batch_size=batch_size,
            )

        raise ValueError(f"Unsupported knowledge embedding provider: {provider!r}.")

    @staticmethod
    def _resolve_operational_databases(
        configuration: Configuration | None,
        *,
        audit_database: str | Path | None,
    ) -> tuple[Path | None, Path | None]:
        """Keep workflow and scheduler state out of security audit storage."""
        if configuration is None:
            return (
                None if audit_database is None else Path(audit_database),
                None if audit_database is None else Path(audit_database),
            )
        if (
            audit_database is None
            and not configuration.exists("workflow.database_path")
            and not configuration.exists("scheduler.database_path")
        ):
            return None, None

        workflow_database = resolve_database_path(
            configuration,
            "workflow.database_path",
            "data/sentinel-workflows.sqlite3",
        )
        scheduler_database = resolve_database_path(
            configuration,
            "scheduler.database_path",
            "data/sentinel-scheduler.sqlite3",
        )
        workflow_database = workflow_database.expanduser().resolve()
        scheduler_database = scheduler_database.expanduser().resolve()
        if workflow_database == scheduler_database:
            raise ValueError(
                "workflow.database_path and scheduler.database_path must be separate."
            )
        if audit_database is not None:
            audit_path = Path(audit_database).expanduser().resolve()
            if audit_path in {workflow_database, scheduler_database}:
                raise ValueError(
                    "Workflow and scheduler databases must be separate from "
                    "security.action_policy.audit_database."
                )
            RuntimeComposer._reject_legacy_operational_state(
                audit_path,
                {
                    "secure_workflows",
                    "workflow_runs",
                    "workflow_history",
                    "secure_schedules",
                    "scheduled_occurrences",
                },
            )
        return workflow_database, scheduler_database

    @staticmethod
    def _reject_legacy_operational_state(
        audit_database: Path,
        operational_tables: set[str],
    ) -> None:
        """Avoid silently abandoning legacy workflow/scheduler rows in audit DB."""
        if not audit_database.is_file():
            return
        uri = audit_database.as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True)) as connection:
                rows = connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
        except sqlite3.Error as exc:
            raise RuntimeError(
                "Legacy operational storage could not be inspected safely."
            ) from exc
        found = sorted(
            str(row[0]) for row in rows if row and row[0] in operational_tables
        )
        if found:
            raise RuntimeError(
                "Legacy workflow/scheduler state remains in the security audit "
                "database (" + ", ".join(found) + "). A verified data migration "
                "is required before using separate operational databases."
            )

    def _create_memory_service(
        self,
        configuration: Configuration | None,
    ) -> MemoryService:
        """Create memory storage with explicit production persistence policy."""
        if configuration is None:
            return MemoryService(access_mode=self._memory_access_mode)

        environment = configuration.get("runtime.environment")
        production = (
            isinstance(environment, str)
            and environment.strip().lower() == "production"
        )
        backend = configuration.get("memory.backend", "memory")
        if not isinstance(backend, str) or not backend.strip():
            raise ValueError("memory.backend must be a non-empty string.")
        normalized_backend = backend.strip().lower()

        if production and normalized_backend != "encrypted_sqlite":
            raise RuntimeError(
                "Production memory requires memory.backend: encrypted_sqlite; "
                "in-memory or plaintext memory is not accepted."
            )
        if normalized_backend == "memory":
            return MemoryService(access_mode=self._memory_access_mode)
        if normalized_backend == "sqlite":
            if production:
                raise RuntimeError("Plaintext SQLite memory is disabled in production.")
            database = resolve_database_path(
                configuration,
                "memory.database_path",
                "data/sentinel-memory.sqlite3",
            )
            return MemoryService.with_sqlite(database)
        if normalized_backend == "encrypted_sqlite":
            database = resolve_database_path(
                configuration,
                "memory.database_path",
                "data/sentinel-memory.sqlite3",
            )
            service_name = configuration.get(
                "memory.keyring_service", "sentinel-os-memory-v1"
            )
            username = configuration.get("memory.keyring_username", "default")
            if not isinstance(service_name, str) or not isinstance(username, str):
                raise ValueError("Memory keyring identifiers must be strings.")
            return MemoryService.with_keyring_encrypted_sqlite(
                database,
                service_name=service_name,
                username=username,
            )
        raise ValueError(
            "memory.backend must be one of: memory, sqlite, encrypted_sqlite."
        )

    @staticmethod
    def _create_knowledge_vector_store(
        configuration: Configuration | None,
    ) -> VectorStore:
        """
        Create the configured Knowledge vector store.

        The default backend is in-memory.

        Supported configuration:

            knowledge:
                backend: memory

        or:

            knowledge:
                backend: sqlite
                database_path: data/sentinel-knowledge.db
        """
        if configuration is None:
            return InMemoryVectorStore()

        backend = (
            str(
                configuration.get(
                    "knowledge.backend",
                    "memory",
                )
            )
            .strip()
            .lower()
        )

        if backend == "memory":
            return InMemoryVectorStore()

        if backend == "sqlite":
            database_path = resolve_database_path(
                configuration,
                "knowledge.database_path",
                "data/sentinel-knowledge.db",
            )

            if not isinstance(
                database_path,
                (str, Path),
            ):
                raise ValueError("knowledge.database_path must be a string or path.")

            return PersistentVectorStore(
                backend=SQLiteBackend(
                    Path(database_path),
                ),
            )

        raise ValueError(f"Unsupported knowledge backend: '{backend}'.")
