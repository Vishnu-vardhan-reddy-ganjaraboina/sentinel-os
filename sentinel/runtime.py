"""
Runtime composition for Sentinel OS.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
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
from sentinel.plugins.secure_runtime import SecurePluginRuntimeService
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
        shared_memory = (
            self._memory
            if self._memory is not None
            else MemoryService(access_mode=self._memory_access_mode)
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
        workflow_runtime = SecureWorkflowRuntimeService(
            execution_runtime,
            self._security_service,
            self._action_policy,
            resolver,
            database,
        )
        scheduler_runtime = SecureSchedulerRuntimeService(
            workflow_runtime,
            self._security_service,
            self._action_policy,
            database,
        )
        services: tuple[Service, ...] = (
            execution_runtime,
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

        plugin_runtime = SecurePluginRuntimeService(
            worker,
            self._security_service,
            self._action_policy,
            resolver,
        )
        device_runtime = SecureDeviceRuntimeService(
            self._security_service,
            self._action_policy,
            resolver,
        )
        services = (*services, plugin_runtime, device_runtime)

        reasoning_provider = self._create_reasoning_provider(
            self._configuration,
        )
        if reasoning_provider is not None:
            services = (
                *services,
                BrainRuntimeService(reasoning_provider),
            )

        if self._configuration is not None and self._configuration.exists("storage"):
            backend = self._configuration.get("storage.backend", "memory")
            database = self._configuration.get(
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
        return IsolatedWorker(
            allowed_modules=set(allowed_modules),
            limits=limits,
            cwd=cwd_value,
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
            database_path = configuration.get(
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
