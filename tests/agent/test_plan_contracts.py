from __future__ import annotations

import pytest

from sentinel.agent.contracts import AgentPlan, AgentStep


def test_step_accepts_valid_data() -> None:
    step = AgentStep(
        step_id="step-1",
        description="Read the report",
        capability_id="report_reader",
        arguments={"path": "report.txt"},
    )

    assert step.step_id == "step-1"
    assert step.capability_id == "report_reader"
    assert step.arguments["path"] == "report.txt"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("step_id", ""),
        ("description", " "),
        ("capability_id", ""),
    ],
)
def test_step_rejects_empty_fields(field: str, value: str) -> None:
    values: dict[str, object] = {
        "step_id": "step-1",
        "description": "Read report",
        "capability_id": "report_reader",
        "arguments": {},
    }
    values[field] = value

    with pytest.raises(ValueError):
        AgentStep(**values)  # type: ignore[arg-type]


def test_step_rejects_non_mapping_arguments() -> None:
    with pytest.raises(ValueError):
        AgentStep(
            step_id="step-1",
            description="Read report",
            capability_id="report_reader",
            arguments=[],
        )


def test_step_arguments_are_defensively_copied() -> None:
    original = {"items": [1, 2], "nested": {"enabled": True}}

    step = AgentStep(
        step_id="step-1",
        description="Process data",
        capability_id="processor",
        arguments=original,
    )

    original["items"].append(3)
    original["nested"]["enabled"] = False

    assert step.arguments["items"] == (1, 2)
    assert step.arguments["nested"]["enabled"] is True


def test_step_arguments_are_immutable() -> None:
    step = AgentStep(
        step_id="step-1",
        description="Read report",
        capability_id="report_reader",
        arguments={"path": "report.txt"},
    )

    with pytest.raises(TypeError):
        step.arguments["path"] = "other.txt"  # type: ignore[index]


def test_step_rejects_non_string_argument_keys() -> None:
    with pytest.raises(ValueError):
        AgentStep(
            step_id="step-1",
            description="Process data",
            capability_id="processor",
            arguments={1: "invalid"},
        )


def test_step_rejects_unsupported_argument_values() -> None:
    with pytest.raises(ValueError):
        AgentStep(
            step_id="step-1",
            description="Process data",
            capability_id="processor",
            arguments={"unsupported": object()},
        )


def test_plan_accepts_valid_steps() -> None:
    step1 = AgentStep(
        step_id="step-1",
        description="Read data",
        capability_id="reader",
        arguments={},
    )
    step2 = AgentStep(
        step_id="step-2",
        description="Analyze data",
        capability_id="analyzer",
        arguments={"mode": "basic"},
    )

    plan = AgentPlan(
        plan_id="plan-1",
        goal_id="goal-1",
        steps=(step1, step2),
    )

    assert plan.plan_id == "plan-1"
    assert plan.goal_id == "goal-1"
    assert len(plan.steps) == 2
    assert plan.steps[0] is step1


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("plan_id", ""),
        ("goal_id", ""),
    ],
)
def test_plan_rejects_empty_identifiers(
    field: str,
    value: str,
) -> None:
    step = AgentStep(
        step_id="step-1",
        description="Read data",
        capability_id="reader",
        arguments={},
    )

    values: dict[str, object] = {
        "plan_id": "plan-1",
        "goal_id": "goal-1",
        "steps": (step,),
    }
    values[field] = value

    with pytest.raises(ValueError):
        AgentPlan(**values)  # type: ignore[arg-type]


def test_plan_rejects_empty_steps() -> None:
    with pytest.raises(ValueError):
        AgentPlan(
            plan_id="plan-1",
            goal_id="goal-1",
            steps=(),
        )


def test_plan_rejects_duplicate_step_ids() -> None:
    step1 = AgentStep(
        step_id="step-1",
        description="First",
        capability_id="reader",
        arguments={},
    )
    step2 = AgentStep(
        step_id="step-1",
        description="Second",
        capability_id="analyzer",
        arguments={},
    )

    with pytest.raises(ValueError):
        AgentPlan(
            plan_id="plan-1",
            goal_id="goal-1",
            steps=(step1, step2),
        )


def test_plan_rejects_invalid_step_types() -> None:
    with pytest.raises(ValueError):
        AgentPlan(
            plan_id="plan-1",
            goal_id="goal-1",
            steps=(object(),),  # type: ignore[arg-type]
        )


def test_plan_steps_are_immutable() -> None:
    step = AgentStep(
        step_id="step-1",
        description="Read data",
        capability_id="reader",
        arguments={},
    )
    plan = AgentPlan(
        plan_id="plan-1",
        goal_id="goal-1",
        steps=(step,),
    )

    with pytest.raises(AttributeError):
        plan.steps = ()  # type: ignore[misc]
