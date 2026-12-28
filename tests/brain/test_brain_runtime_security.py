from __future__ import annotations

import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sentinel.brain.providers import ReasoningProviderError
from sentinel.brain.reasoning import ReasoningEvidence, ReasoningProvider
from sentinel.brain.runtime import BrainRuntimeService
from sentinel.security.action_policy import (
    ActionAuditEvent,
    ActionPolicy,
    ActionPolicyError,
    ActionRisk,
    ActionRule,
    ActionType,
    InMemoryActionAuditRecorder,
)
from sentinel.security.approval import SQLiteApprovalService
from sentinel.security.audit import SQLiteActionAuditRecorder
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.service import SecurityService


class FakeProvider(ReasoningProvider):
    provider_id = "test-provider"
    endpoint = "https://provider.example/v1/chat/completions"
    model = "test-model"
    configuration_revision = "revision-1"

    def __init__(self, response: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, tuple[ReasoningEvidence, ...]]] = []
        self.response = response or {
            "answer": "Safe answer.",
            "steps": [],
            "assumptions": [],
            "requires_confirmation": False,
        }

    def generate(
        self,
        question: str,
        evidence: tuple[ReasoningEvidence, ...],
    ) -> dict[str, Any]:
        self.calls.append((question, evidence))
        return self.response


class FailingStartAudit(SQLiteActionAuditRecorder):
    def record(self, event: ActionAuditEvent) -> None:
        if event.phase == "execution_started":
            raise OSError("audit unavailable")
        super().record(event)


class FailingOutcomeAudit(SQLiteActionAuditRecorder):
    def record(self, event: ActionAuditEvent) -> None:
        if event.phase == "completed":
            raise OSError("audit unavailable after transmission")
        super().record(event)


def _rule(*, risk: ActionRisk = ActionRisk.LOW) -> ActionRule:
    return ActionRule(
        action_type=ActionType.PROVIDER,
        operation="reasoning:test-provider@1",
        risk=risk,
        resource=FakeProvider.endpoint,
        permission=Permission.EXECUTE,
        argument_schema={
            "type": "object",
            "required": [
                "provider",
                "model",
                "configuration_revision",
                "disclosure_scope",
                "request_fingerprint",
                "evidence_count",
                "correlation_id",
            ],
            "properties": {
                "provider": {"const": "test-provider"},
                "model": {"const": "test-model"},
                "configuration_revision": {"const": "revision-1"},
                "disclosure_scope": {"const": "private_user_input"},
                "request_fingerprint": {"type": "string", "minLength": 64},
                "evidence_count": {"const": 0},
                "correlation_id": {"type": "string", "minLength": 1},
            },
            "additionalProperties": False,
        },
    )


def _fixture(
    tmp_path: Path,
    *,
    risk: ActionRisk = ActionRisk.LOW,
    permitted: bool = True,
    durable: bool = True,
    approval_verifier: Any = None,
    audit: SQLiteActionAuditRecorder | None = None,
) -> tuple[
    BrainRuntimeService,
    FakeProvider,
    SecurityService,
    SecurityIdentity,
    str,
    Any,
]:
    recorder = audit or (
        SQLiteActionAuditRecorder(tmp_path / "action-audit.sqlite3")
        if durable
        else InMemoryActionAuditRecorder()
    )
    security = SecurityService(audit_recorder=recorder)
    permissions = {Permission.APPROVE}
    if permitted:
        permissions.add(Permission.EXECUTE)
    security.grant(Role.USER, permissions)
    identity = SecurityIdentity("brain-principal", "Brain User", {Role.USER})
    credentials = SecurityCredentials("brain-user", "brain-secret")
    security.register_identity(identity, credentials)
    session = security.create_session(credentials)
    assert session is not None
    provider = FakeProvider()
    policy = ActionPolicy(
        security.security_manager,
        (_rule(risk=risk),),
        audit_recorder=recorder,
        approval_verifier=approval_verifier,
    )
    service = BrainRuntimeService(
        provider,
        security_service=security,
        action_policy=policy,
    )
    return service, provider, security, identity, session.token, recorder


