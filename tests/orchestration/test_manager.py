from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock

import pytest

from sentinel.brain.constants import PlanStatus
from sentinel.brain.intent import Intent
from sentinel.brain.manager import BrainManager
from sentinel.capabilities.capability import BaseCapability
from sentinel.capabilities.constants import CapabilityCategory
from sentinel.capabilities.manager import CapabilityManager
from sentinel.capabilities.metadata import CapabilityMetadata
from sentinel.orchestration.exceptions import (
    OrchestrationExecutionError,
    OrchestrationValidationError,
)
from sentinel.orchestration.manager import OrchestrationManager
from sentinel.orchestration.models import OrchestrationRequest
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
    """Safe test capability for orchestration integration."""

    def __init__(self) -> None:
        super().__init__(
            CapabilityMetadata(
                capability_id="system.echo",
                name="System Echo",
                description="Returns the supplied message.",
                category=CapabilityCategory.CUSTOM,
            )
        )

    def run(
        self,
        **kwargs: object,
    ) -> dict[str, object]:
        return dict(kwargs)


def create_authorized_security() -> tuple[
    SecurityManager,
    SecurityIdentity,
]:
    """Create security configuration allowing capability execution."""
    security = SecurityManager()

    security.grant(
        Role.USER,
        [Permission.EXECUTE],
    )

    identity = SecurityIdentity(
        "user.1",
        "Test User",
        {Role.USER},
    )
    security.register_identity(
        identity,
        SecurityCredentials("user.1", "test-password"),
    )

    return security, identity


def create_action_policy(security: SecurityManager) -> ActionPolicy:
    return ActionPolicy(
        security,
        (
            ActionRule(
                ActionType.CAPABILITY,
                "capability:system.echo",
                risk=ActionRisk.LOW,
                resource_prefix="capability:system.echo@",
            ),
        ),
        audit_recorder=InMemoryActionAuditRecorder(),
    )


def test_handler_property() -> None:
    def handler(request: OrchestrationRequest) -> str:
        return str(request.input)

    manager = OrchestrationManager(handler)

    assert manager.handler is handler


def test_brain_property() -> None:
    brain = BrainManager()

    manager = OrchestrationManager(brain=brain)

    assert manager.brain is brain


def test_execute_with_handler() -> None:
    def handler(request: OrchestrationRequest) -> dict[str, object]:
        return {
            "input": request.input,
            "context": request.context,
        }

    manager = OrchestrationManager(handler)

    request = OrchestrationRequest(
        request_id="req.1",
        input="hello",
        context={"user": "Sentinel"},
    )

    result = manager.execute(request)

    assert result.request_id == "req.1"
    assert result.success is True
    assert result.data == {
        "input": "hello",
        "context": {"user": "Sentinel"},
    }
    assert result.error is None


def test_execute_with_brain() -> None:
    manager = OrchestrationManager()

    request = OrchestrationRequest(
        request_id="req.1",
        input="hello",
        context={"user": "Sentinel"},
    )

    result = manager.execute(request)

    assert result.request_id == "req.1"
    assert result.success is True

    assert isinstance(result.data, dict)
    assert result.data["request"] == "hello"
    assert result.data["success"] is True

    plan = result.data["plan"]

    assert plan["context_id"] == "req.1"
    assert plan["status"] == PlanStatus.COMPLETED



def test_execute_rejects_invalid_brain_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = OrchestrationManager()

    def invalid_execute(
        *,
        request: str,
        context: object,
    ) -> None:
        return None

    monkeypatch.setattr(
        manager.brain,
        "execute",
        invalid_execute,
    )

    request = OrchestrationRequest(
        request_id="req.invalid-brain-result",
        input="hello",
    )

    with pytest.raises(
        OrchestrationExecutionError,
        match="Brain returned an invalid execution result.",
    ):
        manager.execute(request)


