"""Public adapter from Agent Core to Sentinel orchestration."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sentinel.agent.contracts import AgentStep
from sentinel.agent.lifecycle import PreGrantCorrelation
from sentinel.orchestration.models import OrchestrationRequest, OrchestrationResult
from sentinel.orchestration.service import OrchestrationService
from sentinel.security.action_policy import ActionApproval
from sentinel.security.identity import SecurityIdentity


class AgentExecutionAdapter:
    """Dispatch Agent steps through the public orchestration service."""

    def __init__(
        self,
        orchestration: OrchestrationService,
    ) -> None:
        if not isinstance(orchestration, OrchestrationService):
            raise TypeError(
                "orchestration must be an OrchestrationService"
            )
        self._orchestration = orchestration

    def execute_step(
        self,
        step: AgentStep,
        *,
        request_id: str,
        identity: SecurityIdentity | None = None,
        context: Mapping[str, Any] | None = None,
        action_approval: ActionApproval | None = None,
        pre_grant_correlation: PreGrantCorrelation | None = None,
    ) -> OrchestrationResult:
        """Dispatch one validated Agent step and verify its result envelope."""

        if not isinstance(step, AgentStep):
            raise TypeError("step must be an AgentStep")

        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("request_id must be a non-empty string")

        if context is not None and not isinstance(context, Mapping):
            raise TypeError("context must be a mapping")
        if pre_grant_correlation is not None and not isinstance(
            pre_grant_correlation, PreGrantCorrelation
        ):
            raise TypeError(
                "pre_grant_correlation must be a PreGrantCorrelation or None"
            )

        dispatch_context = dict(context or {})

        # Agent-controlled step data takes precedence over caller context.
        dispatch_context["capability_id"] = step.capability_id
        dispatch_context["capability_arguments"] = dict(step.arguments)

        dispatch_context["agent"] = {
            "step_id": step.step_id,
            "step_description": step.description,
        }

        request = OrchestrationRequest(
            request_id=request_id,
            input=step.description,
            context=dispatch_context,
            action_approval=action_approval,
            metadata=pre_grant_correlation,
        )

        result = self._orchestration.execute(
            request,
            identity=identity,
        )

        if not isinstance(result, OrchestrationResult):
            raise TypeError("orchestration must return an OrchestrationResult")

        if result.request_id != request_id:
            raise ValueError("orchestration result request_id mismatch")

        return result