def test_live_session_authorizes_exact_provider_request_and_audits(
    tmp_path: Path,
) -> None:
    service, provider, _security, identity, token, audit = _fixture(tmp_path)

    result = service.reason(
        "private question",
        session_token=token,
        correlation_id="corr-provider-1",
    )

    assert result.answer == "Safe answer."
    assert provider.calls == [("private question", ())]
    events = [event for event in audit.events if event.action_type == "provider"]
    assert [event.phase for event in events] == [
        "authorized",
        "admission_authorized",
        "execution_started",
        "completed",
    ]
    assert all(event.principal_id == identity.id for event in events)
    assert all(event.correlation_id == "corr-provider-1" for event in events)
    assert all(event.resource == FakeProvider.endpoint for event in events)


def test_legacy_runtime_call_without_session_is_denied(tmp_path: Path) -> None:
    service, provider, _security, _identity, _token, _audit = _fixture(tmp_path)

    with pytest.raises(ActionPolicyError, match="active authenticated session"):
        service.reason("Legacy unauthenticated request")

    assert provider.calls == []


@pytest.mark.parametrize("session_state", ["expired", "revoked", "forged"])
def test_invalid_session_context_never_reaches_provider(
    tmp_path: Path,
    session_state: str,
) -> None:
    service, provider, security, _identity, token, _audit = _fixture(tmp_path)
    if session_state == "expired":
        # Replace the fixture token with a short-lived trusted session.
        security.revoke_session(token)
        credentials = SecurityCredentials("brain-user", "brain-secret")
        short = security.create_session(credentials, ttl_seconds=0.01)
        assert short is not None
        token = short.token
        time.sleep(0.03)
    elif session_state == "revoked":
        security.revoke_session(token)
    else:
        token = "fabricated-session.secret"

    with pytest.raises(ActionPolicyError, match="active authenticated session"):
        service.reason("Question", session_token=token)
    assert provider.calls == []


def test_session_revoked_before_atomic_admission_prevents_provider_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, provider, security, _identity, token, _audit = _fixture(tmp_path)
    policy = service._action_policy
    assert policy is not None
    consume = policy.consume_receipt

    def revoke_before_consume(
        receipt: Any,
        identity: SecurityIdentity,
        action: Any,
        *,
        on_admitted: Any = None,
    ) -> bool:
        assert security.revoke_session(token)
        return consume(
            receipt,
            identity,
            action,
            on_admitted=on_admitted,
        )

    monkeypatch.setattr(policy, "consume_receipt", revoke_before_consume)

    with pytest.raises(ActionPolicyError, match="no longer valid"):
        service.reason("Question", session_token=token)

    assert provider.calls == []


def test_arbitrary_identity_object_is_not_an_authentication_proof(
    tmp_path: Path,
) -> None:
    service, provider, _security, identity, _token, _audit = _fixture(tmp_path)

    with pytest.raises(ActionPolicyError, match="active authenticated session"):
        service.reason("Question", session_token=identity)  # type: ignore[arg-type]
    assert provider.calls == []


def test_missing_session_resolver_policy_or_durable_audit_fails_closed(
    tmp_path: Path,
) -> None:
    provider = FakeProvider()
    missing_resolver = BrainRuntimeService(provider)
    with pytest.raises(ActionPolicyError, match="not configured"):
        missing_resolver.reason("Question", session_token="not-a-session")

    no_policy, no_policy_provider, security, _identity, token, _audit = _fixture(
        tmp_path / "no-policy"
    )
    no_policy._action_policy = None
    with pytest.raises(ActionPolicyError, match="not configured"):
        no_policy.reason("Question", session_token=token)
    assert no_policy_provider.calls == []

    no_durable, no_durable_provider, _security, _identity, token, _audit = _fixture(
        tmp_path / "in-memory", durable=False
    )
    with pytest.raises(ActionPolicyError, match="Durable"):
        no_durable.reason("Question", session_token=token)
    assert no_durable_provider.calls == []
    assert security is not None