def test_brain_receives_request_context() -> None:
    manager = OrchestrationManager()

    request = OrchestrationRequest(
        request_id="req.1",
        input="hello",
        context={
            "user": "Sentinel",
            "source": "integration",
        },
    )

    result = manager.execute(request)

    assert isinstance(result.data, dict)

    context = result.data["context"]

    assert context["id"] == "req.1"
    assert context["data"]["user"] == "Sentinel"
    assert context["data"]["source"] == "integration"


def test_execute_invalid_request_raises() -> None:
    manager = OrchestrationManager()

    request = OrchestrationRequest(
        request_id="   ",
        input="hello",
    )

    with pytest.raises(OrchestrationValidationError):
        manager.execute(request)


def test_can_execute() -> None:
    manager = OrchestrationManager()

    request = OrchestrationRequest(
        request_id="req.1",
        input="hello",
    )

    assert manager.can_execute(request) is True


def test_can_execute_invalid_request() -> None:
    manager = OrchestrationManager()

    request = OrchestrationRequest(
        request_id="",
        input="hello",
    )

    assert manager.can_execute(request) is False


def test_execute_handler_failure() -> None:
    def handler(request: OrchestrationRequest) -> str:
        raise RuntimeError("boom")

    manager = OrchestrationManager(handler)

    request = OrchestrationRequest(
        request_id="req.1",
        input="hello",
    )

    with pytest.raises(OrchestrationExecutionError):
        manager.execute(request)


def test_execute_capability_plan() -> None:
    capabilities = CapabilityManager()
    capabilities.register(EchoCapability())

    security, identity = create_authorized_security()

    manager = OrchestrationManager(
        capabilities=capabilities,
        security=security,
        identity=identity,
        action_policy=create_action_policy(security),
    )

    request = OrchestrationRequest(
        request_id="req.echo",
        input="hello",
        context={
            "capability_id": "system.echo",
            "capability_arguments": {
                "message": "hello",
            },
        },
    )

    result = manager.execute(request)

    assert result.success is True
    assert isinstance(result.data, dict)

    capability_results = result.data["capability_results"]

    assert len(capability_results) == 1

    execution = capability_results[0]

    assert execution["capability_id"] == "system.echo"
    assert execution["result"] == {
        "message": "hello",
    }


def test_execute_unknown_capability_fails() -> None:
    security, identity = create_authorized_security()

    manager = OrchestrationManager(
        security=security,
        identity=identity,
    )

    request = OrchestrationRequest(
        request_id="req.unknown",
        input="hello",
        context={
            "capability_id": "does.not.exist",
        },
    )

    with pytest.raises(OrchestrationExecutionError):
        manager.execute(request)


def test_execute_capability_with_permission() -> None:
    capabilities = CapabilityManager()
    capabilities.register(EchoCapability())

    security, identity = create_authorized_security()

    manager = OrchestrationManager(
        capabilities=capabilities,
        security=security,
        identity=identity,
        action_policy=create_action_policy(security),
    )

    request = OrchestrationRequest(
        request_id="req.authorized",
        input="hello",
        context={
            "capability_id": "system.echo",
            "capability_arguments": {
                "message": "hello",
            },
        },
    )

    result = manager.execute(request)

    assert result.success is True
    assert isinstance(result.data, dict)

    assert result.data["capability_results"][0]["result"] == {
        "message": "hello",
    }


def test_execute_capability_without_permission() -> None:
    capabilities = CapabilityManager()
    capabilities.register(EchoCapability())

    security = SecurityManager()

    identity = SecurityIdentity(
        "user.1",
        "Test User",
        {Role.USER},
    )

    manager = OrchestrationManager(
        capabilities=capabilities,
        security=security,
        identity=identity,
        action_policy=create_action_policy(security),
    )

    request = OrchestrationRequest(
        request_id="req.denied",
        input="hello",
        context={
            "capability_id": "system.echo",
            "capability_arguments": {
                "message": "hello",
            },
        },
    )

    with pytest.raises(AuthorizationError):
        manager.execute(request)


