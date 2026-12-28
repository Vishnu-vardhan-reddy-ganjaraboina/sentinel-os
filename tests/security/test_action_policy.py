from __future__ import annotations

import sys
from pathlib import Path

import pytest

from sentinel.execution.invocation import NormalizedInvocation, normalize_invocation
from sentinel.security.action_policy import (
    ActionApproval,
    ActionAuditEvent,
    ActionOrigin,
    ActionPolicy,
    ActionRisk,
    ActionRule,
    ActionType,
    ExecutionAdmissionReceipt,
    InMemoryActionAuditRecorder,
    ProposedAction,
)
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager
from tests.security_fixtures import identity, policy_for


def _command_policy() -> tuple[ActionPolicy, SecurityIdentity, object]:
    security = SecurityManager()
    security.grant(Role.USER, Permission.EXECUTE)
    registered = SecurityIdentity("receipt-test", "Receipt Test", {Role.USER})
    security.register_identity(
        registered, SecurityCredentials("receipt-test", "test-only")
    )
    resource = str(Path(sys.executable).resolve())
    rule = ActionRule(
        ActionType.COMMAND, "command", ActionRisk.LOW, resource=resource
    )
    recorder = InMemoryActionAuditRecorder()
    return (
        ActionPolicy(security, (rule,), audit_recorder=recorder),
        registered,
        recorder,
    )


def _invocation(registered: SecurityIdentity) -> NormalizedInvocation:
    return normalize_invocation(
        [sys.executable, "--version"],
        action_type=ActionType.COMMAND,
        identity=registered,
        cwd=None,
        options={"shell": False},
    )


def _action_arguments(invocation: NormalizedInvocation) -> dict[str, object]:
    normalized = invocation
    return {
        "argv": list(normalized.argv),
        "cwd": normalized.cwd,
        "environment_fingerprint": normalized.action.arguments[
            "environment_fingerprint"
        ],
        "options": dict(normalized.options),
    }


class OneUseVerifier:
    def __init__(
        self,
        fingerprint: str,
        principal_id: str,
        rule_fingerprint: str,
    ) -> None:
        self._fingerprint = fingerprint
        self._principal_id = principal_id
        self._rule_fingerprint = rule_fingerprint
        self._used: set[str] = set()

    def consume(
        self,
        approval: ActionApproval,
        *,
        principal_id: str,
        action_fingerprint: str,
        rule_fingerprint: str,
    ) -> bool:
        if (
            principal_id != self._principal_id
            or action_fingerprint != self._fingerprint
            or rule_fingerprint != self._rule_fingerprint
            or approval.approval_id in self._used
        ):
            return False
        self._used.add(approval.approval_id)
        return True


def test_model_cannot_propose_host_command() -> None:
    action = ProposedAction(
        identity.id,
        ActionType.COMMAND,
        "command:python.exe",
        {"argv": ["python", "-c", "print('unsafe')"]},
        origin=ActionOrigin.MODEL,
    )
    policy = policy_for(
        ActionRule(
            ActionType.COMMAND,
            "command:python.exe",
            risk=ActionRisk.LOW,
        )
    )

    try:
        policy.authorize(identity, action)
    except PermissionError:
        pass
    else:
        raise AssertionError("Model proposed command was authorized.")


def test_high_risk_approval_is_action_bound_and_consumed_once() -> None:
    approval = ActionApproval("approval-1")
    security = SecurityManager()
    security.grant(Role.USER, Permission.EXECUTE)
    registered = SecurityIdentity("policy-test", "Policy Test", {Role.USER})
    security.register_identity(
        registered,
        SecurityCredentials("policy-test", "test-only"),
    )
    action = ProposedAction(
        registered.id,
        ActionType.CAPABILITY,
        "capability:files.delete",
        {"path": "temporary.txt"},
    )
    recorder = InMemoryActionAuditRecorder()
    rule = ActionRule(
        ActionType.CAPABILITY,
        "capability:files.delete",
        risk=ActionRisk.HIGH,
    )
    policy = ActionPolicy(
        security,
        (rule,),
        audit_recorder=recorder,
        approval_verifier=OneUseVerifier(
            action.fingerprint,
            registered.id,
            rule.fingerprint,
        ),
    )

    policy.authorize(registered, action, approval=approval)
    try:
        policy.authorize(registered, action, approval=approval)
    except PermissionError:
        pass
    else:
        raise AssertionError("An approval was reusable.")

    changed = ProposedAction(
        registered.id,
        action.action_type,
        action.operation,
        {"path": "different.txt"},
    )
    try:
        policy.authorize(registered, changed, approval=ActionApproval("other"))
    except PermissionError:
        pass
    else:
        raise AssertionError("Approval authorized changed arguments.")

    assert len(recorder.events) == 3
    assert all(isinstance(event, ActionAuditEvent) for event in recorder.events)


