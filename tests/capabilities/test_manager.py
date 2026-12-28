from threading import Event, Thread

import pytest

from sentinel.capabilities.capability import BaseCapability, _CapabilityDispatchGrant
from sentinel.capabilities.constants import CapabilityCategory
from sentinel.capabilities.exceptions import (
    CapabilityDisabledError,
    CapabilityExecutionError,
    CapabilityNotFoundError,
)
from sentinel.capabilities.manager import CapabilityManager
from sentinel.capabilities.metadata import CapabilityMetadata
from sentinel.security.action_policy import ActionOrigin
from tests.security_fixtures import capability_rule, identity, policy_for


class EchoCapability(BaseCapability):

    def __init__(self):
        super().__init__(
            CapabilityMetadata(
                capability_id="echo",
                name="Echo",
                description="Echo capability",
                category=CapabilityCategory.CUSTOM,
            )
        )

    def run(self, **kwargs):
        return kwargs


class FailingCapability(BaseCapability):

    def __init__(self):
        super().__init__(
            CapabilityMetadata(
                capability_id="fail",
                name="Fail",
                description="Always fails",
                category=CapabilityCategory.CUSTOM,
            )
        )

    def run(self, **kwargs):
        raise RuntimeError("boom")


def authorized_manager(*capability_ids: str) -> CapabilityManager:
    return CapabilityManager(
        action_policy=policy_for(
            *(capability_rule(capability_id) for capability_id in capability_ids)
        )
    )


def test_register():
    manager = authorized_manager("echo")

    capability = EchoCapability()

    manager.register(capability)

    assert manager.exists("echo")


def test_execute():
    manager = authorized_manager("echo")

    manager.register(EchoCapability())

    result = manager.execute(
        "echo",
        identity=identity,
        value=100,
    )

    assert result["value"] == 100


def test_direct_execution_methods_require_manager_admission() -> None:
    capability = EchoCapability()

    with pytest.raises(PermissionError, match="authorized manager"):
        capability.run(value="blocked")
    with pytest.raises(PermissionError, match="authorized manager"):
        capability.execute(value="blocked")
    with pytest.raises(PermissionError, match="admission grant"):
        capability._execute_admitted()


