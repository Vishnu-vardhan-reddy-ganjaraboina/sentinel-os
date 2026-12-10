"""
Application lifecycle for Sentinel OS.
"""

from __future__ import annotations

from collections.abc import Mapping
from threading import RLock
from typing import TYPE_CHECKING, Any, TypeVar

from sentinel.automation.secure_runtime import SecureWorkflowRuntimeService
from sentinel.brain.runtime import BrainRuntimeService
from sentinel.capabilities.manager import CapabilityManager
from sentinel.devices.secure_runtime import SecureDeviceRuntimeService
from sentinel.execution.isolated_worker import IsolatedWorker
from sentinel.execution.runtime import ExecutionRuntimeService
from sentinel.execution.task_invocation import TaskOperation
from sentinel.infrastructure.configuration import Configuration
from sentinel.infrastructure.secure_scheduler import SecureSchedulerRuntimeService
from sentinel.kernel.bootstrap import Bootstrap
from sentinel.kernel.kernel import Kernel
from sentinel.kernel.service import Service
from sentinel.kernel.service_state import ServiceState
from sentinel.knowledge.knowledge_service import KnowledgeService
from sentinel.knowledge.runtime import KnowledgeRuntimeService
from sentinel.knowledge.vector_store import VectorStore
from sentinel.memory.access import MemoryAccessMode
from sentinel.memory.runtime import MemoryRuntimeService
from sentinel.memory.service import MemoryService
from sentinel.orchestration.runtime import OrchestrationRuntimeService
from sentinel.plugins.secure_runtime import SecurePluginRuntimeService
from sentinel.runtime import (
    AuthenticatedIdentityResolver,
    Runtime,
    RuntimeComposer,
)
from sentinel.security.action_policy import (
    ActionAuditRecorder,
    ActionPolicy,
    ApprovalVerifier,
)
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager
from sentinel.security.service import SecurityService
from sentinel.sync.key_provider import SigningKeyProvider
from sentinel.sync.secure_runtime import SecureSyncRuntimeService

if TYPE_CHECKING:
    from sentinel.platform import Platform


TService = TypeVar("TService", bound=Service)


class ApplicationKernelView:
    """Read-only Kernel inspection surface returned to application callers."""

    __slots__ = ("__kernel",)

    def __init__(self, kernel: Kernel) -> None:
        self.__kernel = kernel

    def get(self, name: str) -> Service:
        return self.__kernel.get(name)

    def get_typed(self, name: str, service_type: type[TService]) -> TService:
        return self.__kernel.get_typed(name, service_type)

    def state(self, name: str) -> ServiceState:
        return self.__kernel.state(name)

    def running(self, name: str) -> bool:
        return self.__kernel.running(name)

    def services(self) -> tuple[Service, ...]:
        return self.__kernel.services()

    def health(self) -> Mapping[str, Any]:
        return self.__kernel.health()


class ApplicationBootstrapView:
    """Bootstrap metadata without Kernel creation or shutdown controls."""

    __slots__ = ("__bootstrap",)

    def __init__(self, bootstrap: Bootstrap) -> None:
        self.__bootstrap = bootstrap

    @property
    def services(self) -> tuple[Service, ...]:
        return self.__bootstrap.services


