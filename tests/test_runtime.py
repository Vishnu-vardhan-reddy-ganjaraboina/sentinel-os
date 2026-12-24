from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from sentinel.automation.secure_runtime import SecureWorkflowRuntimeService
from sentinel.brain.reasoning import ReasoningEvidence, ReasoningProvider
from sentinel.devices.secure_runtime import SecureDeviceRuntimeService
from sentinel.execution.runtime import ExecutionRuntimeService
from sentinel.infrastructure.configuration import Configuration
from sentinel.infrastructure.secure_scheduler import SecureSchedulerRuntimeService
from sentinel.knowledge.embeddings import DummyEmbeddingProvider
from sentinel.knowledge.runtime import KnowledgeRuntimeService
from sentinel.knowledge.vector_store import InMemoryVectorStore
from sentinel.memory.runtime import MemoryRuntimeService
from sentinel.memory.service import MemoryService
from sentinel.orchestration.runtime import OrchestrationRuntimeService
from sentinel.plugins.secure_runtime import SecurePluginRuntimeService
from sentinel.runtime import Runtime, RuntimeComposer
from sentinel.security.action_policy import (
    ActionPolicy,
    ActionRisk,
    ActionRule,
    ActionType,
)
from sentinel.security.approval import SQLiteApprovalService
from sentinel.security.audit import SQLiteActionAuditRecorder
from sentinel.security.constants import Permission
from sentinel.security.service import SecurityService
from sentinel.sync.key_provider import SigningKeyProvider
from sentinel.sync.secure_runtime import SecureSyncRuntimeService


def test_runtime_composer_creates_core_runtime() -> None:
    runtime = RuntimeComposer().compose()

    assert isinstance(runtime, Runtime)
    assert len(runtime) == 8
    assert runtime.isolated_worker is not None
    assert runtime.isolated_worker.action_policy is None

    services = runtime.services

    assert isinstance(
        services[0],
        ExecutionRuntimeService,
    )
    assert isinstance(
        services[1],
        SecureWorkflowRuntimeService,
    )
    assert isinstance(
        services[2],
        SecureSchedulerRuntimeService,
    )
    assert isinstance(
        services[3],
        OrchestrationRuntimeService,
    )
    assert isinstance(
        services[4],
        MemoryRuntimeService,
    )
    assert isinstance(
        services[5],
        KnowledgeRuntimeService,
    )
    assert isinstance(services[6], SecurePluginRuntimeService)
    assert runtime.plugins is services[6]
    assert isinstance(services[7], SecureDeviceRuntimeService)
    assert runtime.devices is services[7]


def test_runtime_declares_orchestration_dependencies() -> None:
    runtime = RuntimeComposer().compose()

    orchestration = runtime.get("orchestration")

    assert orchestration.dependencies == (
        "memory",
        "knowledge",
    )


def test_runtime_shares_memory() -> None:
    runtime = RuntimeComposer().compose()

    orchestration = runtime.get("orchestration")
    memory = runtime.get("memory")

    assert orchestration.orchestration.memory is memory.memory


def test_runtime_shares_knowledge() -> None:
    runtime = RuntimeComposer().compose()

    orchestration = runtime.get("orchestration")
    knowledge = runtime.get("knowledge")

    assert orchestration.orchestration.knowledge is knowledge.knowledge


def test_runtime_preserves_injected_memory_service() -> None:
    memory = MemoryService()

    runtime = RuntimeComposer(memory=memory).compose()

    assert runtime.memory.memory is memory
    assert runtime.orchestration.orchestration.memory is memory


def test_runtime_preserves_injected_vector_store() -> None:
    vector_store = InMemoryVectorStore()

    runtime = RuntimeComposer(
        knowledge_vector_store=vector_store,
    ).compose()

    assert runtime.knowledge.knowledge.retriever.vector_store is vector_store


def test_runtime_get_returns_service() -> None:
    runtime = RuntimeComposer().compose()

    service = runtime.get("memory")

    assert isinstance(service, MemoryRuntimeService)


def test_runtime_get_typed_returns_expected_service() -> None:
    runtime = RuntimeComposer().compose()

    service = runtime.get_typed(
        "knowledge",
        KnowledgeRuntimeService,
    )

    assert isinstance(service, KnowledgeRuntimeService)


