from threading import Event

from sentinel.agent.contracts import (
    AgentGoal,
    AgentLimits,
    AgentPlan,
    AgentState,
    AgentStep,
    GoalEvaluation,
    GoalEvaluationStatus,
)
from sentinel.agent.coordinator import AgentCoordinator
from sentinel.agent.execution_adapter import AgentExecutionAdapter
from sentinel.orchestration.models import OrchestrationResult
from sentinel.orchestration.service import OrchestrationService
from sentinel.security.action_policy import ActionApproval


def build_coordinator(
    *,
    planner,
    evaluator,
    execute_result=None,
    execute_exception=None,
):
    service = OrchestrationService()

    def fake_execute(request, *, identity=None):
        if execute_exception is not None:
            raise execute_exception

        return OrchestrationResult(
            request_id=request.id,
            success=True if execute_result is None else execute_result.success,
            data={"ok": True} if execute_result is None else execute_result.data,
            error=None if execute_result is None else execute_result.error,
        )

    service.execute = fake_execute
    adapter = AgentExecutionAdapter(service)

    return AgentCoordinator(adapter, planner, evaluator)


def make_goal():
    return AgentGoal(
        goal_id="goal-test",
        description="Complete a test goal",
    )


def make_plan(goal, iteration=1):
    return AgentPlan(
        plan_id=f"plan-{iteration}",
        goal_id=goal.goal_id,
        steps=(
            AgentStep(
                step_id=f"step-{iteration}",
                description="Execute test capability",
                capability_id="system.echo",
                arguments={"message": "test"},
            ),
        ),
    )


def achieved_evaluation(goal, observation):
    return GoalEvaluation(
        goal_id=goal.goal_id,
        observation_id=observation.observation_id,
        status=GoalEvaluationStatus.ACHIEVED,
        rationale="Goal achieved.",
    )


def test_coordinator_completes_goal():
    goal = make_goal()

    coordinator = build_coordinator(
        planner=lambda goal, observations, iteration: make_plan(
            goal, iteration
        ),
        evaluator=achieved_evaluation,
    )

    result = coordinator.run(goal)

    assert result.state is AgentState.COMPLETED
    assert result.budget.iterations_used == 1
    assert result.budget.actions_used == 1
    assert len(result.observations) == 1
    assert result.evaluation.status is GoalEvaluationStatus.ACHIEVED
    assert result.observations[0].completed_step_ids == ("step-1",)
    assert result.observations[0].failed_step_ids == ()


def test_coordinator_replans_after_in_progress():
    goal = make_goal()
    evaluation_calls = 0

    def evaluator(goal, observation):
        nonlocal evaluation_calls
        evaluation_calls += 1

        status = (
            GoalEvaluationStatus.IN_PROGRESS
            if evaluation_calls == 1
            else GoalEvaluationStatus.ACHIEVED
        )

        return GoalEvaluation(
            goal_id=goal.goal_id,
            observation_id=observation.observation_id,
            status=status,
            rationale="Progress evaluated.",
        )

    coordinator = build_coordinator(
        planner=lambda goal, observations, iteration: make_plan(
            goal, iteration
        ),
        evaluator=evaluator,
    )

    result = coordinator.run(
        goal,
        limits=AgentLimits(
            max_iterations=3,
            max_actions=3,
            max_replans=2,
        ),
    )

    assert result.state is AgentState.COMPLETED
    assert result.budget.iterations_used == 2
    assert result.budget.actions_used == 2
    assert result.budget.replans_used == 1
    assert len(result.observations) == 2


def test_coordinator_iteration_limit():
    goal = make_goal()

    coordinator = build_coordinator(
        planner=lambda goal, observations, iteration: make_plan(
            goal, iteration
        ),
        evaluator=lambda goal, observation: GoalEvaluation(
            goal_id=goal.goal_id,
            observation_id=observation.observation_id,
            status=GoalEvaluationStatus.IN_PROGRESS,
            rationale="More work required.",
        ),
    )

    result = coordinator.run(
        goal,
        limits=AgentLimits(
            max_iterations=1,
            max_actions=3,
            max_replans=2,
        ),
    )

    assert result.state is AgentState.LIMIT_REACHED
    assert result.budget.iterations_used == 1
    assert result.budget.actions_used == 1