def test_execute_capability_without_identity() -> None:
    capabilities = CapabilityManager()
    capabilities.register(EchoCapability())

    manager = OrchestrationManager(
        capabilities=capabilities,
    )

    request = OrchestrationRequest(
        request_id="req.no-identity",
        input="hello",
        context={
            "capability_id": "system.echo",
        },
    )

    with pytest.raises(AuthorizationError):
        manager.execute(request)

def test_successful_execution_is_stored_in_memory() -> None:
    capabilities = CapabilityManager()
    capabilities.register(EchoCapability())

    security, identity = create_authorized_security()

    manager = OrchestrationManager(
        capabilities=capabilities,
        security=security,
        identity=identity,
        action_policy=create_action_policy(security),
    )

    request = OrchestrationRequest(
        request_id="req.memory",
        input="hello",
        context={
            "capability_id": "system.echo",
            "capability_arguments": {
                "message": "hello",
            },
        },
    )

    result = manager.execute(request)

    memory_id = "orchestration:req.memory"

    assert manager.memory.exists(memory_id) is True

    memory = manager.memory.get(memory_id)

    assert memory.content == result.to_dict()

def test_failed_execution_is_not_stored_in_memory() -> None:
    capabilities = CapabilityManager()
    capabilities.register(EchoCapability())

    security = SecurityManager()

    identity = SecurityIdentity(
        "user.1",
        "Test User",
        {Role.USER},
    )

    manager = OrchestrationManager(
        capabilities=capabilities,
        security=security,
        identity=identity,
        action_policy=create_action_policy(security),
    )

    request = OrchestrationRequest(
        request_id="req.memory.denied",
        input="hello",
        context={
            "capability_id": "system.echo",
            "capability_arguments": {
                "message": "hello",
            },
        },
    )

    with pytest.raises(AuthorizationError):
        manager.execute(request)

    memory_id = "orchestration:req.memory.denied"

    assert manager.memory.exists(memory_id) is False

def test_memory_is_available_to_brain_context() -> None:
    capabilities = CapabilityManager()
    capabilities.register(EchoCapability())

    security, identity = create_authorized_security()

    manager = OrchestrationManager(
        capabilities=capabilities,
        security=security,
        identity=identity,
        action_policy=create_action_policy(security),
    )

    manager.memory.create(
        memory_id="memory.python",
        content="User prefers Python development.",
    )

    request = OrchestrationRequest(
        request_id="req.memory.context",
        input="Python",
    )

    result = manager.execute(request)

    assert result.success is True
    assert isinstance(result.data, dict)

    context = result.data["context"]

    memories = context["memories"]

    assert len(memories) == 1
    assert memories[0]["id"] == "memory.python"
    assert memories[0]["content"] == (
        "User prefers Python development."
    )


def test_brain_context_contains_empty_memories_when_no_match() -> None:
    manager = OrchestrationManager()

    request = OrchestrationRequest(
        request_id="req.no.memory",
        input="something-that-does-not-exist",
    )

    result = manager.execute(request)

    assert result.success is True
    assert isinstance(result.data, dict)

    context = result.data["context"]

    assert context["memories"] == []