def test_runtime_get_missing_service_raises() -> None:
    runtime = RuntimeComposer().compose()

    with pytest.raises(
        KeyError,
        match="Service 'missing' is not registered",
    ):
        runtime.get("missing")


def test_runtime_get_empty_name_raises() -> None:
    runtime = RuntimeComposer().compose()

    with pytest.raises(
        ValueError,
        match="name must not be empty",
    ):
        runtime.get("   ")


def test_runtime_get_rejects_non_string_name() -> None:
    runtime = RuntimeComposer().compose()

    with pytest.raises(TypeError, match="name must be a string"):
        runtime.get(123)  # type: ignore[arg-type]


def test_runtime_get_typed_rejects_wrong_type() -> None:
    runtime = RuntimeComposer().compose()

    with pytest.raises(
        TypeError,
        match="not an instance of",
    ):
        runtime.get_typed(
            "memory",
            KnowledgeRuntimeService,
        )


def test_runtime_get_typed_rejects_invalid_service_type() -> None:
    runtime = RuntimeComposer().compose()

    with pytest.raises(
        TypeError,
        match="service_type must be a type",
    ):
        runtime.get_typed(
            "memory",
            "not-a-type",  # type: ignore[arg-type]
        )


def test_runtime_rejects_duplicate_service_names() -> None:
    execution = ExecutionRuntimeService()

    with pytest.raises(
        ValueError,
        match="service names must be unique",
    ):
        Runtime(
            (
                execution,
                execution,
            )
        )


def test_runtime_exposes_execution_accessor() -> None:
    runtime = RuntimeComposer().compose()

    assert runtime.execution is runtime.get("execution")


def test_runtime_exposes_orchestration_accessor() -> None:
    runtime = RuntimeComposer().compose()

    assert runtime.orchestration is runtime.get("orchestration")


def test_runtime_exposes_memory_accessor() -> None:
    runtime = RuntimeComposer().compose()

    assert runtime.memory is runtime.get("memory")


def test_runtime_exposes_knowledge_accessor() -> None:
    runtime = RuntimeComposer().compose()

    assert runtime.knowledge is runtime.get("knowledge")


def test_runtime_services_are_tuple() -> None:
    runtime = RuntimeComposer().compose()

    assert isinstance(runtime.services, tuple)


def test_runtime_iteration_matches_services() -> None:
    runtime = RuntimeComposer().compose()

    assert tuple(runtime) == runtime.services


def test_runtime_length_matches_services() -> None:
    runtime = RuntimeComposer().compose()

    assert len(runtime) == len(runtime.services)


def test_runtime_rejects_non_tuple_services() -> None:
    with pytest.raises(
        TypeError,
        match="services must be a tuple",
    ):
        Runtime([])  # type: ignore[arg-type]


def test_runtime_rejects_non_service_entries() -> None:
    with pytest.raises(
        TypeError,
        match="only Service instances",
    ):
        Runtime((object(),))  # type: ignore[arg-type]


def test_runtime_uses_dummy_embedding_provider_by_default() -> None:
    runtime = RuntimeComposer().compose()

    indexer = runtime.knowledge.knowledge.indexer
    retriever = runtime.knowledge.knowledge.retriever

    assert isinstance(indexer.embedding_provider, DummyEmbeddingProvider)
    assert indexer.embedding_provider is retriever._embedding_provider


def test_runtime_exposes_reasoning_only_when_explicitly_enabled() -> None:
    runtime = RuntimeComposer().compose()

    assert len(runtime) == 8
    with pytest.raises(KeyError, match="Service 'brain' is not registered"):
        _ = runtime.brain