def test_missing_execute_permission_denies_before_provider(tmp_path: Path) -> None:
    service, provider, _security, _identity, token, audit = _fixture(
        tmp_path, permitted=False
    )

    with pytest.raises(ActionPolicyError, match="lacks the required permission"):
        service.reason("Question", session_token=token)

    assert provider.calls == []
    assert any(
        event.phase == "denied" and event.action_type == "provider"
        for event in audit.events
    )


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("provider_id", "other-provider", "No matching action rule"),
        ("endpoint", "https://other.example/v1", "No matching action rule"),
        ("model", "other-model", "schema"),
        ("configuration_revision", "revision-changed", "schema"),
    ],
)
def test_provider_configuration_mismatch_is_denied(
    tmp_path: Path,
    field: str,
    value: str,
    reason: str,
) -> None:
    service, provider, _security, _identity, token, _audit = _fixture(tmp_path)
    setattr(provider, field, value)

    with pytest.raises(ActionPolicyError, match=reason):
        service.reason("Question", session_token=token)

    assert provider.calls == []


def test_private_evidence_is_never_forwarded_from_caller_owned_lists(
    tmp_path: Path,
) -> None:
    service, provider, _security, _identity, token, _audit = _fixture(tmp_path)

    with pytest.raises(ActionPolicyError, match="cannot be disclosed"):
        service.reason(
            "Question",
            session_token=token,
            memories=["private memory contents"],
        )
    assert provider.calls == []


def test_pre_send_audit_failure_prevents_provider_request(tmp_path: Path) -> None:
    audit = FailingStartAudit(tmp_path / "audit-failure.sqlite3")
    service, provider, _security, _identity, token, _audit = _fixture(
        tmp_path,
        audit=audit,
    )

    with pytest.raises(ActionPolicyError, match="start audit recording failed"):
        service.reason("Question", session_token=token)

    assert provider.calls == []


def test_audit_contains_no_prompt_evidence_or_secret(tmp_path: Path) -> None:
    service, provider, _security, _identity, token, audit = _fixture(tmp_path)
    prompt = "unique-private-prompt-value"
    service.reason(prompt, session_token=token)

    assert provider.calls == [(prompt, ())]
    assert prompt.encode() not in audit.database.read_bytes()
    assert b"brain-secret" not in audit.database.read_bytes()
    assert all(prompt not in repr(event) for event in audit.events)


def test_model_output_cannot_authorize_or_execute_operations(tmp_path: Path) -> None:
    service, provider, _security, _identity, token, _audit = _fixture(tmp_path)
    provider.response = {
        "answer": "Done.",
        "steps": [],
        "assumptions": [],
        "requires_confirmation": False,
        "authorize": True,
        "operation": "execute:dangerous",
    }

    result = service.reason("Question", session_token=token)

    assert result.answer == "Done."
    assert provider.calls == [("Question", ())]
    assert not hasattr(result, "authorize")


def test_provider_failure_is_audited_as_failed_after_start(tmp_path: Path) -> None:
    service, provider, _security, _identity, token, audit = _fixture(tmp_path)

    def fail(question: str, evidence: tuple[ReasoningEvidence, ...]) -> dict[str, Any]:
        provider.calls.append((question, evidence))
        raise RuntimeError("sanitized test provider failure")

    provider.generate = fail  # type: ignore[method-assign]
    with pytest.raises(ReasoningProviderError, match="invocation failed") as error:
        service.reason("Question", session_token=token)
    assert "sanitized test provider failure" not in str(error.value)

    events = [event for event in audit.events if event.action_type == "provider"]
    assert [event.phase for event in events] == [
        "authorized",
        "admission_authorized",
        "execution_started",
        "failed",
    ]
    assert events[-1].detail == "execution_failed"


def test_outcome_audit_failure_reports_possible_transmission(tmp_path: Path) -> None:
    audit = FailingOutcomeAudit(tmp_path / "outcome-audit.sqlite3")
    service, provider, _security, _identity, token, _audit = _fixture(
        tmp_path,
        audit=audit,
    )

    with pytest.raises(ActionPolicyError, match="side effect may have occurred"):
        service.reason("Question", session_token=token)

    assert provider.calls == [("Question", ())]