def test_knowledge_is_available_to_brain_context() -> None:
    from sentinel.knowledge.chunker import FixedSizeChunker
    from sentinel.knowledge.document import Document
    from sentinel.knowledge.embeddings import DummyEmbeddingProvider
    from sentinel.knowledge.indexer import Indexer
    from sentinel.knowledge.knowledge_service import KnowledgeService
    from sentinel.knowledge.retriever import Retriever
    from sentinel.knowledge.vector_store import InMemoryVectorStore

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
            id="knowledge.python",
            text="Python is used for Sentinel development.",
        )
    )

    manager = OrchestrationManager(
        knowledge=knowledge,
    )

    request = OrchestrationRequest(
        request_id="req.knowledge.context",
        input="Python",
    )

    result = manager.execute(request)

    assert result.success is True
    assert isinstance(result.data, dict)

    context = result.data["context"]

    knowledge_context = context["knowledge"]

    assert len(knowledge_context) == 1
    assert knowledge_context[0]["id"] == "knowledge.python:0"
    assert knowledge_context[0]["document_id"] == "knowledge.python"
    assert knowledge_context[0]["text"] == (
        "Python is used for Sentinel development."
    )

    from sentinel.knowledge.chunker import FixedSizeChunker
    from sentinel.knowledge.document import Document
    from sentinel.knowledge.embeddings import DummyEmbeddingProvider
    from sentinel.knowledge.indexer import Indexer
    from sentinel.knowledge.knowledge_service import KnowledgeService
    from sentinel.knowledge.retriever import Retriever
    from sentinel.knowledge.vector_store import InMemoryVectorStore

    provider = DummyEmbeddingProvider()
    store = InMemoryVectorStore()

    indexer = Indexer(
        chunker=FixedSizeChunker(),
        embedding_provider=provider,
        vector_store=store,
    )

    retriever = Retriever(
        embedding_provider=provider,
        vector_store=store,
    )

    knowledge = KnowledgeService(
        indexer=indexer,
        retriever=retriever,
    )

    knowledge.add_document(
        Document(
            id="knowledge.python",
            text="Python is used for Sentinel development.",
        )
    )

    manager = OrchestrationManager(
        knowledge=knowledge,
    )

    request = OrchestrationRequest(
        request_id="req.knowledge.context",
        input="Python",
    )

    result = manager.execute(request)

    assert result.success is True
    assert isinstance(result.data, dict)

    context = result.data["context"]

    knowledge_context = context["knowledge"]

    assert len(knowledge_context) == 1

    chunk = knowledge_context[0]

    assert chunk["id"] == "knowledge.python:0"
    assert chunk["document_id"] == "knowledge.python"
    assert chunk["text"] == (
        "Python is used for Sentinel development."
    )

    from sentinel.knowledge.chunker import FixedSizeChunker
    from sentinel.knowledge.embeddings import DummyEmbeddingProvider
    from sentinel.knowledge.indexer import Indexer
    from sentinel.knowledge.knowledge_service import KnowledgeService
    from sentinel.knowledge.retriever import Retriever
    from sentinel.knowledge.vector_store import InMemoryVectorStore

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

    manager = OrchestrationManager(
        knowledge=knowledge,
    )

    request = OrchestrationRequest(
        request_id="req.no.knowledge",
        input="something-that-does-not-exist",
    )

    result = manager.execute(request)

    assert result.success is True
    assert isinstance(result.data, dict)

    context = result.data["context"]

    assert context["knowledge"] == []

def test_execute_unknown_capability_fails_validation() -> None:
    security, identity = create_authorized_security()

    manager = OrchestrationManager(
        security=security,
        identity=identity,
    )

    request = OrchestrationRequest(
        request_id="req.unknown.validation",
        input="hello",
        context={
            "capability_id": "does.not.exist",
        },
    )

    with pytest.raises(OrchestrationExecutionError):
        manager.execute(request)

def test_execute_disabled_capability_fails_validation() -> None:
    capability = EchoCapability()
    capability.disable()

    capabilities = CapabilityManager()
    capabilities.register(capability)

    security, identity = create_authorized_security()

    manager = OrchestrationManager(
        capabilities=capabilities,
        security=security,
        identity=identity,
    )

    request = OrchestrationRequest(
        request_id="req.disabled",
        input="hello",
        context={
            "capability_id": "system.echo",
        },
    )

    with pytest.raises(OrchestrationExecutionError):
        manager.execute(request)

def test_execute_unknown_capability_fails_before_authorization() -> None:
    security, identity = create_authorized_security()

    manager = OrchestrationManager(
        security=security,
        identity=identity,
    )

    request = OrchestrationRequest(
        request_id="req.validation-order",
        input="hello",
        context={
            "capability_id": "does.not.exist",
        },
    )

    with pytest.raises(
        OrchestrationExecutionError,
        match="not registered",
    ):
        manager.execute(request)