def test_runtime_wires_configured_model_to_proposal_only_brain_service() -> None:
    class FakeReasoningProvider(ReasoningProvider):
        def generate(
            self,
            question: str,
            evidence: tuple[ReasoningEvidence, ...],
        ) -> dict[str, Any]:
            return {
                "answer": f"Answer to {question}",
                "steps": ["Use supplied evidence."],
                "assumptions": [],
                "requires_confirmation": False,
            }

    configuration = Configuration.from_dict(
        {
            "brain": {
                "reasoning": {
                    "enabled": True,
                    "provider": "openai-compatible",
                    "model": "test-model",
                    "base_url": "http://localhost:8080/v1",
                },
            },
        }
    )

    with patch(
        "sentinel.runtime.OpenAICompatibleReasoningProvider",
        return_value=FakeReasoningProvider(),
    ) as provider_factory:
        runtime = RuntimeComposer(configuration=configuration).compose()

    provider_factory.assert_called_once()
    result = runtime.brain.reason(
        "What happened?",
        memories=["The local event was recorded."],
    )
    assert result.answer == "Answer to What happened?"
    assert result.steps == ("Use supplied evidence.",)
    assert result.evidence[0].source == "memory"
    assert result.evidence[0].content == "The local event was recorded."
    assert not hasattr(result, "capability_id")


def test_runtime_rejects_enabled_reasoning_without_model() -> None:
    configuration = Configuration.from_dict({"brain": {"reasoning": {"enabled": True}}})

    with pytest.raises(ValueError, match="model is required"):
        RuntimeComposer(configuration=configuration).compose()


def test_runtime_selects_sentence_transformer_provider() -> None:
    configuration = Configuration.from_dict(
        {
            "knowledge": {
                "embedding": {
                    "provider": "sentence-transformers",
                    "model": "test-model",
                    "device": "cpu",
                    "batch_size": 16,
                },
            },
        }
    )

    with patch(
        "sentinel.runtime.SentenceTransformerEmbeddingProvider"
    ) as provider_factory:
        provider = provider_factory.return_value

        runtime = RuntimeComposer(configuration=configuration).compose()

    provider_factory.assert_called_once_with(
        model_name="test-model",
        device="cpu",
        batch_size=16,
    )
    indexer = runtime.knowledge.knowledge.indexer
    retriever = runtime.knowledge.knowledge.retriever

    assert indexer.embedding_provider is provider
    assert indexer.embedding_provider is retriever._embedding_provider


def test_runtime_preserves_injected_knowledge_without_loading_model() -> None:
    runtime_without_injection = RuntimeComposer().compose()
    knowledge = runtime_without_injection.knowledge.knowledge

    configuration = Configuration.from_dict(
        {
            "knowledge": {
                "embedding": {
                    "provider": "sentence-transformers",
                },
            },
        }
    )

    with patch(
        "sentinel.runtime.SentenceTransformerEmbeddingProvider"
    ) as provider_factory:
        runtime = RuntimeComposer(
            knowledge=knowledge,
            configuration=configuration,
        ).compose()

    provider_factory.assert_not_called()
    assert runtime.knowledge.knowledge is knowledge


def _sync_runtime_test_configuration(database: Path | None = None) -> Configuration:
    return Configuration.from_dict(
        {
            "sync": {"enabled": True, "device_id": "device-local"},
            "storage": {
            "backend": "sqlite",
            "database": str(database) if database is not None else "data/sync.db",
        },
            "control_plane": {
                "tls": {
                    "enabled": True,
                    "certfile": "certs/server.pem",
                    "keyfile": "certs/server-key.pem",
                },
                "authentication": {"enabled": True},
            },
        }
    )


def _sync_runtime_test_policy(
    tmp_path: Path,
    security: SecurityService,
    *,
    approval_enabled: bool = True,
    invalid_operation: str | None = None,
    include_apply_rule: bool = True,
    include_create_message_rule: bool = True,
) -> ActionPolicy:
    database = tmp_path / "sync-runtime-security.sqlite3"
    audit = SQLiteActionAuditRecorder(database)
    approval = (
        SQLiteApprovalService(database, security.security_manager, audit)
        if approval_enabled
        else None
    )
    operations = ("sync:trust_peer@1", "sync:untrust_peer@1")
    rules = tuple(
        ActionRule(
            action_type=ActionType.DEVICE,
            operation=operation,
            risk=ActionRisk.HIGH,
            permission=Permission.CONFIGURE,
            resource_prefix=(
                "wrong-prefix:"
                if operation == invalid_operation
                else "sync-peer:"
            ),
        )
        for operation in operations
    ) + (
        (
            ActionRule(
                action_type=ActionType.DEVICE,
                operation="sync:apply_message@1",
                risk=ActionRisk.MEDIUM,
                permission=Permission.EXECUTE,
                resource_prefix="sync-peer:",
            ),
        )
        if include_apply_rule
        else ()
    ) + (
        (
            ActionRule(
                action_type=ActionType.DEVICE,
                operation="sync:create_message@1",
                risk=ActionRisk.MEDIUM,
                permission=Permission.EXECUTE,
                resource_prefix="sync-peer:",
            ),
        )
        if include_create_message_rule
        else ()
    )
    return ActionPolicy(
        security.security_manager,
        rules,
        audit_recorder=audit,
        approval_verifier=approval,
    )