def test_unregistered_identity_is_denied_and_audited() -> None:
    action = ProposedAction(
        "unknown",
        ActionType.CAPABILITY,
        "capability:echo",
        {},
    )
    recorder = InMemoryActionAuditRecorder()
    policy = ActionPolicy(
        policy_for(
            ActionRule(
                ActionType.CAPABILITY,
                "capability:echo",
                risk=ActionRisk.LOW,
            )
        ).security,
        (
            ActionRule(
                ActionType.CAPABILITY,
                "capability:echo",
                risk=ActionRisk.LOW,
            ),
        ),
        audit_recorder=recorder,
    )
    unknown = SecurityIdentity("unknown", "Unknown", {Role.USER})

    try:
        policy.authorize(unknown, action)
    except PermissionError:
        pass
    else:
        raise AssertionError("Unregistered identity was authorized.")

    assert recorder.events[-1].allowed is False


def test_insufficient_permission_is_denied_and_audited() -> None:
    security = SecurityManager()
    identity = SecurityIdentity("read-only", "Read Only", {Role.USER})
    security.register_identity(
        identity,
        SecurityCredentials("read-only", "test-only"),
    )
    recorder = InMemoryActionAuditRecorder()
    policy = ActionPolicy(
        security,
        (
            ActionRule(
                ActionType.CAPABILITY,
                "capability:echo",
                risk=ActionRisk.LOW,
            ),
        ),
        audit_recorder=recorder,
    )
    action = ProposedAction(
        identity.id,
        ActionType.CAPABILITY,
        "capability:echo",
        {},
    )

    try:
        policy.authorize(identity, action)
    except PermissionError:
        pass
    else:
        raise AssertionError("Identity without EXECUTE was authorized.")

    assert recorder.events[-1].allowed is False


def test_argument_schema_rejection_is_audited() -> None:
    action = ProposedAction(
        identity.id,
        ActionType.CAPABILITY,
        "capability:echo",
        {"message": 123},
    )
    recorder = InMemoryActionAuditRecorder()
    policy = ActionPolicy(
        policy_for(
            ActionRule(
                ActionType.CAPABILITY,
                "capability:echo",
                risk=ActionRisk.LOW,
                argument_schema={
                    "type": "object",
                    "properties": {"message": {"type": "string"}},
                    "required": ["message"],
                },
            )
        ).security,
        (
            ActionRule(
                ActionType.CAPABILITY,
                "capability:echo",
                risk=ActionRisk.LOW,
                argument_schema={
                    "type": "object",
                    "properties": {"message": {"type": "string"}},
                    "required": ["message"],
                },
            ),
        ),
        audit_recorder=recorder,
    )

    try:
        policy.authorize(identity, action)
    except PermissionError:
        pass
    else:
        raise AssertionError("Arguments outside policy schema were authorized.")

    assert recorder.events[-1].allowed is False


def test_receipt_constructor_and_forged_instance_are_rejected() -> None:
    policy, registered, _ = _command_policy()
    invocation = _invocation(registered)
    with pytest.raises(TypeError, match="only be issued"):
        ExecutionAdmissionReceipt()
    forged = object.__new__(ExecutionAdmissionReceipt)
    with pytest.raises(PermissionError, match="invalid"):
        policy.consume_receipt(forged, registered, invocation.action)


def test_receipt_is_one_use_and_binds_exact_action() -> None:
    policy, registered, _ = _command_policy()
    invocation = _invocation(registered)
    receipt = policy.authorize_and_issue_receipt(registered, invocation.action)
    policy.consume_receipt(receipt, registered, invocation.action)
    with pytest.raises(PermissionError, match="invalid"):
        policy.consume_receipt(receipt, registered, invocation.action)


