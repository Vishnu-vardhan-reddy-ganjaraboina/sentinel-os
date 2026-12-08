import pytest

from sentinel.agent.contracts import (
    AgentObservation,
    GoalEvaluation,
    GoalEvaluationStatus,
)


def test_observation_accepts_valid_data() -> None:
    observation = AgentObservation(
        observation_id="obs-1",
        goal_id="goal-1",
        plan_id="plan-1",
        iteration=1,
        summary="Step completed",
        evidence={"result": "success"},
        completed_step_ids=("step-1",),
    )

    assert observation.observation_id == "obs-1"
    assert observation.goal_id == "goal-1"
    assert observation.plan_id == "plan-1"
    assert observation.iteration == 1
    assert observation.completed_step_ids == ("step-1",)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("observation_id", ""),
        ("goal_id", ""),
        ("plan_id", ""),
        ("summary", " "),
    ],
)
def test_observation_rejects_empty_fields(
    field: str,
    value: str,
) -> None:
    data: dict[str, object] = {
        "observation_id": "obs-1",
        "goal_id": "goal-1",
        "plan_id": "plan-1",
        "iteration": 1,
        "summary": "Observed result",
        "evidence": {},
        "completed_step_ids": (),
    }
    data[field] = value

    with pytest.raises(ValueError):
        AgentObservation(**data)  # type: ignore[arg-type]


@pytest.mark.parametrize("iteration", [0, -1, True, 1.5])
def test_observation_rejects_invalid_iteration(
    iteration: object,
) -> None:
    with pytest.raises(ValueError):
        AgentObservation(
            observation_id="obs-1",
            goal_id="goal-1",
            plan_id="plan-1",
            iteration=iteration,  # type: ignore[arg-type]
            summary="Observed result",
            evidence={},
        )


def test_observation_evidence_is_immutable() -> None:
    original = {"result": {"items": [1, 2]}}

    observation = AgentObservation(
        observation_id="obs-1",
        goal_id="goal-1",
        plan_id="plan-1",
        iteration=1,
        summary="Observed result",
        evidence=original,
    )

    original["result"]["items"].append(3)

    assert observation.evidence["result"]["items"] == (1, 2)


def test_observation_evidence_cannot_be_mutated() -> None:
    observation = AgentObservation(
        observation_id="obs-1",
        goal_id="goal-1",
        plan_id="plan-1",
        iteration=1,
        summary="Observed result",
        evidence={"result": "success"},
    )

    with pytest.raises(TypeError):
        observation.evidence["result"] = "changed"


def test_observation_step_ids_are_immutable() -> None:
    observation = AgentObservation(
        observation_id="obs-1",
        goal_id="goal-1",
        plan_id="plan-1",
        iteration=1,
        summary="Observed result",
        evidence={},
        completed_step_ids=["step-1"],  # type: ignore[arg-type]
    )

    assert observation.completed_step_ids == ("step-1",)


def test_observation_rejects_duplicate_step_ids() -> None:
    with pytest.raises(ValueError):
        AgentObservation(
            observation_id="obs-1",
            goal_id="goal-1",
            plan_id="plan-1",
            iteration=1,
            summary="Observed result",
            evidence={},
            completed_step_ids=("step-1", "step-1"),
        )


def test_observation_rejects_step_id_overlap() -> None:
    with pytest.raises(ValueError):
        AgentObservation(
            observation_id="obs-1",
            goal_id="goal-1",
            plan_id="plan-1",
            iteration=1,
            summary="Observed result",
            evidence={},
            completed_step_ids=("step-1",),
            failed_step_ids=("step-1",),
        )


def test_observation_accepts_failed_and_pending_steps() -> None:
    observation = AgentObservation(
        observation_id="obs-1",
        goal_id="goal-1",
        plan_id="plan-1",
        iteration=1,
        summary="Some steps failed or need approval",
        evidence={},
        failed_step_ids=("step-2",),
        pending_approval_step_ids=("step-3",),
    )

    assert observation.failed_step_ids == ("step-2",)
    assert observation.pending_approval_step_ids == ("step-3",)


def test_evaluation_accepts_achieved_goal() -> None:
    evaluation = GoalEvaluation(
        goal_id="goal-1",
        observation_id="obs-1",
        status=GoalEvaluationStatus.ACHIEVED,
        rationale="Evidence confirms completion",
        confidence=1.0,
    )

    assert evaluation.status is GoalEvaluationStatus.ACHIEVED
    assert evaluation.confidence == 1.0


def test_evaluation_accepts_in_progress_goal() -> None:
    evaluation = GoalEvaluation(
        goal_id="goal-1",
        observation_id="obs-1",
        status=GoalEvaluationStatus.IN_PROGRESS,
        rationale="Some work remains",
        unmet_requirements=("Requirement 2",),
        confidence=0.6,
    )

    assert evaluation.unmet_requirements == ("Requirement 2",)


def test_evaluation_accepts_blocked_goal() -> None:
    evaluation = GoalEvaluation(
        goal_id="goal-1",
        observation_id="obs-1",
        status=GoalEvaluationStatus.BLOCKED,
        rationale="Approval is required",
    )

    assert evaluation.status is GoalEvaluationStatus.BLOCKED


def test_evaluation_accepts_failed_goal() -> None:
    evaluation = GoalEvaluation(
        goal_id="goal-1",
        observation_id="obs-1",
        status=GoalEvaluationStatus.FAILED,
        rationale="Evidence indicates failure",
    )

    assert evaluation.status is GoalEvaluationStatus.FAILED


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("goal_id", ""),
        ("observation_id", ""),
        ("rationale", ""),
    ],
)
def test_evaluation_rejects_empty_fields(
    field: str,
    value: str,
) -> None:
    data: dict[str, object] = {
        "goal_id": "goal-1",
        "observation_id": "obs-1",
        "status": GoalEvaluationStatus.IN_PROGRESS,
        "rationale": "Assessment",
        "confidence": 0.5,
    }
    data[field] = value

    with pytest.raises(ValueError):
        GoalEvaluation(**data)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "confidence",
    [-0.1, 1.1, float("nan"), float("inf"), True],
)
def test_evaluation_rejects_invalid_confidence(
    confidence: object,
) -> None:
    with pytest.raises(ValueError):
        GoalEvaluation(
            goal_id="goal-1",
            observation_id="obs-1",
            status=GoalEvaluationStatus.IN_PROGRESS,
            rationale="Assessment",
            confidence=confidence,  # type: ignore[arg-type]
        )


def test_evaluation_unmet_requirements_are_immutable() -> None:
    evaluation = GoalEvaluation(
        goal_id="goal-1",
        observation_id="obs-1",
        status=GoalEvaluationStatus.IN_PROGRESS,
        rationale="Assessment",
        unmet_requirements=["Requirement 1"],  # type: ignore[arg-type]
    )

    assert evaluation.unmet_requirements == ("Requirement 1",)


def test_evaluation_rejects_invalid_status() -> None:
    with pytest.raises(ValueError):
        GoalEvaluation(
            goal_id="goal-1",
            observation_id="obs-1",
            status="unknown",  # type: ignore[arg-type]
            rationale="Assessment",
        )