def test_coordinator_action_limit():
    goal = make_goal()

    def planner(goal, observations, iteration):
        return AgentPlan(
            plan_id=f"plan-{iteration}",
            goal_id=goal.goal_id,
            steps=(
                AgentStep(
                    step_id=f"step-a-{iteration}",
                    description="First step",
                    capability_id="system.echo",
                    arguments={},
                ),
                AgentStep(
                    step_id=f"step-b-{iteration}",
                    description="Second step",
                    capability_id="system.echo",
                    arguments={},
                ),
            ),
        )

    coordinator = build_coordinator(
        planner=planner,
        evaluator=achieved_evaluation,
    )

    result = coordinator.run(
        goal,
        limits=AgentLimits(
            max_iterations=2,
            max_actions=1,
            max_replans=1,
        ),
    )

    assert result.state is AgentState.LIMIT_REACHED
    assert result.budget.actions_used == 1


def test_coordinator_cancellation_before_dispatch():
    goal = make_goal()
    cancellation_event = Event()
    cancellation_event.set()
    planner_calls = 0

    def planner(goal, observations, iteration):
        nonlocal planner_calls
        planner_calls += 1
        return make_plan(goal, iteration)

    coordinator = build_coordinator(
        planner=planner,
        evaluator=achieved_evaluation,
    )

    result = coordinator.run(
        goal,
        cancellation_event=cancellation_event,
    )

    assert result.state is AgentState.CANCELLED
    assert result.budget.actions_used == 0
    assert planner_calls == 0


def test_coordinator_planning_exception():
    goal = make_goal()

    coordinator = build_coordinator(
        planner=lambda goal, observations, iteration: (
            (_ for _ in ()).throw(RuntimeError("planner failure"))
        ),
        evaluator=achieved_evaluation,
    )

    result = coordinator.run(goal)

    assert result.state is AgentState.FAILED
    assert "Planning failed" in result.error
    assert result.budget.iterations_used == 1
    assert result.budget.actions_used == 0


def test_coordinator_evaluation_exception():
    goal = make_goal()

    coordinator = build_coordinator(
        planner=lambda goal, observations, iteration: make_plan(
            goal, iteration
        ),
        evaluator=lambda goal, observation: (
            (_ for _ in ()).throw(RuntimeError("evaluator failure"))
        ),
    )

    result = coordinator.run(goal)

    assert result.state is AgentState.FAILED
    assert "Evaluation failed" in result.error
    assert len(result.observations) == 1


def test_coordinator_failed_execution_result():
    goal = make_goal()

    service = OrchestrationService()

    def fake_execute(request, *, identity=None):
        return OrchestrationResult(
            request_id=request.id,
            success=False,
            data=None,
            error="Execution rejected.",
        )

    service.execute = fake_execute

    coordinator = AgentCoordinator(
        AgentExecutionAdapter(service),
        lambda goal, observations, iteration: make_plan(
            goal, iteration
        ),
        lambda goal, observation: GoalEvaluation(
            goal_id=goal.goal_id,
            observation_id=observation.observation_id,
            status=GoalEvaluationStatus.FAILED,
            rationale="Step execution failed.",
        ),
    )

    result = coordinator.run(goal)

    assert result.state is AgentState.FAILED
    assert result.observations[0].failed_step_ids == ("step-1",)
    assert result.observations[0].completed_step_ids == ()


