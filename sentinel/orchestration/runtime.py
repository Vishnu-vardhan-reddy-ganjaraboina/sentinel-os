"""
Kernel runtime service for the Orchestration subsystem.
"""

from __future__ import annotations

from threading import RLock

from sentinel.capabilities.manager import CapabilityManager
from sentinel.kernel.service import Service
from sentinel.knowledge.knowledge_service import KnowledgeService
from sentinel.memory.service import MemoryService
from sentinel.orchestration.models import (
    OrchestrationRequest,
    OrchestrationResult,
)
from sentinel.orchestration.service import OrchestrationService
from sentinel.security.action_policy import ActionPolicy
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager


class OrchestrationRuntimeService(Service):
    """
    Kernel-managed runtime wrapper for OrchestrationService.

    The runtime service exposes the Orchestration subsystem API
    directly while retaining Kernel lifecycle management.
    """

    def __init__(
        self,
        orchestration: OrchestrationService | None = None,
        *,
        capabilities: CapabilityManager | None = None,
        security: SecurityManager | None = None,
        identity: SecurityIdentity | None = None,
        memory: MemoryService | None = None,
        knowledge: KnowledgeService | None = None,
        action_policy: ActionPolicy | None = None,
    ) -> None:
        super().__init__(
            "orchestration",
            dependencies=("memory", "knowledge"),
        )

        self._orchestration = (
            orchestration
            if orchestration is not None
            else OrchestrationService(
                capabilities=capabilities,
                security=security,
                identity=identity,
                memory=memory,
                knowledge=knowledge,
                action_policy=action_policy,
            )
        )

        self._initialized = False
        self._lifecycle_lock = RLock()

    @property
    def orchestration(self) -> OrchestrationService:
        """Return the underlying orchestration service."""
        return self._orchestration

    @property
    def capabilities(self) -> CapabilityManager:
        """Return the capability manager."""
        return self._orchestration.capabilities


    @property
    def identity(self) -> SecurityIdentity | None:
        """Return the identity used for authorization."""
        return self._orchestration.identity

    @property
    def memory(self) -> MemoryService:
        """Return the shared Memory service."""
        return self._orchestration.memory

    @property
    def knowledge(self) -> KnowledgeService | None:
        """Return the shared Knowledge service."""
        return self._orchestration.knowledge

    def execute(
        self,
        request: OrchestrationRequest,
        *,
        identity: SecurityIdentity | None = None,
    ) -> OrchestrationResult:
        """
        Execute an orchestration request.

        Lifecycle synchronization protects only the lifecycle state;
        actual request execution remains delegated to the orchestration
        service.
        """
        return self._orchestration.execute(request, identity=identity)

    def can_execute(
        self,
        request: OrchestrationRequest,
    ) -> bool:
        """
        Return whether an orchestration request can be executed.
        """
        return self._orchestration.can_execute(request)

    def initialize(self) -> None:
        """
        Initialize orchestration resources.

        Initialization is idempotent and synchronized.
        """
        with self._lifecycle_lock:
            if self._initialized:
                return

            self._initialized = True

    def shutdown(self) -> None:
        """
        Shut down orchestration resources.

        Shutdown is idempotent and synchronized.
        """
        with self._lifecycle_lock:
            if not self._initialized:
                return

            self._initialized = False

    def health(self) -> dict[str, bool]:
        """
        Return orchestration service health information.
        """
        with self._lifecycle_lock:
            initialized = self._initialized

        return {
            "healthy": initialized,
        }