def test_run_callback_cannot_reenter_itself_with_same_admission() -> None:
    class ReentrantCapability(EchoCapability):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def run(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                with pytest.raises(PermissionError, match="authorized manager"):
                    self.run(value="second-call")
            return {"calls": self.calls, **kwargs}

    capability = ReentrantCapability()
    manager = authorized_manager("echo")
    manager.register(capability)

    assert manager.execute("echo", identity=identity) == {"calls": 1}
    assert capability.calls == 1


def test_forged_dispatch_grant_cannot_execute() -> None:
    manager = authorized_manager("echo")
    capability = EchoCapability()
    manager.register(capability)
    action_policy = manager.action_policy
    assert action_policy is not None
    forged = _CapabilityDispatchGrant(
        capability,
        manager.registry,
        capability._registry_token,
        capability._capture_run_callback(),
        b'{"value":"forged"}',
        identity,
        action_policy,
        None,
        ActionOrigin.USER,
    )

    with pytest.raises(PermissionError, match="invalid or spent"):
        capability._execute_admitted(forged)


def test_dispatch_grant_id_is_nonempty_and_stable() -> None:
    manager = authorized_manager("echo")
    capability = EchoCapability()
    manager.register(capability)
    action_policy = manager.action_policy
    assert action_policy is not None

    grant = _CapabilityDispatchGrant(
        capability,
        manager.registry,
        capability._registry_token,
        capability._capture_run_callback(),
        b'{"value":"grant-id"}',
        identity,
        action_policy,
        None,
        ActionOrigin.USER,
    )

    grant_id = grant.grant_id
    assert isinstance(grant_id, str)
    assert grant_id
    assert grant.grant_id == grant_id


def test_dispatch_grant_ids_are_unique() -> None:
    manager = authorized_manager("echo")
    capability = EchoCapability()
    manager.register(capability)
    action_policy = manager.action_policy
    assert action_policy is not None

    def create_grant() -> _CapabilityDispatchGrant:
        return _CapabilityDispatchGrant(
            capability,
            manager.registry,
            capability._registry_token,
            capability._capture_run_callback(),
            b'{"value":"grant-id"}',
            identity,
            action_policy,
            None,
            ActionOrigin.USER,
        )

    first = create_grant()
    second = create_grant()

    assert first.grant_id != second.grant_id

def test_wrong_capability_cannot_consume_legitimate_dispatch_grant() -> None:
    manager = authorized_manager("echo")
    capability = EchoCapability()
    manager.register(capability)

    action_policy = manager.action_policy
    assert action_policy is not None
    registry_token = capability._registry_token
    assert registry_token is not None

    grant = manager.registry._issue_dispatch_grant(
        capability,
        b'{"value":"legitimate"}',
        identity=identity,
        action_policy=action_policy,
        approval=None,
        origin=ActionOrigin.USER,
    )

    with pytest.raises(PermissionError, match="invalid or spent"):
        manager.registry._consume_grant(
            grant,
            EchoCapability(),
            registry_token,
        )

    grant_key = id(grant)
    assert manager.registry._pending_grants[grant_key] is grant
    assert manager.registry._live_grants[grant_key] is grant
    assert manager.registry._active_grants[registry_token] == (
        capability,
        1,
    )

    assert capability._execute_admitted(grant) == {
        "value": "legitimate"
    }
    assert manager.registry._pending_grants == {}
    assert manager.registry._live_grants == {}
    assert manager.registry._active_grants == {}


def test_wrong_registry_token_cannot_consume_legitimate_dispatch_grant() -> None:
    manager = authorized_manager("echo")
    capability = EchoCapability()
    manager.register(capability)

    action_policy = manager.action_policy
    assert action_policy is not None
    registry_token = capability._registry_token
    assert registry_token is not None

    grant = manager.registry._issue_dispatch_grant(
        capability,
        b'{"value":"legitimate"}',
        identity=identity,
        action_policy=action_policy,
        approval=None,
        origin=ActionOrigin.USER,
    )

    with pytest.raises(PermissionError, match="invalid or spent"):
        manager.registry._consume_grant(
            grant,
            capability,
            object(),
        )

    grant_key = id(grant)
    assert manager.registry._pending_grants[grant_key] is grant
    assert manager.registry._live_grants[grant_key] is grant
    assert manager.registry._active_grants[registry_token] == (
        capability,
        1,
    )

    assert capability._execute_admitted(grant) == {
        "value": "legitimate"
    }
    assert manager.registry._pending_grants == {}
    assert manager.registry._live_grants == {}
    assert manager.registry._active_grants == {}


def test_arguments_are_snapshotted_before_authorization_audit() -> None:
    from sentinel.security.action_policy import (
        InMemoryActionAuditRecorder,
    )

    payload = {"items": ["authorized"]}

    class MutatingRecorder(InMemoryActionAuditRecorder):
        def record(self, event):
            if event.phase == "authorized":
                payload["items"].append("mutated-after-authorization")
            super().record(event)

    manager = CapabilityManager(
        action_policy=policy_for(
            capability_rule("echo"),
            audit_recorder=MutatingRecorder(),
        )
    )
    manager.register(EchoCapability())

    result = manager.execute("echo", identity=identity, payload=payload)

    assert payload["items"] == ["authorized", "mutated-after-authorization"]
    assert result == {"payload": {"items": ["authorized"]}}


def test_callback_replacement_after_authorization_is_rejected() -> None:
    from types import MethodType

    from sentinel.security.action_policy import (
        ActionPolicyError,
        InMemoryActionAuditRecorder,
    )

    class TrackingCapability(EchoCapability):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def run(self, **kwargs):
            self.calls += 1
            return kwargs

    capability = TrackingCapability()

    class ReplacingRecorder(InMemoryActionAuditRecorder):
        def record(self, event):
            if event.phase == "authorized":
                def replacement(self, **kwargs):
                    self.calls += 1
                    return kwargs

                capability.run = MethodType(replacement, capability)
            super().record(event)

    manager = CapabilityManager(
        action_policy=policy_for(
            capability_rule("echo"),
            audit_recorder=ReplacingRecorder(),
        )
    )
    manager.register(capability)

    with pytest.raises(ActionPolicyError, match="not authorized to admit"):
        manager.execute("echo", identity=identity, value="blocked")

    assert capability.calls == 0


def test_dispatch_ticket_cannot_be_replayed_concurrently() -> None:
    entered = Event()
    release = Event()
    callback_count = 0

    class BlockingCapability(EchoCapability):
        def run(self, **kwargs):
            nonlocal callback_count
            callback_count += 1
            entered.set()
            if not release.wait(timeout=5):
                raise TimeoutError("Test did not release capability callback.")
            return kwargs

    manager = authorized_manager("echo")
    capability = BlockingCapability()
    manager.register(capability)
    issued = []
    issue = manager.registry._issue_dispatch_grant

    def capture(*args, **kwargs):
        grant = issue(*args, **kwargs)
        issued.append(grant)
        return grant

    manager.registry._issue_dispatch_grant = capture
    errors = []

    def execute() -> None:
        try:
            manager.execute("echo", identity=identity, value="once")
        except Exception as exc:
            errors.append(exc)

    worker = Thread(target=execute)
    worker.start()
    try:
        assert entered.wait(timeout=5)
        assert len(issued) == 1
        with pytest.raises(PermissionError, match="invalid or spent"):
            capability._execute_admitted(issued[0])
    finally:
        release.set()
        worker.join(timeout=5)

    assert not worker.is_alive()
    assert errors == []
    assert callback_count == 1


def test_failed_admission_audit_prevents_capability_execution() -> None:
    from sentinel.security.action_policy import (
        ActionPolicyError,
        InMemoryActionAuditRecorder,
    )

    class RejectAdmissionAudit(InMemoryActionAuditRecorder):
        def record(self, event):
            if event.phase == "admission_authorized":
                raise OSError("audit unavailable")
            super().record(event)

    class TrackingCapability(EchoCapability):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def run(self, **kwargs):
            self.calls += 1
            return kwargs

    capability = TrackingCapability()
    manager = CapabilityManager(
        action_policy=policy_for(
            capability_rule("echo"),
            audit_recorder=RejectAdmissionAudit(),
        )
    )
    manager.register(capability)

    with pytest.raises(ActionPolicyError, match="audit recording failed"):
        manager.execute("echo", identity=identity, value="blocked")

    assert capability.calls == 0


def test_failed_execution_start_audit_prevents_capability_execution() -> None:
    from sentinel.security.action_policy import (
        ActionAuditEvent,
        ActionPolicyError,
        InMemoryActionAuditRecorder,
    )

    class RejectExecutionStart(InMemoryActionAuditRecorder):
        def record(self, event: ActionAuditEvent) -> None:
            if event.phase == "execution_started":
                raise OSError("audit unavailable")
            super().record(event)

    class TrackingCapability(EchoCapability):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def run(self, **kwargs):
            self.calls += 1
            return kwargs

    capability = TrackingCapability()
    manager = CapabilityManager(
        action_policy=policy_for(
            capability_rule("echo"),
            audit_recorder=RejectExecutionStart(),
        )
    )
    manager.register(capability)

    with pytest.raises(ActionPolicyError, match="Execution start audit"):
        manager.execute("echo", identity=identity, value="blocked")

    assert capability.calls == 0
    assert manager.registry._pending_grants == {}
    assert manager.registry._live_grants == {}
    assert manager.registry._active_grants == {}


def test_invalid_dispatch_arguments_finalize_grant() -> None:
    manager = authorized_manager("echo")
    capability = EchoCapability()
    manager.register(capability)

    action_policy = manager.action_policy
    assert action_policy is not None

    grant = manager.registry._issue_dispatch_grant(
        capability,
        b"not-valid-json",
        identity=identity,
        action_policy=action_policy,
        approval=None,
        origin=ActionOrigin.USER,
    )

    with pytest.raises(ValueError):
        capability._execute_admitted(grant)

    assert manager.registry._pending_grants == {}
    assert manager.registry._live_grants == {}
    assert manager.registry._active_grants == {}


def test_callback_exception_finalizes_dispatch_grant() -> None:
    manager = authorized_manager("fail")
    capability = FailingCapability()
    manager.register(capability)

    action_policy = manager.action_policy
    assert action_policy is not None

    grant = manager.registry._issue_dispatch_grant(
        capability,
        b"{}",
        identity=identity,
        action_policy=action_policy,
        approval=None,
        origin=ActionOrigin.USER,
    )

    with pytest.raises(RuntimeError, match="boom"):
        capability._execute_admitted(grant)

    assert manager.registry._pending_grants == {}
    assert manager.registry._live_grants == {}
    assert manager.registry._active_grants == {}


def test_dispatch_grant_finalization_is_idempotent() -> None:
    manager = authorized_manager("echo")
    capability = EchoCapability()
    manager.register(capability)

    action_policy = manager.action_policy
    assert action_policy is not None

    grant = manager.registry._issue_dispatch_grant(
        capability,
        b"{}",
        identity=identity,
        action_policy=action_policy,
        approval=None,
        origin=ActionOrigin.USER,
    )

    assert manager.registry._finalize_grant(grant) is True
    assert manager.registry._finalize_grant(grant) is False

    assert manager.registry._pending_grants == {}
    assert manager.registry._live_grants == {}
    assert manager.registry._active_grants == {}


def test_finalizing_one_grant_preserves_other_active_grants() -> None:
    manager = authorized_manager("echo")
    capability = EchoCapability()
    manager.register(capability)

    action_policy = manager.action_policy
    assert action_policy is not None
    registry_token = capability._registry_token
    assert registry_token is not None

    def issue_grant() -> _CapabilityDispatchGrant:
        return manager.registry._issue_dispatch_grant(
            capability,
            b"{}",
            identity=identity,
            action_policy=action_policy,
            approval=None,
            origin=ActionOrigin.USER,
        )

    first = issue_grant()
    second = issue_grant()

    assert manager.registry._active_grants[registry_token] == (
        capability,
        2,
    )

    assert manager.registry._finalize_grant(first) is True

    assert manager.registry._pending_grants == {id(second): second}
    assert manager.registry._live_grants == {id(second): second}
    assert manager.registry._active_grants[registry_token] == (
        capability,
        1,
    )

    assert manager.registry._finalize_grant(second) is True

    assert manager.registry._pending_grants == {}
    assert manager.registry._live_grants == {}
    assert manager.registry._active_grants == {}


def test_execute_failure():
    manager = authorized_manager("fail")

    manager.register(FailingCapability())

    with pytest.raises(CapabilityExecutionError) as error:
        manager.execute("fail", identity=identity)

    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert "boom" not in str(error.value)


def test_unregister():
    manager = authorized_manager("echo")

    manager.register(EchoCapability())

    manager.unregister("echo")

    assert not manager.exists("echo")


def test_clear():
    manager = CapabilityManager()

    manager.register(EchoCapability())

    manager.clear()

    assert len(manager.list()) == 0


def test_execute_admitted_run_finishes_after_unregister(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = authorized_manager("echo")
    capability = EchoCapability()
    manager.register(capability)

    admitted = Event()
    release = Event()
    result_holder = {}
    error_holder = {}
    original_execute_admitted = capability._execute_admitted

    def pause_after_admission(*args, **kwargs):
        admitted.set()
        if not release.wait(timeout=5):
            raise TimeoutError("Test did not release admitted execution.")
        return original_execute_admitted(*args, **kwargs)

    monkeypatch.setattr(
        capability,
        "_execute_admitted",
        pause_after_admission,
    )

    def execute() -> None:
        try:
            result_holder["result"] = manager.execute_instance(
                capability,
                identity=identity,
                value=42,
            )
        except Exception as exc:
            error_holder["error"] = exc

    worker = Thread(target=execute)
    worker.start()

    try:
        assert admitted.wait(timeout=5), "Execution was not admitted."
        manager.unregister("echo")
        release.set()
        worker.join(timeout=5)

        assert not worker.is_alive(), "Worker thread did not finish."
        assert "error" not in error_holder
        assert result_holder["result"] == {"value": 42}
    finally:
        release.set()
        worker.join(timeout=5)


def test_execute_instance_rejects_unregistered_reference() -> None:
    manager = authorized_manager("echo")
    capability = EchoCapability()
    manager.register(capability)

    stale_reference = capability
    manager.unregister("echo")

    with pytest.raises(CapabilityNotFoundError):
        manager.execute_instance(stale_reference, identity=identity)


def test_execute_instance_rejects_replaced_reference() -> None:
    manager = authorized_manager("echo")
    original = EchoCapability()
    replacement = EchoCapability()
    manager.register(original)

    manager.unregister("echo")
    manager.register(replacement)

    with pytest.raises(CapabilityNotFoundError):
        manager.execute_instance(original, identity=identity)

def test_disabled_capability_preserves_disabled_error() -> None:
    manager = authorized_manager("echo")

    capability = EchoCapability()
    capability.disable()

    manager.register(capability)

    with pytest.raises(CapabilityDisabledError):
        manager.execute("echo", identity=identity)

def test_get_returns_detached_metadata_not_capability() -> None:
    manager = CapabilityManager()
    capability = EchoCapability()

    manager.register(capability)

    result = manager.get("echo")
    assert isinstance(result, CapabilityMetadata)
    assert result.capability_id == "echo"
    result.name = "attacker-modified"
    assert manager.get("echo").name == "Echo"


def test_constructor_preserves_supplied_empty_registry() -> None:
    from sentinel.capabilities.registry import CapabilityRegistry

    registry = CapabilityRegistry()
    manager = CapabilityManager(registry=registry)

    manager.register(EchoCapability())

    assert len(registry) == 1


def test_explicit_registry_is_preserved() -> None:
    class FalseyRegistry(CapabilityManager().registry.__class__):
        def __bool__(self) -> bool:
            return False

    registry = FalseyRegistry()
    manager = CapabilityManager(registry)

    assert manager.registry is registry