def test_coordinator_rejects_mismatched_evaluation():
    goal = make_goal()

    coordinator = build_coordinator(
        planner=lambda goal, observations, iteration: make_plan(
            goal, iteration
        ),
        evaluator=lambda goal, observation: GoalEvaluation(
            goal_id="wrong-goal",
            observation_id=observation.observation_id,
            status=GoalEvaluationStatus.ACHIEVED,
            rationale="Invalid binding.",
        ),
    )

    result = coordinator.run(goal)

    assert result.state is AgentState.FAILED
    assert "Evaluation failed" in result.error

def test_coordinator_preserves_partial_evidence_on_action_limit():
    goal = make_goal()

    def planner(goal, observations, iteration):
        return AgentPlan(
            plan_id=f"plan-{iteration}",
            goal_id=goal.goal_id,
            steps=(
                AgentStep(
                    step_id="step-first",
                    description="First step",
                    capability_id="system.echo",
                    arguments={"message": "first"},
                ),
                AgentStep(
                    step_id="step-second",
                    description="Second step",
                    capability_id="system.echo",
                    arguments={"message": "second"},
                ),
            ),
        )

    evaluator_calls = 0

    def evaluator(goal, observation):
        nonlocal evaluator_calls
        evaluator_calls += 1
        return achieved_evaluation(goal, observation)

    coordinator = build_coordinator(
        planner=planner,
        evaluator=evaluator,
    )

    result = coordinator.run(
        goal,
        limits=AgentLimits(
            max_iterations=1,
            max_actions=1,
            max_replans=0,
        ),
    )

    assert result.state is AgentState.LIMIT_REACHED
    assert result.budget.actions_used == 1
    assert len(result.observations) == 1

    observation = result.observations[0]

    assert observation.completed_step_ids == ("step-first",)
    assert observation.failed_step_ids == ()
    assert "step-first" in observation.evidence
    assert "step-second" not in observation.evidence
    assert evaluator_calls == 0

def test_coordinator_preserves_partial_evidence_on_cancellation():
    goal = make_goal()
    cancellation_event = Event()

    def planner(goal, observations, iteration):
        return AgentPlan(
            plan_id=f"plan-{iteration}",
            goal_id=goal.goal_id,
            steps=(
                AgentStep(
                    step_id="step-first",
                    description="First step",
                    capability_id="system.echo",
                    arguments={"message": "first"},
                ),
                AgentStep(
                    step_id="step-second",
                    description="Second step",
                    capability_id="system.echo",
                    arguments={"message": "second"},
                ),
            ),
        )

    evaluator_calls = 0

    def evaluator(goal, observation):
        nonlocal evaluator_calls
        evaluator_calls += 1
        return achieved_evaluation(goal, observation)

    coordinator = build_coordinator(
        planner=planner,
        evaluator=evaluator,
    )

    original_execute = coordinator._adapter.execute_step
    dispatch_calls = 0

    def execute_and_cancel(*args, **kwargs):
        nonlocal dispatch_calls
        dispatch_calls += 1
        result = original_execute(*args, **kwargs)
        cancellation_event.set()
        return result

    coordinator._adapter.execute_step = execute_and_cancel

    result = coordinator.run(
        goal,
        cancellation_event=cancellation_event,
    )

    assert result.state is AgentState.CANCELLED
    assert result.budget.actions_used == 1
    assert len(result.observations) == 1

    observation = result.observations[0]
    assert observation.completed_step_ids == ("step-first",)
    assert observation.failed_step_ids == ()
    assert "step-first" in observation.evidence
    assert "step-second" not in observation.evidence
    assert dispatch_calls == 1
    assert evaluator_calls == 0


