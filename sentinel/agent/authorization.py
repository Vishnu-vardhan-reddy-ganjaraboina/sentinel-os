"""Deny-by-default authorization helper for agent step proposals."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from sentinel.agent.contracts import AgentStep
from sentinel.security.action_policy import ActionApproval, ActionPolicy, ActionType, ProposedAction
from sentinel.security.identity import SecurityIdentity


@dataclass(frozen=True, slots=True)
class AgentStepAdmission:
    """Immutable policy decision for one exact agent step."""

    admitted: bool
    approval_required: bool
    reason: str | None = None
    approval: ActionApproval | None = None


class AgentStepAuthorizer:
    """Require trusted identity and ActionPolicy approval before agent execution.

    This helper creates an exact action proposal. It never treats an agent
    plan, model output, or capability identifier as execution authority.
    """

    def __init__(self, policy: ActionPolicy) -> None:
        if not isinstance(policy, ActionPolicy):
            raise TypeError("policy must be an ActionPolicy")
        self._policy = policy

    def request_admission(
        self,
        step: AgentStep,
        *,
        identity: SecurityIdentity,
        operation: str,
        resource: str | None = None,
        origin: object = None,
    ) -> AgentStepAdmission:
        if not isinstance(step, AgentStep):
            raise TypeError("step must be an AgentStep")
        if not isinstance(identity, SecurityIdentity):
            raise TypeError("identity must be a SecurityIdentity")
        if not isinstance(operation, str) or not operation.strip():
            raise ValueError("operation must be a non-empty string")

        # The action fingerprint includes the exact immutable step arguments.
        action = ProposedAction(
            principal_id=identity.id,
            action_type=ActionType.CAPABILITY,
            operation=operation,
            resource=resource or step.capability_id,
            arguments={
                "step_id": step.step_id,
                "description": step.description,
                "capability_id": step.capability_id,
                "arguments": dict(step.arguments),
            },
        )
        preview = self._policy.preview(identity, action)
        if not preview.matched or not preview.permission_granted:
            return AgentStepAdmission(
                admitted=False,
                approval_required=preview.approval_required,
                reason=preview.reason or "Action policy denied the agent step.",
            )
        return AgentStepAdmission(
            admitted=preview.executable_without_approval,
            approval_required=preview.approval_required,
            reason=None if preview.executable_without_approval else "Approval required.",
        )