class Application:
    """
    Top-level Sentinel OS application.

    The application owns the process-level lifecycle while
    Bootstrap owns Kernel creation and shutdown.

    Runtime owns the composed runtime service graph.

    Dependencies can be explicitly injected for tests and advanced
    deployments. Configuration can also be supplied to construct
    production infrastructure automatically.
    """

    def __init__(
        self,
        bootstrap: Bootstrap | None = None,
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
        self._runtime: Runtime | None = None
        self._kernel_view: ApplicationKernelView | None = None

        if bootstrap is not None:
            self._bootstrap = bootstrap
        else:
            if configuration is not None:
                configuration.validate()

            self._runtime = RuntimeComposer(
                capabilities=capabilities,
                security=security,
                security_service=security_service,
                identity=identity,
                action_policy=action_policy,
                signing_key_provider=signing_key_provider,
                approval_verifier=approval_verifier,
                isolated_worker=isolated_worker,
                task_operations=task_operations,
                memory=memory,
                memory_access_mode=memory_access_mode,
                knowledge=knowledge,
                knowledge_vector_store=knowledge_vector_store,
                configuration=configuration,
                max_active_tasks=max_active_tasks,
            ).compose()

            self._bootstrap = Bootstrap(
                services=self._runtime.services,
            )

        from sentinel.platform import Platform

        self._platform = Platform()
        self._running = False
        self._lock = RLock()

    @property
    def platform(self) -> Platform:
        """Return the application platform coordinator."""
        return self._platform

    @property
    def bootstrap(self) -> ApplicationBootstrapView:
        """Return bootstrap metadata without lifecycle controls."""
        return ApplicationBootstrapView(self._bootstrap)

    @property
    def runtime(self) -> Runtime:
        """
        Return the composed runtime.

        Raises:
            RuntimeError:
                If the application uses an externally supplied
                Bootstrap and therefore has no composed Runtime.
        """
        if self._runtime is None:
            raise RuntimeError(
                "Runtime is not available for an externally supplied bootstrap."
            )

        return self._runtime

    @property
    def kernel(self) -> ApplicationKernelView:
        """
        Return read-only inspection of the running Kernel.

        Raises:
            RuntimeError:
                If the application has not been started.
        """
        if self._kernel_view is None:
            self._kernel_view = ApplicationKernelView(self._bootstrap.kernel)
        return self._kernel_view

    @property
    def running(self) -> bool:
        """Return whether the application is running."""
        with self._lock:
            return self._running

    @property
    def execution(self) -> ExecutionRuntimeService:
        """
        Return the application's Execution runtime service.

        Raises:
            RuntimeError:
                If no composed Runtime is available.
        """
        return self.runtime.execution

    @property
    def workflows(self) -> SecureWorkflowRuntimeService:
        """Return the secured declarative workflow service."""
        return self.runtime.workflows

    @property
    def scheduler(self) -> SecureSchedulerRuntimeService:
        """Return the owner-bound persistent workflow scheduler."""
        return self.runtime.scheduler

    @property
    def plugins(self) -> SecurePluginRuntimeService:
        """Return the authenticated, isolated plugin runtime service."""
        return self.runtime.plugins

    @property
    def devices(self) -> SecureDeviceRuntimeService:
        """Return the authenticated, metadata-only device service."""
        return self.runtime.devices

    @property
    def sync(self) -> SecureSyncRuntimeService:
        """Return the opt-in, authenticated sync service."""
        return self.runtime.sync

    @property
    def brain(self) -> BrainRuntimeService:
        """Return the application's proposal-only reasoning service."""
        return self.runtime.brain

    @property
    def security_service(self) -> SecurityService | None:
        """Return the composed identity and permission service, when configured."""
        return self.runtime.security_service

    @property
    def identity_resolver(self) -> AuthenticatedIdentityResolver | None:
        """Return the session-backed resolver for authenticated callers."""
        return self.runtime.identity_resolver

    @property
    def action_policy(self) -> ActionPolicy | None:
        """Return the ActionPolicy shared by execution services."""
        return self.runtime.action_policy

    @property
    def approval_verifier(self) -> ApprovalVerifier | None:
        """Return the trusted approval provider used by ActionPolicy."""
        return self.runtime.approval_verifier

    @property
    def audit_recorder(self) -> ActionAuditRecorder | None:
        """Return the shared action-audit recorder, if policy is configured."""
        return self.runtime.audit_recorder

    @property
    def orchestration(self) -> OrchestrationRuntimeService:
        """
        Return the application's Orchestration runtime service.

        Raises:
            RuntimeError:
                If no composed Runtime is available.
        """
        return self.runtime.orchestration

    @property
    def memory(self) -> MemoryRuntimeService:
        """
        Return the application's Memory runtime service.

        Raises:
            RuntimeError:
                If no composed Runtime is available.
        """
        return self.runtime.memory

    @property
    def knowledge_runtime(self) -> KnowledgeRuntimeService:
        """
        Return the application's Knowledge runtime service.

        Raises:
            RuntimeError:
                If no composed Runtime is available.
        """
        return self.runtime.knowledge

    def start(self) -> ApplicationKernelView:
        """
        Start Sentinel OS.

        Returns:
            ApplicationKernelView:
                A read-only view of the running Kernel.

        Raises:
            RuntimeError:
                If the application is already running.
        """
        with self._lock:
            if self._running:
                raise RuntimeError("Sentinel application is already running.")

        self._bootstrap.start()

        with self._lock:
            self._running = True

        return self.kernel

    def _create_kernel_for_composition(self) -> Kernel:
        """Internal system-composition hook for trusted infrastructure setup."""
        return self._bootstrap.create_kernel()

    def shutdown(self) -> None:
        """
        Shut down Sentinel OS.

        Raises:
            RuntimeError:
                If the application is not running.
        """
        with self._lock:
            if not self._running and self._bootstrap._kernel is None:
                raise RuntimeError("Sentinel application is not running.")

        self._bootstrap.shutdown()

        with self._lock:
            self._running = False
            self._kernel_view = None

    def __enter__(self) -> Application:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object | None,
    ) -> None:
        self.shutdown()

    @property
    def knowledge(self) -> KnowledgeService:
        """
        Return the application's Knowledge service.

        Raises:
            RuntimeError:
                If no composed Runtime is available.
            TypeError:
                If the runtime Knowledge service has an
                unexpected type.
        """
        return self.knowledge_runtime.knowledge

    @property
    def health(self) -> Mapping[str, Any]:
        """
        Return application-wide health information.

        Raises:
            RuntimeError:
                If the application has not been started.
        """
        if not self.running:
            raise RuntimeError("Sentinel application is not running.")

        return self.kernel.health()
