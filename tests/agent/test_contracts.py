from __future__ import annotations

import pytest

from sentinel.agent.contracts import (
    AgentGoal,
    AgentLimits,
    AgentState,
    transition,
)


def test_goal_rejects_empty_description() -> None:
    with pytest.raises(ValueError):
        AgentGoal(goal_id="goal-1", description=" ")


def test_goal_rejects_empty_id() -> None:
    with pytest.raises(ValueError):
        AgentGoal(goal_id="", description="Do something")


def test_goal_accepts_valid_input() -> None:
    goal = AgentGoal(
        goal_id="goal-1",
        description="Prepare a report",
    )
    assert goal.goal_id == "goal-1"
    assert goal.description == "Prepare a report"


def test_limits_have_bounded_defaults() -> None:
    limits = AgentLimits()

    assert limits.max_iterations == 10
    assert limits.max_actions == 10
    assert limits.max_replans == 3
    assert limits.max_retries_per_step == 1
    assert limits.max_parallel_steps == 1
    assert limits.max_duration_seconds == 300


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_iterations", 0),
        ("max_actions", 0),
        ("max_replans", -1),
        ("max_retries_per_step", -1),
        ("max_parallel_steps", 0),
        ("max_duration_seconds", 0),
    ],
)
def test_limits_reject_invalid_values(
    field: str,
    value: int,
) -> None:
    with pytest.raises(ValueError):
        AgentLimits(**{field: value})


def test_limits_are_immutable() -> None:
    limits = AgentLimits()

    with pytest.raises(AttributeError):
        limits.max_actions = 100  # type: ignore[misc]


def test_initial_state() -> None:
    assert AgentState.CREATED.value == "created"


@pytest.mark.parametrize(
    ("current", "next_state"),
    [
        (AgentState.CREATED, AgentState.CONTEXTUALIZING),
        (AgentState.CONTEXTUALIZING, AgentState.PLANNING),
        (AgentState.PLANNING, AgentState.READY),
        (AgentState.READY, AgentState.EXECUTING),
        (AgentState.EXECUTING, AgentState.OBSERVING),
        (AgentState.OBSERVING, AgentState.EVALUATING),
        (AgentState.EVALUATING, AgentState.COMPLETED),
        (AgentState.EVALUATING, AgentState.REPLANNING),
        (AgentState.REPLANNING, AgentState.PLANNING),
    ],
)
def test_valid_state_transitions(
    current: AgentState,
    next_state: AgentState,
) -> None:
    assert transition(current, next_state) is next_state


@pytest.mark.parametrize(
    ("current", "next_state"),
    [
        (AgentState.CREATED, AgentState.EXECUTING),
        (AgentState.CREATED, AgentState.COMPLETED),
        (AgentState.COMPLETED, AgentState.PLANNING),
        (AgentState.CANCELLED, AgentState.EXECUTING),
        (AgentState.FAILED, AgentState.PLANNING),
        (AgentState.LIMIT_REACHED, AgentState.EXECUTING),
    ],
)
def test_invalid_state_transitions_are_rejected(
    current: AgentState,
    next_state: AgentState,
) -> None:
    with pytest.raises(ValueError):
        transition(current, next_state)


@pytest.mark.parametrize(
    "terminal_state",
    [
        AgentState.COMPLETED,
        AgentState.FAILED,
        AgentState.CANCELLED,
        AgentState.LIMIT_REACHED,
    ],
)
def test_terminal_states_cannot_transition(
    terminal_state: AgentState,
) -> None:
    with pytest.raises(ValueError):
        transition(terminal_state, AgentState.PLANNING)