def test_high_risk_approval_is_bound_and_one_use(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sentinel.security.approval as approval_module

    class ControlledDateTime(datetime):
        offset = timedelta()

        @classmethod
        def now(cls, tz: Any = None) -> ControlledDateTime:
            return super().now(tz) + cls.offset

    monkeypatch.setattr(approval_module, "datetime", ControlledDateTime)
    audit = SQLiteActionAuditRecorder(tmp_path / "approval-audit.sqlite3")
    security = SecurityService(audit_recorder=audit)
    security.grant(Role.USER, {Permission.EXECUTE, Permission.APPROVE})
    owner = SecurityIdentity("owner", "Owner", {Role.USER})
    owner_credentials = SecurityCredentials("owner", "owner-secret")
    security.register_identity(owner, owner_credentials)
    owner_session = security.create_session(owner_credentials)
    approver = SecurityIdentity("approver", "Approver", {Role.USER})
    approver_credentials = SecurityCredentials("approver", "approver-secret")
    security.register_identity(approver, approver_credentials)
    approval_service = SQLiteApprovalService(
        audit.database,
        security.security_manager,
        audit,
    )
    provider = FakeProvider()
    policy = ActionPolicy(
        security.security_manager,
        (_rule(risk=ActionRisk.HIGH),),
        audit_recorder=audit,
        approval_verifier=approval_service,
    )
    service = BrainRuntimeService(
        provider,
        security_service=security,
        action_policy=policy,
    )
    assert owner_session is not None
    correlation_id = "approval-correlation"
    approval = service.request_approval(
        "Approved question",
        session_token=owner_session.token,
        correlation_id=correlation_id,
    )
    approval_service.decide(approval.approval_id, approver, approved=True)

    with pytest.raises(ActionPolicyError, match="approval"):
        service.reason(
            "Approved question",
            session_token=owner_session.token,
            correlation_id="different-correlation",
            approval=approval,
        )
    with pytest.raises(ActionPolicyError, match="approval"):
        service.reason(
            "Different question",
            session_token=owner_session.token,
            correlation_id=correlation_id,
            approval=approval,
        )
    assert provider.calls == []

    service.reason(
        "Approved question",
        session_token=owner_session.token,
        correlation_id=correlation_id,
        approval=approval,
    )
    with pytest.raises(ActionPolicyError, match="approval"):
        service.reason(
            "Approved question",
            session_token=owner_session.token,
            correlation_id=correlation_id,
            approval=approval,
        )
    assert len(provider.calls) == 1

    expiring = service.request_approval(
        "Expiring question",
        session_token=owner_session.token,
        correlation_id="expiring-correlation",
        ttl_seconds=10,
    )
    approval_service.decide(expiring.approval_id, approver, approved=True)
    ControlledDateTime.offset = timedelta(seconds=11)
    with pytest.raises(ActionPolicyError, match="approval"):
        service.reason(
            "Expiring question",
            session_token=owner_session.token,
            correlation_id="expiring-correlation",
            approval=expiring,
        )
    assert len(provider.calls) == 1


def test_action_policy_rejects_model_origin_provider_action(tmp_path: Path) -> None:
    from sentinel.brain.reasoning import PreparedReasoning
    from sentinel.brain.runtime import _provider_action
    from sentinel.security.action_policy import ActionOrigin

    _service, _provider, security, identity, _token, audit = _fixture(tmp_path)
    policy = ActionPolicy(
        security.security_manager,
        (_rule(),),
        audit_recorder=audit,
    )
    prepared = PreparedReasoning("Question", ())
    action = _provider_action(
        identity.id,
        prepared,
        provider_id=FakeProvider.provider_id,
        endpoint=FakeProvider.endpoint,
        model=FakeProvider.model,
        configuration_revision=FakeProvider.configuration_revision,
        correlation_id="model-origin-correlation",
    )
    model_action = type(action)(
        principal_id=action.principal_id,
        action_type=action.action_type,
        operation=action.operation,
        resource=action.resource,
        arguments=action.arguments,
        origin=ActionOrigin.MODEL,
        correlation_id=action.correlation_id,
    )

    with pytest.raises(ActionPolicyError, match="Model-proposed"):
        policy.authorize(identity, model_action)
