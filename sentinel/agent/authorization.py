"""Deny-by-default authorization helper for agent step proposals."""

from __future__ import annotations

from dataclasses import dataclass

from sentinel.agent.contracts import AgentStep
from sentinel.security.action_policy import ActionApproval, ActionPolicy, ActionType, ProposedAction
from sentinel.security.identity import SecurityIdentity


@dataclass(frozen=True, slots=True)
class AgentStepPolicyPreview:
    """Immutable policy decision for one exact agent step."""

    allowed_by_preview: bool
    approval_required: bool
    reason: str | None = None


class AgentStepAuthorizer:
    """Preview an exact agent action against the configured policy.

    A positive preview is not an execution grant. The actual orchestration
    boundary must still perform normal authorization and consume its one-use
    execution admission receipt.
    """

    def __init__(self, policy: ActionPolicy) -> None:
        if not isinstance(policy, ActionPolicy):
            raise TypeError("policy must be an ActionPolicy")
        self._policy = policy

    def preview_step(
        self,
        step: AgentStep,
        *,
        identity: SecurityIdentity,
        operation: str,
        resource: str | None = None,
    ) -> AgentStepPolicyPreview:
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
            return AgentStepPolicyPreview(
                allowed_by_preview=False,
                approval_required=preview.approval_required,
                reason=preview.reason or "Action policy denied the agent step.",
            )
        return AgentStepPolicyPreview(
            allowed_by_preview=preview.executable_without_approval,
            approval_required=preview.approval_required,
            reason=(
                None
                if preview.executable_without_approval
                else "Approval required; preview does not grant execution authority."
            ),
        )