def test_sync_is_opt_in_and_missing_accessor_fails_closed() -> None:
    runtime = RuntimeComposer().compose()

    with pytest.raises(KeyError, match="Service 'sync' is not registered"):
        _ = runtime.sync


def test_sync_enabled_composes_after_sqlite_storage(tmp_path: Path) -> None:
    security = SecurityService()
    policy = _sync_runtime_test_policy(tmp_path, security)
    configuration = _sync_runtime_test_configuration()

    runtime = RuntimeComposer(
        security_service=security,
        action_policy=policy,
        configuration=configuration,
    ).compose()

    assert isinstance(runtime.sync, SecureSyncRuntimeService)
    assert runtime.services[-1] is runtime.sync
    assert runtime.services[-1].name == "sync"
    assert runtime.services[-2].name == "storage"
    assert runtime.sync.dependencies == ("storage",)
    assert len(runtime) == 10


def test_sync_enabled_rejects_missing_shared_security(tmp_path: Path) -> None:
    configuration = _sync_runtime_test_configuration()

    with pytest.raises(ValueError, match="shared security services"):
        RuntimeComposer(configuration=configuration).compose()


def test_sync_enabled_rejects_missing_approval_provider(tmp_path: Path) -> None:
    security = SecurityService()
    policy = _sync_runtime_test_policy(
        tmp_path,
        security,
        approval_enabled=False,
    )

    with pytest.raises(ValueError, match="approval provider"):
        RuntimeComposer(
            security_service=security,
            action_policy=policy,
            configuration=_sync_runtime_test_configuration(),
        ).compose()


def test_sync_enabled_rejects_incorrect_peer_rule_scope(tmp_path: Path) -> None:
    security = SecurityService()
    policy = _sync_runtime_test_policy(
        tmp_path,
        security,
        invalid_operation="sync:untrust_peer@1",
    )

    with pytest.raises(ValueError, match="sync:untrust_peer@1"):
        RuntimeComposer(
            security_service=security,
            action_policy=policy,
            configuration=_sync_runtime_test_configuration(),
        ).compose()


def test_sync_enabled_rejects_missing_apply_message_rule(
    tmp_path: Path,
) -> None:
    security = SecurityService()
    policy = _sync_runtime_test_policy(
        tmp_path,
        security,
        include_apply_rule=False,
    )

    with pytest.raises(ValueError, match="sync:apply_message@1"):
        RuntimeComposer(
            security_service=security,
            action_policy=policy,
            configuration=_sync_runtime_test_configuration(),
        ).compose()


def test_sync_enabled_rejects_missing_create_message_rule(
    tmp_path: Path,
) -> None:
    security = SecurityService()
    policy = _sync_runtime_test_policy(
        tmp_path,
        security,
        include_create_message_rule=False,
    )

    with pytest.raises(ValueError, match="sync:create_message@1"):
        RuntimeComposer(
            security_service=security,
            action_policy=policy,
            configuration=_sync_runtime_test_configuration(),
        ).compose()

class _RuntimeMemoryCredentialStore:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.values.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.values[(service, username)] = password


def _make_runtime_signing_provider() -> SigningKeyProvider:
    provider = SigningKeyProvider(
        _RuntimeMemoryCredentialStore(), device_id="device-local"
    )
    provider.create_identity()
    return provider


