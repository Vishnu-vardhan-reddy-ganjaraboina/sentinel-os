from typing import Any, cast

import pytest

from sentinel.application import Application
from sentinel.capabilities.capability import BaseCapability
from sentinel.capabilities.constants import CapabilityCategory
from sentinel.capabilities.manager import CapabilityManager
from sentinel.capabilities.metadata import CapabilityMetadata
from sentinel.knowledge.chunker import FixedSizeChunker
from sentinel.knowledge.document import Document
from sentinel.knowledge.embeddings import DummyEmbeddingProvider
from sentinel.knowledge.indexer import Indexer
from sentinel.knowledge.knowledge_service import KnowledgeService
from sentinel.knowledge.retriever import Retriever
from sentinel.knowledge.vector_store import InMemoryVectorStore
from sentinel.memory.access import MemoryAccessMode
from sentinel.memory.runtime import MemoryRuntimeService
from sentinel.orchestration.models import OrchestrationRequest
from sentinel.orchestration.runtime import OrchestrationRuntimeService
from sentinel.security.action_policy import (
    ActionPolicy,
    ActionRisk,
    ActionRule,
    ActionType,
    InMemoryActionAuditRecorder,
)
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.exceptions import AuthorizationError
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager


class EchoCapability(BaseCapability):
    """Safe capability used for integration testing."""

    def __init__(self) -> None:
        self.calls = 0
        super().__init__(
            CapabilityMetadata(
                capability_id="system.echo",
                name="System Echo",
                description="Returns the supplied arguments.",
                category=CapabilityCategory.CUSTOM,
            )
        )

    def run(
        self,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self.calls += 1
        return dict(kwargs)


def create_authorized_security() -> tuple[
    SecurityManager,
    SecurityIdentity,
    SecurityCredentials,
]:
    security = SecurityManager()

    security.grant(
        Role.USER,
        [Permission.EXECUTE],
    )

    identity = SecurityIdentity(
        "integration.user",
        "Integration User",
        {Role.USER},
    )
    credentials = SecurityCredentials("integration.user", "test-password")
    security.register_identity(identity, credentials)

    return security, identity, credentials


def create_echo_action_policy(
    security: SecurityManager,
) -> tuple[ActionPolicy, InMemoryActionAuditRecorder]:
    """Create a narrowly scoped policy for the harmless echo capability."""
    audit_recorder = InMemoryActionAuditRecorder()
    policy = ActionPolicy(
        security,
        (
            ActionRule(
                action_type=ActionType.CAPABILITY,
                operation="capability:system.echo",
                risk=ActionRisk.LOW,
                resource_prefix="capability:system.echo@",
                permission=Permission.EXECUTE,
                argument_schema={
                    "type": "object",
                    "properties": {
                        "message": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 64,
                        },
                    },
                    "required": ["message"],
                    "additionalProperties": False,
                },
            ),
        ),
        audit_recorder=audit_recorder,
    )
    return policy, audit_recorder


def test_application_orchestration_capability_workflow() -> None:
    security, identity, credentials = create_authorized_security()
    session = security.create_session(credentials)
    assert session is not None
    action_policy, _audit_recorder = create_echo_action_policy(security)
    capability = EchoCapability()
    capabilities = CapabilityManager(action_policy=action_policy)
    capabilities.register(capability)

    application = Application(
        capabilities=capabilities,
        security=security,
        action_policy=action_policy,
    )

    try:
        kernel = application.start()

        orchestration_service = cast(
            OrchestrationRuntimeService,
            kernel.get("orchestration"),
        )

        request = OrchestrationRequest(
            request_id="integration.echo",
            input="hello",
            context={
                "capability_id": "system.echo",
                "capability_arguments": {
                    "message": "hello",
                },
            },
        )

        result = orchestration_service.execute(request, session=session)

        assert result.success is True
        assert result.request_id == "integration.echo"
        assert isinstance(result.data, dict)

        capability_results = result.data["capability_results"]

        assert len(capability_results) == 1
        assert capability_results[0]["capability_id"] == "system.echo"
        assert capability_results[0]["result"] == {
            "message": "hello",
        }

    finally:
        application.shutdown()