def test_receipt_binds_audit_correlation_id() -> None:
    policy, registered, _ = _command_policy()
    invocation = _invocation(registered)
    receipt = policy.authorize_and_issue_receipt(registered, invocation.action)
    equivalent = ProposedAction(
        invocation.action.principal_id,
        invocation.action.action_type,
        invocation.action.operation,
        _action_arguments(invocation),
        resource=invocation.action.resource,
        origin=invocation.action.origin,
    )

    assert equivalent.fingerprint == invocation.action.fingerprint
    assert equivalent.correlation_id != invocation.action.correlation_id
    with pytest.raises(PermissionError, match="invalid or expired"):
        policy.consume_receipt(receipt, registered, equivalent)


def test_receipt_rejects_changed_arguments_and_origin() -> None:
    policy, registered, _ = _command_policy()
    invocation = _invocation(registered)
    receipt = policy.authorize_and_issue_receipt(registered, invocation.action)
    changed = normalize_invocation(
        [sys.executable, "-c", "print('changed')"],
        action_type=ActionType.COMMAND,
        identity=registered,
        cwd=None,
        options={"shell": False},
    )
    with pytest.raises(PermissionError, match="invalid or expired"):
        policy.consume_receipt(receipt, registered, changed.action)

    receipt = policy.authorize_and_issue_receipt(registered, invocation.action)
    changed_origin = ProposedAction(
        invocation.action.principal_id,
        invocation.action.action_type,
        invocation.action.operation,
        _action_arguments(invocation),
        resource=invocation.action.resource,
        origin=ActionOrigin.SYSTEM,
    )
    with pytest.raises(PermissionError, match="invalid or expired"):
        policy.consume_receipt(receipt, registered, changed_origin)


def test_receipt_rejects_other_registered_principal() -> None:
    policy, registered, _ = _command_policy()
    invocation = _invocation(registered)
    receipt = policy.authorize_and_issue_receipt(registered, invocation.action)
    other = SecurityIdentity("other-receipt-test", "Other", {Role.USER})
    policy.security.register_identity(
        other,
        SecurityCredentials("other-receipt-test", "test-only"),
    )
    action = ProposedAction(
        other.id,
        invocation.action.action_type,
        invocation.action.operation,
        _action_arguments(invocation),
        resource=invocation.action.resource,
    )
    with pytest.raises(PermissionError, match="invalid or expired"):
        policy.consume_receipt(receipt, other, action)


def test_receipt_rejects_action_type_operation_and_resource_changes() -> None:
    policy, registered, _ = _command_policy()
    invocation = _invocation(registered)
    changed_actions = (
        ProposedAction(
            registered.id,
            ActionType.PROCESS,
            "process",
            _action_arguments(invocation),
            resource=invocation.action.resource,
        ),
        ProposedAction(
            registered.id,
            ActionType.COMMAND,
            "other-operation",
            _action_arguments(invocation),
            resource=invocation.action.resource,
        ),
        ProposedAction(
            registered.id,
            ActionType.COMMAND,
            "command",
            _action_arguments(invocation),
            resource="different-executable",
        ),
    )
    for changed in changed_actions:
        receipt = policy.authorize_and_issue_receipt(
            registered, invocation.action
        )
        with pytest.raises(PermissionError):
            policy.consume_receipt(receipt, registered, changed)


def test_same_basename_at_different_executable_path_is_not_authorized() -> None:
    policy, registered, _ = _command_policy()
    invocation = _invocation(registered)
    alternate_path = str(
        Path(invocation.executable_path).parent
        / "alternate-location"
        / Path(invocation.executable_path).name
    )
    arguments = _action_arguments(invocation)
    arguments["argv"] = [alternate_path, *invocation.argv[1:]]
    alternate = ProposedAction(
        registered.id,
        ActionType.COMMAND,
        "command",
        arguments,
        resource=alternate_path,
    )
    with pytest.raises(PermissionError, match="No matching action rule"):
        policy.authorize_and_issue_receipt(registered, alternate)


def test_expired_receipt_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    policy, registered, _ = _command_policy()
    invocation = _invocation(registered)
    monkeypatch.setattr(policy, "_clock", lambda: 100.0)
    receipt = policy.authorize_and_issue_receipt(registered, invocation.action)
    monkeypatch.setattr(policy, "_clock", lambda: 131.0)
    with pytest.raises(PermissionError, match="invalid or expired"):
        policy.consume_receipt(receipt, registered, invocation.action)


