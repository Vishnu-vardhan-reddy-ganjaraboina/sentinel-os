from __future__ import annotations

import pytest

from sentinel.agent.authorization import AgentStepAuthorizer
from sentinel.agent.contracts import AgentStep
from sentinel.security.action_policy import ActionRisk, ActionRule, ActionType
from tests.security_fixtures import identity, policy_for


def test_agent_step_preview_allows_exact_low_risk_rule_without_granting_execution():
    policy = policy_for(
        ActionRule(
            ActionType.CAPABILITY,
            "capability:system.echo",
            risk=ActionRisk.LOW,
        )
    )
    authorizer = AgentStepAuthorizer(policy)
    step = AgentStep(
        "step.echo",
        "Echo a message",
        "system.echo",
        {"message": "hello"},
    )

    result = authorizer.preview_step(
        step,
        identity=identity,
        operation="capability:system.echo",
    )

    assert result.allowed_by_preview is True
    assert result.approval_required is False
    assert result.reason is None


def test_agent_step_preview_denies_unconfigured_capability():
    authorizer = AgentStepAuthorizer(policy_for())
    step = AgentStep("step.unknown", "Unknown", "system.unknown", {})

    result = authorizer.preview_step(
        step,
        identity=identity,
        operation="capability:system.unknown",
    )

    assert result.allowed_by_preview is False
    assert "No matching action rule" in (result.reason or "")


def test_agent_step_preview_requires_registered_identity():
    authorizer = AgentStepAuthorizer(policy_for())
    step = AgentStep("step.unknown", "Unknown", "system.unknown", {})

    with pytest.raises(TypeError, match="SecurityIdentity"):
        authorizer.preview_step(
            step,
            identity=object(),  # type: ignore[arg-type]
            operation="capability:system.unknown",
        )