def test_execute_disabled_capability_fails_before_authorization() -> None:
    capability = EchoCapability()
    capability.disable()

    capabilities = CapabilityManager()
    capabilities.register(capability)

    security, identity = create_authorized_security()

    manager = OrchestrationManager(
        capabilities=capabilities,
        security=security,
        identity=identity,
    )

    request = OrchestrationRequest(
        request_id="req.validation-disabled",
        input="hello",
        context={
            "capability_id": "system.echo",
        },
    )

    with pytest.raises(
        OrchestrationExecutionError,
        match="disabled",
    ):
        manager.execute(request)
def test_brain_receives_intent_context() -> None:
    manager = OrchestrationManager()

    request = OrchestrationRequest(
        request_id="req.intent",
        input="Open Chrome",
        intent=Intent(
            name="open_application",
            input="Open Chrome",
            context={
                "source": "intent",
                "application": "chrome",
            },
        ),
    )

    result = manager.execute(request)

    assert isinstance(result.data, dict)

    context = result.data["context"]

    assert context["data"]["source"] == "intent"
    assert context["data"]["application"] == "chrome"

def test_intent_selects_capability() -> None:
    capabilities = CapabilityManager()
    capabilities.register(EchoCapability())

    security, identity = create_authorized_security()

    manager = OrchestrationManager(
        capabilities=capabilities,
        security=security,
        identity=identity,
        action_policy=create_action_policy(security),
    )

    request = OrchestrationRequest(
        request_id="req.intent.capability",
        input="Echo hello",
        intent=Intent(
            name="echo",
            input="Echo hello",
            capability_id="system.echo",
            arguments={
                "message": "hello",
            },
        ),
    )

    result = manager.execute(request)

    assert isinstance(result.data, dict)

    plan = result.data["plan"]
    step = plan["steps"][0]

    assert step["capability_id"] == "system.echo"
    assert step["arguments"] == {
        "message": "hello",
    }

def test_request_context_overrides_intent_context() -> None:
    manager = OrchestrationManager()

    request = OrchestrationRequest(
        request_id="req.intent.override",
        input="hello",
        context={
            "source": "request",
        },
        intent=Intent(
            name="test",
            input="hello",
            context={
                "source": "intent",
                "other": "value",
            },
        ),
    )

    result = manager.execute(request)

    assert isinstance(result.data, dict)

    context = result.data["context"]

    assert context["data"]["source"] == "request"
    assert context["data"]["other"] == "value"

def test_intent_capability_executes_through_orchestration() -> None:
    capabilities = CapabilityManager()
    capabilities.register(EchoCapability())

    security, identity = create_authorized_security()

    manager = OrchestrationManager(
        capabilities=capabilities,
        security=security,
        identity=identity,
        action_policy=create_action_policy(security),
    )

    request = OrchestrationRequest(
        request_id="req.intent.execute",
        input="hello",
        intent=Intent(
            name="echo",
            input="hello",
            capability_id="system.echo",
            arguments={
                "message": "hello from intent",
            },
        ),
    )

    result = manager.execute(request)

    assert result.success is True
    assert result.data["capability_results"][0] == {
        "step": 1,
        "capability_id": "system.echo",
        "result": {
            "message": "hello from intent",
        },
    }

def test_intent_capability_still_requires_authorization() -> None:
    capabilities = CapabilityManager()
    capabilities.register(EchoCapability())

    security = SecurityManager()

    identity = SecurityIdentity(
        "user.1",
        "Test User",
        {Role.USER},
    )

    manager = OrchestrationManager(
        capabilities=capabilities,
        security=security,
        identity=identity,
    )

    request = OrchestrationRequest(
        request_id="req.intent.denied",
        input="hello",
        intent=Intent(
            name="echo",
            input="hello",
            capability_id="system.echo",
            arguments={
                "message": "hello",
            },
        ),
    )

    with pytest.raises(AuthorizationError):
        manager.execute(request)

