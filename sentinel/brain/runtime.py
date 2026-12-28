"""Kernel runtime service for authenticated, audited model reasoning."""

from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import uuid4

from sentinel.brain.providers import ReasoningProviderError
from sentinel.brain.reasoning import (
    EvidenceGroundedReasoner,
    PreparedReasoning,
    ReasoningProvider,
    ReasoningResult,
)
from sentinel.kernel.service import Service
from sentinel.security.action_policy import (
    ActionApproval,
    ActionOrigin,
    ActionPolicy,
    ActionPolicyError,
    ActionType,
    ProposedAction,
)
from sentinel.security.audit import SQLiteActionAuditRecorder
from sentinel.security.service import SecurityService


class BrainRuntimeService(Service):
    """Expose proposal-only reasoning through Sentinel's security boundary.

    Provider calls require a live session token, an explicit matching action
    rule, and durable action auditing. The underlying reasoner remains usable
    directly for local validation and non-runtime integrations.
    """

    def __init__(
        self,
        provider: ReasoningProvider | None = None,
        *,
        security_service: SecurityService | None = None,
        action_policy: ActionPolicy | None = None,
    ) -> None:
        super().__init__("brain", dependencies=("memory", "knowledge"))
        if provider is not None and not isinstance(provider, ReasoningProvider):
            raise TypeError("provider must implement ReasoningProvider or be None")
        if security_service is not None and not isinstance(
            security_service, SecurityService
        ):
            raise TypeError("security_service must be a SecurityService or None")
        if action_policy is not None and not isinstance(action_policy, ActionPolicy):
            raise TypeError("action_policy must be an ActionPolicy or None")
        if (
            security_service is not None
            and action_policy is not None
            and security_service.security_manager is not action_policy.security
        ):
            raise ValueError("SecurityService and ActionPolicy must share a manager")
        self._provider = provider
        self._reasoner = (
            EvidenceGroundedReasoner(provider) if provider is not None else None
        )
        self._security_service = security_service
        self._action_policy = action_policy
        self._initialized = False

    @property
    def enabled(self) -> bool:
        """Whether a model provider was explicitly configured."""
        return self._reasoner is not None

    def reason(
        self,
        question: str,
        *,
        session_token: str | None = None,
        approval: ActionApproval | None = None,
        correlation_id: str | None = None,
        memories: list[Any] | None = None,
        knowledge: list[Any] | None = None,
    ) -> ReasoningResult:
        """Return a validated answer after authenticated provider admission.

        Runtime-originated evidence is rejected until it can be fetched and
        ownership-checked through trusted memory/knowledge services. Callers
        may still use EvidenceGroundedReasoner directly for non-runtime work.
        """
        if self._reasoner is None or self._provider is None:
            raise RuntimeError("Brain reasoning is not configured.")
        if memories or knowledge:
            raise ActionPolicyError(
                "Caller-supplied memory or knowledge cannot be disclosed to a provider."
            )
        security = self._security_service
        policy = self._action_policy
        if security is None or policy is None:
            raise ActionPolicyError(
                "Authenticated provider invocation is not configured."
            )
        if not isinstance(policy.audit_recorder, SQLiteActionAuditRecorder):
            raise ActionPolicyError(
                "Durable provider invocation auditing is required."
            )
        if not isinstance(session_token, str) or not session_token:
            raise ActionPolicyError("An active authenticated session is required.")

        try:
            session = security.resolve_session(session_token)
        except Exception as exc:
            raise ActionPolicyError(
                "Authenticated session could not be resolved."
            ) from exc
        if session is None or not security.is_active_session(session):
            raise ActionPolicyError("An active authenticated session is required.")

        prepared = self._reasoner.prepare(question)
        resolved_correlation_id = _correlation_id(correlation_id)
        provider_id = _required_provider_field(self._provider, "provider_id")
        endpoint = _required_provider_field(self._provider, "endpoint")
        model = _required_provider_field(self._provider, "model")
        revision = _required_provider_field(self._provider, "configuration_revision")
        action = _provider_action(
            session.identity.id,
            prepared,
            provider_id=provider_id,
            endpoint=endpoint,
            model=model,
            configuration_revision=revision,
            correlation_id=resolved_correlation_id,
        )

        receipt = policy.authorize_and_issue_receipt(
            session.identity,
            action,
            approval=approval,
        )
        admitted = policy.consume_receipt(
            receipt,
            session.identity,
            action,
            on_admitted=lambda: security.is_active_session(session),
        )
        if not admitted:
            policy.record_outcome(
                session.identity,
                action,
                succeeded=False,
                detail="authorization_revoked_before_admission",
                approval=approval,
            )
            raise ActionPolicyError(
                "Session or permission is no longer valid at provider admission."
            )
        policy.record_execution_started(
            session.identity,
            action,
            approval=approval,
        )
        try:
            raw = self._provider.generate(prepared.question, prepared.evidence)
            result = self._reasoner.validate(prepared, raw)
        except Exception as exc:
            policy.record_outcome(
                session.identity,
                action,
                succeeded=False,
                detail="execution_failed",
                approval=approval,
            )
            if isinstance(exc, ReasoningProviderError):
                raise
            raise ReasoningProviderError(
                "Reasoning provider invocation failed."
            ) from None
        policy.record_outcome(
            session.identity,
            action,
            succeeded=True,
            detail="completed",
            approval=approval,
        )
        return result

    def request_approval(
        self,
        question: str,
        *,
        session_token: str,
        correlation_id: str,
        ttl_seconds: float = 300,
    ) -> ActionApproval:
        """Request approval for this exact private provider invocation.

        The caller must pass the same correlation ID and input to ``reason``
        after a trusted approver has approved the returned reference.
        """
        if self._reasoner is None or self._provider is None:
            raise RuntimeError("Brain reasoning is not configured.")
        if self._security_service is None or self._action_policy is None:
            raise ActionPolicyError(
                "Authenticated provider invocation is not configured."
            )
        if not isinstance(
            self._action_policy.audit_recorder, SQLiteActionAuditRecorder
        ):
            raise ActionPolicyError(
                "Durable provider invocation auditing is required."
            )
        if not isinstance(session_token, str) or not session_token:
            raise ActionPolicyError("An active authenticated session is required.")
        resolved_correlation_id = _correlation_id(correlation_id)
        try:
            session = self._security_service.resolve_session(session_token)
        except Exception as exc:
            raise ActionPolicyError(
                "Authenticated session could not be resolved."
            ) from exc
        if session is None or not self._security_service.is_active_session(session):
            raise ActionPolicyError("An active authenticated session is required.")
        prepared = self._reasoner.prepare(question)
        action = _provider_action(
            session.identity.id,
            prepared,
            provider_id=_required_provider_field(self._provider, "provider_id"),
            endpoint=_required_provider_field(self._provider, "endpoint"),
            model=_required_provider_field(self._provider, "model"),
            configuration_revision=_required_provider_field(
                self._provider, "configuration_revision"
            ),
            correlation_id=resolved_correlation_id,
        )
        return self._action_policy.request_approval(
            session.identity,
            action,
            ttl_seconds=ttl_seconds,
        )

    def initialize(self) -> None:
        self._initialized = True

    def shutdown(self) -> None:
        self._initialized = False

    def health(self) -> dict[str, bool]:
        return {"healthy": self._initialized, "reasoning_enabled": self.enabled}


