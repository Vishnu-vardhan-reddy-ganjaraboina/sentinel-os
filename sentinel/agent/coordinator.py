"""Bounded lifecycle coordinator for Sentinel Agent Core."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from threading import Event
from time import monotonic
from uuid import uuid4

from sentinel.agent.contracts import (
    AgentBudget,
    AgentGoal,
    AgentLimits,
    AgentObservation,
    AgentPlan,
    AgentState,
    GoalEvaluation,
    GoalEvaluationStatus,
    transition,
)
from sentinel.agent.execution_adapter import AgentExecutionAdapter
from sentinel.agent.lifecycle import PreGrantCorrelation
from sentinel.security.action_policy import ActionApproval
from sentinel.security.identity import SecurityIdentity

Planner = Callable[
    [AgentGoal, tuple[AgentObservation, ...], int],
    AgentPlan,
]
Evaluator = Callable[[AgentGoal, AgentObservation], GoalEvaluation]


@dataclass(frozen=True, slots=True)
class AgentRunResult:
    """Immutable result of one bounded Agent goal run."""

    goal: AgentGoal
    state: AgentState
    budget: AgentBudget
    observations: tuple[AgentObservation, ...]
    evaluation: GoalEvaluation | None = None
    error: str | None = None


class AgentCoordinator:
    """Coordinate goal lifecycle without bypassing orchestration."""

    def __init__(
        self,
        adapter: AgentExecutionAdapter,
        planner: Planner,
        evaluator: Evaluator,
    ) -> None:
        if not isinstance(adapter, AgentExecutionAdapter):
            raise TypeError("adapter must be an AgentExecutionAdapter")

        if not callable(planner):
            raise TypeError("planner must be callable")

        if not callable(evaluator):
            raise TypeError("evaluator must be callable")

        self._adapter = adapter
        self._planner = planner
        self._evaluator = evaluator

    def run(
        self,
        goal: AgentGoal,
        *,
        limits: AgentLimits | None = None,
        identity: SecurityIdentity | None = None,
        action_approval: ActionApproval | None = None,
        context: Mapping[str, object] | None = None,
        cancellation_event: Event | None = None,
    ) -> AgentRunResult:
        """Run a goal with bounded iterations and safe checkpoints."""

        if not isinstance(goal, AgentGoal):
            raise TypeError("goal must be an AgentGoal")

        if limits is None:
            limits = AgentLimits()

        if not isinstance(limits, AgentLimits):
            raise TypeError("limits must be AgentLimits")

        if action_approval is not None and not isinstance(
            action_approval, ActionApproval
        ):
            raise TypeError("action_approval must be an ActionApproval or None")

        if context is not None and not isinstance(context, Mapping):
            raise TypeError("context must be a mapping")

        if cancellation_event is not None and not isinstance(
            cancellation_event, Event
        ):
            raise TypeError("cancellation_event must be a threading.Event")

        budget = AgentBudget(limits=limits)
        observations: list[AgentObservation] = []
        state = AgentState.CREATED
        evaluation: GoalEvaluation | None = None
        error: str | None = None
        started = monotonic()

        def move(next_state: AgentState) -> None:
            nonlocal state
            state = transition(state, next_state)

        def checkpoint() -> bool:
            if cancellation_event is not None and cancellation_event.is_set():
                return True

            return (
                monotonic() - started
                >= limits.max_duration_seconds
            )

        def finish(
            terminal: AgentState,
            *,
            message: str | None = None,
        ) -> AgentRunResult:
            nonlocal error
            error = message

            if state != terminal:
                move(terminal)

            return AgentRunResult(
                goal=goal,
                state=state,
                budget=budget,
                observations=tuple(observations),
                evaluation=evaluation,
                error=error,
            )
        def append_partial_observation(
            *,
            plan: AgentPlan,
            iteration: int,
            completed: list[str],
            failed: list[str],
            evidence: dict[str, object],
            reason: str,
        ) -> None:
            observation = AgentObservation(
                observation_id=f"obs-{uuid4().hex}",
                goal_id=goal.goal_id,
                plan_id=plan.plan_id,
                iteration=iteration,
                summary=(
                    f"Partial execution: completed "
                    f"{len(completed)} step(s); "
                    f"failed {len(failed)} step(s). "
                    f"{reason}"
                ),
                evidence=evidence,
                completed_step_ids=tuple(completed),
                failed_step_ids=tuple(failed),
            )
            observations.append(observation)

        move(AgentState.CONTEXTUALIZING)

        if checkpoint():
            return finish(
                AgentState.CANCELLED
                if cancellation_event is not None
                and cancellation_event.is_set()
                else AgentState.LIMIT_REACHED,
                message="Cancelled or duration limit reached.",
            )

        move(AgentState.PLANNING)

        while True:
            if checkpoint():
                return finish(
                    AgentState.CANCELLED
                    if cancellation_event is not None
                    and cancellation_event.is_set()
                    else AgentState.LIMIT_REACHED,
                    message="Cancelled or duration limit reached.",
                )

            try:
                budget = budget.consume_iteration()
            except ValueError as exc:
                return finish(
                    AgentState.LIMIT_REACHED,
                    message=str(exc),
                )

            try:
                plan = self._planner(
                    goal,
                    tuple(observations),
                    budget.iterations_used,
                )

                if not isinstance(plan, AgentPlan):
                    raise TypeError("Planner must return an AgentPlan")

                if plan.goal_id != goal.goal_id:
                    raise ValueError("Plan goal_id does not match goal")

            except Exception as exc:
                return finish(
                    AgentState.FAILED,
                    message=f"Planning failed: {exc}",
                )

            move(AgentState.READY)

            if checkpoint():
                return finish(
                    AgentState.CANCELLED
                    if cancellation_event is not None
                    and cancellation_event.is_set()
                    else AgentState.LIMIT_REACHED,
                    message="Cancelled or duration limit reached.",
                )

            move(AgentState.EXECUTING)

            completed: list[str] = []
            failed: list[str] = []
            evidence: dict[str, object] = {}

            for step in plan.steps:
                if checkpoint():
                    terminal = (
                        AgentState.CANCELLED
                        if cancellation_event is not None
                        and cancellation_event.is_set()
                        else AgentState.LIMIT_REACHED
                    )

                    if completed or failed or evidence:
                        move(AgentState.OBSERVING)
                        append_partial_observation(
                            plan=plan,
                            iteration=budget.iterations_used,
                            completed=completed,
                            failed=failed,
                            evidence=evidence,
                            reason=(
                                "Plan stopped because cancellation "
                                "or the duration limit was reached."
                            ),
                        )

                    return finish(
                        terminal,
                        message="Cancelled or duration limit reached.",
                    )

                try:
                    budget = budget.consume_action()
                except ValueError as exc:
                    if completed or failed or evidence:
                        move(AgentState.OBSERVING)
                        append_partial_observation(
                            plan=plan,
                            iteration=budget.iterations_used,
                            completed=completed,
                            failed=failed,
                            evidence=evidence,
                            reason=(
                                "Plan stopped because the action budget "
                                "was exhausted."
                            ),
                        )

                    return finish(
                        AgentState.LIMIT_REACHED,
                        message=str(exc),
                    )

                request_id = (
                    f"agent.{goal.goal_id}."
                    f"iter{budget.iterations_used}."
                    f"{step.step_id}.{uuid4().hex}"
                )
                attempt_id = uuid4().hex
                pre_grant_correlation = PreGrantCorrelation(
                    goal_id=goal.goal_id,
                    plan_id=plan.plan_id,
                    step_id=step.step_id,
                    attempt_id=attempt_id,
                    request_id=request_id,
                    capability_id=step.capability_id,
                )

                try:
                    result = self._adapter.execute_step(
                        step,
                        request_id=request_id,
                        identity=identity,
                        context=context,
                        action_approval=action_approval,
                        pre_grant_correlation=pre_grant_correlation,
                    )

                    evidence[step.step_id] = {
                        "success": result.success,
                        "data": result.data,
                        "error": result.error,
                    }

                    if result.success:
                        completed.append(step.step_id)
                    else:
                        failed.append(step.step_id)

                except Exception as exc:
                    failed.append(step.step_id)
                    evidence[step.step_id] = {
                        "success": False,
                        "error": str(exc),
                    }

            move(AgentState.OBSERVING)

            observation = AgentObservation(
                observation_id=f"obs-{uuid4().hex}",
                goal_id=goal.goal_id,
                plan_id=plan.plan_id,
                iteration=budget.iterations_used,
                summary=(
                    f"Completed {len(completed)} step(s); "
                    f"failed {len(failed)} step(s)."
                ),
                evidence=evidence,
                completed_step_ids=tuple(completed),
                failed_step_ids=tuple(failed),
            )

            observations.append(observation)

            move(AgentState.EVALUATING)

            try:
                evaluation = self._evaluator(goal, observation)

                if not isinstance(evaluation, GoalEvaluation):
                    raise TypeError(
                        "Evaluator must return a GoalEvaluation"
                    )

                if evaluation.goal_id != goal.goal_id:
                    raise ValueError("Evaluation goal_id mismatch")

                if evaluation.observation_id != observation.observation_id:
                    raise ValueError("Evaluation observation_id mismatch")

            except Exception as exc:
                return finish(
                    AgentState.FAILED,
                    message=f"Evaluation failed: {exc}",
                )

            if evaluation.status is GoalEvaluationStatus.ACHIEVED:
                return finish(AgentState.COMPLETED)

            if evaluation.status in {
                GoalEvaluationStatus.BLOCKED,
                GoalEvaluationStatus.FAILED,
            }:
                return finish(
                    AgentState.FAILED,
                    message=evaluation.rationale,
                )

            if checkpoint():
                return finish(
                    AgentState.CANCELLED
                    if cancellation_event is not None
                    and cancellation_event.is_set()
                    else AgentState.LIMIT_REACHED,
                    message="Cancelled or duration limit reached.",
                )

            try:
                budget = budget.consume_replan()
            except ValueError as exc:
                return finish(
                    AgentState.LIMIT_REACHED,
                    message=str(exc),
                )

            move(AgentState.REPLANNING)
            move(AgentState.PLANNING)