def test_default_brain_discovers_registered_capability() -> None:
    """Default orchestration wires discovery to its capability manager."""
    manager = OrchestrationManager()
    capability = EchoCapability()
    manager.capabilities.register(capability)

    intent = manager.brain.resolve_intent("system echo")

    assert intent.capability_id == "system.echo"
    assert intent.context["capability_discovery"]["selected"] is True
    assert capability.enabled is True


def test_execute_rejects_non_string_input() -> None:
    manager = OrchestrationManager()
    request = OrchestrationRequest(
        request_id="req.invalid.input",
        input=123,
    )

    with pytest.raises(
        OrchestrationValidationError,
        match="input must be a string",
    ):
        manager.execute(request)


def test_execute_rejects_empty_input() -> None:
    manager = OrchestrationManager()
    request = OrchestrationRequest(
        request_id="req.empty.input",
        input="   ",
    )

    with pytest.raises(
        OrchestrationValidationError,
        match="input cannot be empty",
    ):
        manager.execute(request)


def test_execute_rejects_invalid_context() -> None:
    manager = OrchestrationManager()
    request = OrchestrationRequest(
        request_id="req.invalid.context",
        input="hello",
        context=[],  # type: ignore[arg-type]
    )

    with pytest.raises(
        OrchestrationValidationError,
        match="context must be a dictionary",
    ):
        manager.execute(request)


def test_can_execute_rejects_invalid_input() -> None:
    manager = OrchestrationManager()
    request = OrchestrationRequest(
        request_id="req.invalid.input",
        input=123,
    )

    assert manager.can_execute(request) is False


def test_can_execute_rejects_invalid_context() -> None:
    manager = OrchestrationManager()
    request = OrchestrationRequest(
        request_id="req.invalid.context",
        input="hello",
        context=[],  # type: ignore[arg-type]
    )

    assert manager.can_execute(request) is False