def _required_provider_field(provider: ReasoningProvider, name: str) -> str:
    value = getattr(provider, name, None)
    if not isinstance(value, str) or not value.strip():
        raise ActionPolicyError("Provider invocation metadata is incomplete.")
    return value.strip()


def _provider_action(
    principal_id: str,
    prepared: PreparedReasoning,
    *,
    provider_id: str,
    endpoint: str,
    model: str,
    configuration_revision: str,
    correlation_id: str,
) -> ProposedAction:
    normalized = json.dumps(
        {
            "question": prepared.question,
            "evidence": [
                {
                    "source": item.source,
                    "content": item.content,
                    "reference": item.reference,
                }
                for item in prepared.evidence
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    arguments: dict[str, object] = {
        "provider": provider_id,
        "model": model,
        "configuration_revision": configuration_revision,
        "disclosure_scope": "private_user_input",
        "request_fingerprint": hashlib.sha256(normalized).hexdigest(),
        "evidence_count": len(prepared.evidence),
        "correlation_id": correlation_id,
    }
    return ProposedAction(
        principal_id=principal_id,
        action_type=ActionType.PROVIDER,
        operation=f"reasoning:{provider_id}@1",
        resource=endpoint,
        origin=ActionOrigin.USER,
        arguments=arguments,
        correlation_id=correlation_id,
    )


def _correlation_id(value: str | None) -> str:
    if value is None:
        return uuid4().hex
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ValueError(
            "correlation_id must be a non-empty string of at most 128 chars"
        )
    return value.strip()