def test_concurrent_receipt_consumption_admits_exactly_once() -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    policy, registered, _ = _command_policy()
    invocation = _invocation(registered)
    receipt = policy.authorize_and_issue_receipt(registered, invocation.action)
    barrier = Barrier(2)
    calls: list[int] = []

    def consume() -> bool:
        barrier.wait(timeout=3)
        try:
            policy.consume_receipt(receipt, registered, invocation.action)
            calls.append(1)
            return True
        except PermissionError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: consume(), range(2)))
    assert sorted(results) == [False, True]
    assert calls == [1]


def test_permission_revocation_before_receipt_consumption_denies() -> None:
    policy, registered, _ = _command_policy()
    invocation = _invocation(registered)
    receipt = policy.authorize_and_issue_receipt(registered, invocation.action)
    policy.security.revoke(Role.USER, Permission.EXECUTE)
    with pytest.raises(PermissionError):
        policy.consume_receipt(receipt, registered, invocation.action)


def test_permission_denial_does_not_issue_receipt() -> None:
    security = SecurityManager()
    registered = SecurityIdentity("no-execute", "No Execute", {Role.USER})
    security.register_identity(
        registered, SecurityCredentials("no-execute", "test-only")
    )
    invocation = _invocation(registered)
    recorder = InMemoryActionAuditRecorder()
    policy = ActionPolicy(
        security,
        (
            ActionRule(
                ActionType.COMMAND,
                "command",
                ActionRisk.LOW,
                resource=invocation.executable_path,
            ),
        ),
        audit_recorder=recorder,
    )

    with pytest.raises(PermissionError, match="lacks the required permission"):
        policy.authorize_and_issue_receipt(registered, invocation.action)

    assert policy._receipts == {}
    assert recorder.events[-1].allowed is False


def test_required_approval_denial_does_not_issue_receipt() -> None:
    security = SecurityManager()
    security.grant(Role.USER, Permission.EXECUTE)
    registered = SecurityIdentity("approval-denied", "Approval Denied", {Role.USER})
    security.register_identity(
        registered, SecurityCredentials("approval-denied", "test-only")
    )
    invocation = _invocation(registered)
    recorder = InMemoryActionAuditRecorder()
    policy = ActionPolicy(
        security,
        (
            ActionRule(
                ActionType.COMMAND,
                "command",
                ActionRisk.HIGH,
                resource=invocation.executable_path,
            ),
        ),
        audit_recorder=recorder,
    )

    with pytest.raises(PermissionError, match="Explicit action approval"):
        policy.authorize_and_issue_receipt(registered, invocation.action)

    assert policy._receipts == {}
    assert recorder.events[-1].allowed is False


def test_failed_preexecution_audit_does_not_issue_receipt() -> None:
    class FailingRecorder:
        def record(self, event: ActionAuditEvent) -> None:
            raise OSError("audit unavailable")

    policy, registered, _ = _command_policy()
    policy = ActionPolicy(
        policy.security,
        (
            ActionRule(
                ActionType.COMMAND,
                "command",
                ActionRisk.LOW,
                resource=_invocation(registered).executable_path,
            ),
        ),
        audit_recorder=FailingRecorder(),
    )
    invocation = _invocation(registered)
    with pytest.raises(PermissionError, match="audit recording failed"):
        policy.authorize_and_issue_receipt(registered, invocation.action)


def _plugin_action(
    *,
    origin: ActionOrigin = ActionOrigin.USER,
) -> ProposedAction:
    return ProposedAction(
        identity.id,
        ActionType.PLUGIN,
        "plugin:load@1",
        {"plugin_id": "example", "version": "1.0.0"},
        resource="plugin:example@1.0.0",
        origin=origin,
    )


def _plugin_policy(
    *,
    risk: ActionRisk = ActionRisk.LOW,
) -> ActionPolicy:
    return policy_for(
        ActionRule(
            ActionType.PLUGIN,
            "plugin:load@1",
            risk=risk,
            resource="plugin:example@1.0.0",
        )
    )


def test_model_cannot_propose_plugin_lifecycle_action() -> None:
    policy = _plugin_policy()
    action = _plugin_action(origin=ActionOrigin.MODEL)

    with pytest.raises(
        PermissionError,
        match="Model-proposed host execution",
    ):
        policy.authorize(identity, action)