def test_application_orchestration_requires_permission() -> None:
    security = SecurityManager()
    identity = SecurityIdentity(
        "integration.user",
        "Integration User",
        {Role.USER},
    )
    credentials = SecurityCredentials("integration.user", "test-password")
    security.register_identity(identity, credentials)
    session = security.create_session(credentials)
    assert session is not None
    assert security.authorize(identity, Permission.EXECUTE) is False

    action_policy, audit_recorder = create_echo_action_policy(security)
    capability = EchoCapability()
    capabilities = CapabilityManager(action_policy=action_policy)
    capabilities.register(capability)

    application = Application(
        capabilities=capabilities,
        security=security,
        identity=identity,
        action_policy=action_policy,
    )

    try:
        kernel = application.start()

        orchestration_service = cast(
            OrchestrationRuntimeService,
            kernel.get("orchestration"),
        )

        orchestration = orchestration_service.orchestration

        request = OrchestrationRequest(
            request_id="integration.denied",
            input="hello",
            context={
                "capability_id": "system.echo",
                "capability_arguments": {
                    "message": "hello",
                },
            },
        )

        with pytest.raises(AuthorizationError, match="not authorized"):
            orchestration.execute(request, session=session)

        assert capability.calls == 0
        assert len(audit_recorder.events) == 1
        denial = audit_recorder.events[0]
        assert denial.allowed is False
        assert denial.phase == "denied"
        assert denial.detail == "Identity lacks the required permission."

    finally:
        application.shutdown()


def test_application_orchestration_uses_shared_memory() -> None:
    security, identity, credentials = create_authorized_security()
    session = security.create_session(credentials)
    assert session is not None
    action_policy, _audit_recorder = create_echo_action_policy(security)
    capability = EchoCapability()
    capabilities = CapabilityManager(action_policy=action_policy)
    capabilities.register(capability)

    application = Application(
        capabilities=capabilities,
        security=security,
        identity=identity,
        action_policy=action_policy,
    )

    try:
        kernel = application.start()

        orchestration_service = cast(
            OrchestrationRuntimeService,
            kernel.get("orchestration"),
        )

        memory_service = cast(
            MemoryRuntimeService,
            kernel.get("memory"),
        )

        orchestration = orchestration_service.orchestration
        memory = memory_service.memory

        assert orchestration.memory is memory

        request = OrchestrationRequest(
            request_id="integration.memory",
            input="hello",
            context={
                "capability_id": "system.echo",
                "capability_arguments": {
                    "message": "hello",
                },
            },
        )

        result = orchestration.execute(request, session=session)

        assert result.success is True
        assert isinstance(result.data, dict)

        capability_results = result.data["capability_results"]

        assert capability_results[0]["result"] == {
            "message": "hello",
        }

        memory_id = "orchestration:integration.memory"

        assert memory.exists_for_session(session, memory_id) is True

        stored = memory.get_for_session(session, memory_id)

        assert stored.id == memory_id
        assert stored.content == result.to_dict()

    finally:
        application.shutdown()

def test_application_orchestration_uses_shared_knowledge() -> None:
    provider = DummyEmbeddingProvider()
    store = InMemoryVectorStore()

    knowledge = KnowledgeService(
        indexer=Indexer(
            chunker=FixedSizeChunker(),
            embedding_provider=provider,
            vector_store=store,
        ),
        retriever=Retriever(
            embedding_provider=provider,
            vector_store=store,
        ),
    )

    knowledge.add_document(
        Document(
            id="integration.python",
            text="Python powers Sentinel automation.",
        )
    )

    application = Application(
        knowledge=knowledge,
        memory_access_mode=MemoryAccessMode.LOCAL_ONLY,
    )

    try:
        kernel = application.start()

        orchestration_service = cast(
            OrchestrationRuntimeService,
            kernel.get("orchestration"),
        )

        orchestration = orchestration_service.orchestration

        assert orchestration.knowledge is knowledge

        request = OrchestrationRequest(
            request_id="integration.knowledge",
            input="Python",
        )

        result = orchestration.execute(request)

        assert result.success is True
        assert isinstance(result.data, dict)

        context = result.data["context"]

        knowledge_context = context["knowledge"]

        assert len(knowledge_context) == 1
        assert knowledge_context[0]["document_id"] == (
            "integration.python"
        )
        assert knowledge_context[0]["text"] == (
            "Python powers Sentinel automation."
        )

    finally:
        application.shutdown()