def test_sync_service_follows_application_lifecycle_and_restarts(
    tmp_path: Path,
) -> None:
    from sentinel.application import Application

    security = SecurityService()
    policy = _sync_runtime_test_policy(tmp_path, security)
    configuration = _sync_runtime_test_configuration(
        tmp_path / "application-sync.sqlite3"
    )
    signing_provider = _make_runtime_signing_provider()
    application = Application(
        security_service=security,
        action_policy=policy,
        signing_key_provider=signing_provider,
        configuration=configuration,
    )
    sync = application.sync
    assert sync._signing_key_provider is signing_provider

    first_kernel = application.start()
    try:
        assert first_kernel.running("storage") is True
        assert first_kernel.running("sync") is True
        assert sync.health()["healthy"] is True
        assert sync.health()["authenticated"] is True
    finally:
        application.shutdown()

    assert first_kernel.running("sync") is False
    assert first_kernel.running("storage") is False
    assert sync.health()["healthy"] is False

    second_kernel = application.start()
    try:
        assert second_kernel.get("sync") is sync
        assert second_kernel.running("storage") is True
        assert second_kernel.running("sync") is True
        assert sync.health()["healthy"] is True
    finally:
        application.shutdown()


def test_runtime_defaults_to_secure_memory_and_requires_session() -> None:
    from sentinel.memory.access import MemoryAccessMode
    from sentinel.orchestration.models import OrchestrationRequest
    from sentinel.security.exceptions import AuthorizationError

    runtime = RuntimeComposer().compose()

    assert runtime.memory.memory.access_mode is MemoryAccessMode.SECURE
    with pytest.raises(PermissionError, match="Unscoped system-memory"):
        runtime.memory.create("system-note", "private")
    with pytest.raises(AuthorizationError, match="active authenticated session"):
        runtime.orchestration.execute(
            OrchestrationRequest(request_id="secure-no-session", input="hello")
        )



def test_secure_runtime_rejects_unregistered_identity_with_approval() -> None:
    from sentinel.orchestration.models import OrchestrationRequest
    from sentinel.security.action_policy import ActionApproval
    from sentinel.security.constants import Role
    from sentinel.security.exceptions import AuthorizationError
    from sentinel.security.identity import SecurityIdentity

    runtime = RuntimeComposer().compose()
    unregistered = SecurityIdentity("forged-owner", "Forged Owner", {Role.USER})
    request = OrchestrationRequest(
        request_id="secure-forged-identity",
        input="run capability",
        context={"capability_id": "system.echo"},
        action_approval=ActionApproval("untrusted-approval-reference"),
    )

    with pytest.raises(AuthorizationError, match="active authenticated session"):
        runtime.orchestration.execute(request, identity=unregistered)

def test_runtime_secure_memory_uses_validated_session() -> None:
    from sentinel.memory.access import MemoryAccessMode
    from sentinel.security.constants import Role
    from sentinel.security.credentials import SecurityCredentials
    from sentinel.security.identity import SecurityIdentity
    from sentinel.security.manager import SecurityManager

    security = SecurityManager()
    credentials = SecurityCredentials("runtime-user", "runtime-secret")
    identity = SecurityIdentity("runtime-user", "Runtime User", {Role.USER})
    security.register_identity(identity, credentials)
    session = security.create_session(credentials)
    assert session is not None

    runtime = RuntimeComposer(security=security).compose()
    assert runtime.memory.memory.access_mode is MemoryAccessMode.SECURE

    created = runtime.memory.create_for_session(
        session, "private-note", {"value": "private"}
    )
    assert created.owner_id == "runtime-user"
    assert runtime.memory.get_for_session(session, "private-note").content == {
        "value": "private"
    }

    from sentinel.orchestration.models import OrchestrationRequest

    result = runtime.orchestration.execute(
        OrchestrationRequest(
            request_id="secure-session-request",
            input="hello",
        ),
        session=session,
    )
    assert result.success is True
    assert runtime.memory.get_for_session(
        session, "orchestration:secure-session-request"
    ).content["success"] is True


def test_runtime_local_only_mode_is_explicit_opt_in() -> None:
    from sentinel.memory.access import MemoryAccessMode

    runtime = RuntimeComposer(
        memory_access_mode=MemoryAccessMode.LOCAL_ONLY,
    ).compose()

    assert runtime.memory.memory.access_mode is MemoryAccessMode.LOCAL_ONLY
    runtime.memory.create("local-note", "local-only")
    assert runtime.memory.get("local-note").content == "local-only"