def test_coordinator_preserves_partial_evidence_on_duration_limit():
    from unittest.mock import patch

    goal = make_goal()

    def planner(goal, observations, iteration):
        return AgentPlan(
            plan_id=f"plan-{iteration}",
            goal_id=goal.goal_id,
            steps=(
                AgentStep(
                    step_id="step-first",
                    description="First step",
                    capability_id="system.echo",
                    arguments={"message": "first"},
                ),
                AgentStep(
                    step_id="step-second",
                    description="Second step",
                    capability_id="system.echo",
                    arguments={"message": "second"},
                ),
            ),
        )

    evaluator_calls = 0

    def evaluator(goal, observation):
        nonlocal evaluator_calls
        evaluator_calls += 1
        return achieved_evaluation(goal, observation)

    coordinator = build_coordinator(
        planner=planner,
        evaluator=evaluator,
    )

    dispatch_calls = 0
    original_execute = coordinator._adapter.execute_step

    def count_dispatch(*args, **kwargs):
        nonlocal dispatch_calls
        dispatch_calls += 1
        return original_execute(*args, **kwargs)

    coordinator._adapter.execute_step = count_dispatch

    clock_values = [0, 0, 0, 0, 0, 2]

    with patch(
        "sentinel.agent.coordinator.monotonic",
        side_effect=clock_values,
    ):
        result = coordinator.run(
            goal,
            limits=AgentLimits(max_duration_seconds=1),
        )

    assert result.state is AgentState.LIMIT_REACHED
    assert result.budget.actions_used == 1
    assert len(result.observations) == 1

    observation = result.observations[0]
    assert observation.completed_step_ids == ("step-first",)
    assert observation.failed_step_ids == ()
    assert "step-first" in observation.evidence
    assert "step-second" not in observation.evidence
    assert dispatch_calls == 1
    assert evaluator_calls == 0

def test_coordinator_preserves_observation_on_replan_limit():
    goal = make_goal()
    planner_calls = 0
    evaluator_calls = 0

    def planner(goal, observations, iteration):
        nonlocal planner_calls
        planner_calls += 1
        return make_plan(goal, iteration)

    def evaluator(goal, observation):
        nonlocal evaluator_calls
        evaluator_calls += 1
        return GoalEvaluation(
            goal_id=goal.goal_id,
            observation_id=observation.observation_id,
            status=GoalEvaluationStatus.IN_PROGRESS,
            rationale="More work required.",
        )

    coordinator = build_coordinator(
        planner=planner,
        evaluator=evaluator,
    )

    result = coordinator.run(
        goal,
        limits=AgentLimits(
            max_iterations=3,
            max_actions=3,
            max_replans=0,
        ),
    )

    assert result.state is AgentState.LIMIT_REACHED
    assert result.budget.iterations_used == 1
    assert result.budget.actions_used == 1
    assert result.budget.replans_used == 0
    assert len(result.observations) == 1
    assert planner_calls == 1
    assert evaluator_calls == 1
    assert "replan" in result.error.lower()

def test_coordinator_does_not_retry_unclassified_execution_exception():
    goal = make_goal()
    dispatch_calls = 0

    def planner(goal, observations, iteration):
        return make_plan(goal, iteration)

    def evaluator(goal, observation):
        return GoalEvaluation(
            goal_id=goal.goal_id,
            observation_id=observation.observation_id,
            status=GoalEvaluationStatus.FAILED,
            rationale="Execution failure.",
        )

    coordinator = build_coordinator(
        planner=planner,
        evaluator=evaluator,
        execute_exception=RuntimeError("ambiguous execution failure"),
    )

    original_execute = coordinator._adapter.execute_step

    def count_dispatch(*args, **kwargs):
        nonlocal dispatch_calls
        dispatch_calls += 1
        return original_execute(*args, **kwargs)

    coordinator._adapter.execute_step = count_dispatch

    result = coordinator.run(
        goal,
        limits=AgentLimits(
            max_iterations=2,
            max_actions=3,
            max_replans=1,
            max_retries_per_step=2,
        ),
    )

    assert result.budget.actions_used == 1
    assert result.budget.retries_by_step == {}
    assert dispatch_calls == 1
    assert result.state is AgentState.FAILED
    assert len(result.observations) == 1
    assert result.observations[0].failed_step_ids == ("step-1",)