def test_model_cannot_request_plugin_lifecycle_approval() -> None:
    policy = _plugin_policy(risk=ActionRisk.HIGH)
    action = _plugin_action(origin=ActionOrigin.MODEL)

    with pytest.raises(
        PermissionError,
        match="Model-proposed host execution",
    ):
        policy.request_approval(identity, action)


def test_user_plugin_lifecycle_receipt_is_one_use() -> None:
    policy = _plugin_policy()
    action = _plugin_action()

    receipt = policy.authorize_and_issue_receipt(identity, action)

    assert policy.consume_receipt(receipt, identity, action) is True

    with pytest.raises(PermissionError, match="invalid"):
        policy.consume_receipt(receipt, identity, action)


def test_plugin_lifecycle_without_rule_is_denied() -> None:
    policy = policy_for()
    action = _plugin_action()

    with pytest.raises(PermissionError, match="No matching action rule"):
        policy.authorize_and_issue_receipt(identity, action)

    assert policy._receipts == {}

def _device_action(
    *,
    origin: ActionOrigin = ActionOrigin.USER,
) -> ProposedAction:
    return ProposedAction(
        identity.id,
        ActionType.DEVICE,
        "device:enroll@1",
        {"device_id": "example-device", "name": "Example Device"},
        resource="device:example-device",
        origin=origin,
    )


def _device_policy(
    *,
    risk: ActionRisk = ActionRisk.LOW,
) -> ActionPolicy:
    return policy_for(
        ActionRule(
            ActionType.DEVICE,
            "device:enroll@1",
            risk=risk,
            resource="device:example-device",
        )
    )


def test_model_cannot_propose_device_enrollment() -> None:
    policy = _device_policy()
    action = _device_action(origin=ActionOrigin.MODEL)

    with pytest.raises(
        PermissionError,
        match="Model-proposed host execution",
    ):
        policy.authorize(identity, action)


def test_model_cannot_request_device_enrollment_approval() -> None:
    policy = _device_policy(risk=ActionRisk.HIGH)
    action = _device_action(origin=ActionOrigin.MODEL)

    with pytest.raises(
        PermissionError,
        match="Model-proposed host execution",
    ):
        policy.request_approval(identity, action)


def test_user_device_receipt_is_one_use() -> None:
    policy = _device_policy()
    action = _device_action()

    receipt = policy.authorize_and_issue_receipt(identity, action)

    assert policy.consume_receipt(receipt, identity, action) is True

    with pytest.raises(PermissionError, match="invalid"):
        policy.consume_receipt(receipt, identity, action)


def test_device_enrollment_without_rule_is_denied() -> None:
    policy = policy_for()
    action = _device_action()

    with pytest.raises(PermissionError, match="No matching action rule"):
        policy.authorize_and_issue_receipt(identity, action)

    assert policy._receipts == {}



def test_policy_preview_is_read_only_and_reports_low_risk_admission() -> None:
    policy, registered, recorder = _command_policy()
    invocation = _invocation(registered)

    preview = policy.preview(registered, invocation.action)

    assert preview.matched is True
    assert preview.permission_granted is True
    assert preview.approval_required is False
    assert preview.executable_without_approval is True
    assert preview.reason is None
    assert recorder.events == ()


def test_preview_marks_high_risk_action_as_approval_required() -> None:
    security = SecurityManager()
    security.grant(Role.USER, Permission.EXECUTE)
    registered = SecurityIdentity("preview-high", "Preview High", {Role.USER})
    security.register_identity(
        registered, SecurityCredentials("preview-high", "test-only")
    )
    resource = "capability:example.delete@1"
    rule = ActionRule(
        ActionType.CAPABILITY,
        "capability:example.delete",
        ActionRisk.HIGH,
        resource=resource,
        permission=Permission.EXECUTE,
    )
    recorder = InMemoryActionAuditRecorder()
    policy = ActionPolicy(security, (rule,), audit_recorder=recorder)
    action = ProposedAction(
        principal_id=registered.id,
        action_type=ActionType.CAPABILITY,
        operation="capability:example.delete",
        resource=resource,
        arguments={},
    )

    preview = policy.preview(registered, action)

    assert preview.matched is True
    assert preview.permission_granted is True
    assert preview.approval_required is True
    assert preview.executable_without_approval is False
    assert preview.reason == "Explicit action approval is required."
    assert recorder.events == ()