def test_same_request_id_executes_serially(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requests with the same ID must never execute simultaneously."""
    first_entered = Event()
    second_entered = Event()
    second_attempting = Event()
    release_first = Event()

    state_lock = Lock()
    active = 0
    maximum_active = 0
    calls = 0

    def handler(request: OrchestrationRequest) -> int:
        nonlocal active, maximum_active, calls

        with state_lock:
            calls += 1
            call_number = calls
            active += 1
            maximum_active = max(maximum_active, active)

        try:
            if call_number == 1:
                first_entered.set()
                if not release_first.wait(timeout=5):
                    raise RuntimeError("Timed out waiting to release first call.")
            else:
                second_entered.set()

            return call_number
        finally:
            with state_lock:
                active -= 1

    manager = OrchestrationManager(handler=handler)

    original_acquire = manager._acquire_request_lock
    acquire_count = 0
    acquire_state_lock = Lock()

    def tracked_acquire(request_id: str) -> Lock:
        nonlocal acquire_count

        with acquire_state_lock:
            acquire_count += 1
            if acquire_count == 2:
                second_attempting.set()

        return original_acquire(request_id)

    monkeypatch.setattr(
        manager,
        "_acquire_request_lock",
        tracked_acquire,
    )

    first_request = OrchestrationRequest(
        request_id="req.concurrent.same",
        input="first",
    )
    second_request = OrchestrationRequest(
        request_id="req.concurrent.same",
        input="second",
    )

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            first_future = executor.submit(manager.execute, first_request)

            assert first_entered.wait(timeout=3)

            second_future = executor.submit(manager.execute, second_request)

            assert second_attempting.wait(timeout=3)
            assert second_entered.wait(timeout=0.2) is False

            release_first.set()

            first_result = first_future.result(timeout=5)
            second_result = second_future.result(timeout=5)

        assert first_result.success is True
        assert second_result.success is True
        assert maximum_active == 1
        assert calls == 2
        assert manager._request_locks == {}
    finally:
        release_first.set()


def test_different_request_ids_can_execute_concurrently() -> None:
    """Requests with different IDs must be allowed to run in parallel."""
    execution_barrier = Barrier(2)

    def handler(request: OrchestrationRequest) -> str:
        execution_barrier.wait(timeout=3)
        return request.id

    manager = OrchestrationManager(handler=handler)

    first_request = OrchestrationRequest(
        request_id="req.concurrent.first",
        input="first",
    )
    second_request = OrchestrationRequest(
        request_id="req.concurrent.second",
        input="second",
    )

    with ThreadPoolExecutor(max_workers=2) as executor:
        first_future = executor.submit(manager.execute, first_request)
        second_future = executor.submit(manager.execute, second_request)

        first_result = first_future.result(timeout=5)
        second_result = second_future.result(timeout=5)

    assert first_result.success is True
    assert second_result.success is True
    assert first_result.data == "req.concurrent.first"
    assert second_result.data == "req.concurrent.second"
    assert manager._request_locks == {}


def test_failed_handler_releases_request_lock() -> None:
    """A failed execution must release and clean up its request lock."""
    calls = 0

    def handler(request: OrchestrationRequest) -> str:
        nonlocal calls
        calls += 1

        if calls == 1:
            raise ValueError("Simulated handler failure.")

        return "recovered"

    manager = OrchestrationManager(handler=handler)

    request = OrchestrationRequest(
        request_id="req.concurrent.failure",
        input="retry",
    )

    with pytest.raises(OrchestrationExecutionError):
        manager.execute(request)

    assert manager._request_locks == {}

    result = manager.execute(request)

    assert result.success is True
    assert result.data == "recovered"
    assert calls == 2
    assert manager._request_locks == {}


def test_session_scoped_orchestration_persists_memory_per_user():
    security = SecurityManager()
    credentials_a = SecurityCredentials("memory-a", "secret-a")
    credentials_b = SecurityCredentials("memory-b", "secret-b")
    identity_a = SecurityIdentity("memory-a", "Memory A", {Role.USER})
    identity_b = SecurityIdentity("memory-b", "Memory B", {Role.USER})
    security.register_identity(identity_a, credentials_a)
    security.register_identity(identity_b, credentials_b)
    session_a = security.create_session(credentials_a)
    session_b = security.create_session(credentials_b)
    assert session_a is not None and session_b is not None

    manager = OrchestrationManager(
        handler=lambda request: {"input": request.input}, security=security
    )
    request_a = OrchestrationRequest(request_id="same-request", input="private A")
    request_b = OrchestrationRequest(request_id="same-request", input="private B")
    manager.execute(request_a, session=session_a)
    manager.execute(request_b, session=session_b)

    assert (
        manager.memory.get_for_session(
            session_a, "orchestration:same-request"
        ).content["data"]
        == {"input": "private A"}
    )
    assert (
        manager.memory.get_for_session(
            session_b, "orchestration:same-request"
        ).content["data"]
        == {"input": "private B"}
    )
    assert manager.memory.search_for_session(session_a, "private B") == []


def test_session_scoped_orchestration_rejects_revoked_session():
    security = SecurityManager()
    credentials = SecurityCredentials("revoked-memory", "secret")
    identity = SecurityIdentity("revoked-memory", "Revoked Memory", {Role.USER})
    security.register_identity(identity, credentials)
    session = security.create_session(credentials)
    assert session is not None
    manager = OrchestrationManager(
        handler=lambda request: "should not run", security=security
    )
    security.revoke_session(session.token)
    with pytest.raises(AuthorizationError, match="invalid or revoked"):
        manager.execute(
            OrchestrationRequest(request_id="revoked-request", input="hello"),
            session=session,
        )



def test_manager_additive_capability_api_returns_metadata() -> None:
    manager = OrchestrationManager()
    capability = EchoCapability()

    manager.register_capability(capability)
    metadata = manager.list_capabilities()

    assert [item.capability_id for item in metadata] == ["system.echo"]
    assert not hasattr(metadata[0], "run")
    manager.unregister_capability("system.echo")
    assert manager.list_capabilities() == []