def test_coordinator_does_not_retry_failed_execution_result():
    from sentinel.agent.execution_adapter import AgentExecutionAdapter
    goal = make_goal()
    service = OrchestrationService()
    dispatch_calls = 0

    def fake_execute(request, *, identity=None):
        nonlocal dispatch_calls
        dispatch_calls += 1

        return OrchestrationResult(
            request_id=request.id,
            success=False,
            data=None,
            error="Execution rejected.",
        )

    service.execute = fake_execute

    coordinator = AgentCoordinator(
        AgentExecutionAdapter(service),
        lambda goal, observations, iteration: make_plan(goal, iteration),
        lambda goal, observation: GoalEvaluation(
            goal_id=goal.goal_id,
            observation_id=observation.observation_id,
            status=GoalEvaluationStatus.FAILED,
            rationale="Step execution failed.",
        ),
    )

    result = coordinator.run(
        goal,
        limits=AgentLimits(
            max_iterations=2,
            max_actions=3,
            max_replans=1,
            max_retries_per_step=2,
        ),
    )

    assert dispatch_calls == 1
    assert result.budget.actions_used == 1
    assert result.budget.retries_by_step == {}
    assert result.state is AgentState.FAILED
    assert len(result.observations) == 1
    assert result.observations[0].failed_step_ids == ("step-1",)
    assert result.observations[0].completed_step_ids == ()

def test_coordinator_propagates_pre_grant_correlation_per_step():
    goal = make_goal()

    def planner(goal, observations, iteration):
        return AgentPlan(
            plan_id="plan-correlation",
            goal_id=goal.goal_id,
            steps=(
                AgentStep(
                    step_id="step-a",
                    description="First step",
                    capability_id="system.echo",
                    arguments={"message": "a"},
                ),
                AgentStep(
                    step_id="step-b",
                    description="Second step",
                    capability_id="system.echo",
                    arguments={"message": "b"},
                ),
            ),
        )

    coordinator = build_coordinator(
        planner=planner,
        evaluator=achieved_evaluation,
    )

    captured = []
    original_execute = coordinator._adapter.execute_step

    def capture_execute_step(*args, **kwargs):
        captured.append(kwargs["pre_grant_correlation"])
        return original_execute(*args, **kwargs)

    coordinator._adapter.execute_step = capture_execute_step

    result = coordinator.run(goal)

    assert result.state is AgentState.COMPLETED
    assert len(captured) == 2

    first, second = captured

    assert first.goal_id == goal.goal_id
    assert second.goal_id == goal.goal_id
    assert first.plan_id == second.plan_id == "plan-correlation"
    assert first.step_id == "step-a"
    assert second.step_id == "step-b"
    assert first.capability_id == second.capability_id == "system.echo"

    assert first.attempt_id != second.attempt_id
    assert first.request_id != second.request_id
    assert first.request_id.startswith("agent.")
    assert second.request_id.startswith("agent.")


def test_coordinator_propagates_external_action_approval() -> None:
    goal = make_goal()
    service = OrchestrationService()
    captured = {}

    def fake_execute(request, *, identity=None):
        captured["request"] = request
        return OrchestrationResult(
            request_id=request.id,
            success=True,
            data={"accepted": True},
        )

    service.execute = fake_execute
    adapter = AgentExecutionAdapter(service)
    coordinator = AgentCoordinator(
        adapter,
        lambda goal, observations, iteration: make_plan(goal, iteration),
        achieved_evaluation,
    )
    approval = ActionApproval("externally-issued-approval")

    result = coordinator.run(goal, action_approval=approval)

    assert result.state is AgentState.COMPLETED
    assert captured["request"].action_approval is approval


def test_coordinator_rejects_invalid_action_approval() -> None:
    goal = make_goal()
    coordinator = build_coordinator(
        planner=lambda goal, observations, iteration: make_plan(goal, iteration),
        evaluator=achieved_evaluation,
    )

    try:
        coordinator.run(goal, action_approval="agent-must-not-invent-approval")
    except TypeError as exc:
        assert "ActionApproval" in str(exc)
    else:
        raise AssertionError("Expected invalid approval to be rejected")
