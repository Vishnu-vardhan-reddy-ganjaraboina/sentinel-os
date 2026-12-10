import pytest

from sentinel.agent import AgentBudget, AgentLimits


def test_budget_starts_at_zero():
    budget = AgentBudget(limits=AgentLimits())

    assert budget.iterations_used == 0
    assert budget.actions_used == 0
    assert budget.replans_used == 0
    assert budget.retries_by_step == {}


def test_consume_iteration_returns_new_budget():
    budget = AgentBudget(limits=AgentLimits())
    updated = budget.consume_iteration()

    assert updated.iterations_used == 1
    assert budget.iterations_used == 0


def test_iteration_limit_is_enforced():
    limits = AgentLimits(max_iterations=1)
    budget = AgentBudget(limits=limits)

    updated = budget.consume_iteration()

    with pytest.raises(ValueError):
        updated.consume_iteration()


def test_consume_action_returns_new_budget():
    budget = AgentBudget(limits=AgentLimits())
    updated = budget.consume_action()

    assert updated.actions_used == 1
    assert budget.actions_used == 0


def test_action_limit_is_enforced():
    limits = AgentLimits(max_actions=1)
    budget = AgentBudget(limits=limits)

    updated = budget.consume_action()

    with pytest.raises(ValueError):
        updated.consume_action()


def test_consume_replan_returns_new_budget():
    budget = AgentBudget(limits=AgentLimits())
    updated = budget.consume_replan()

    assert updated.replans_used == 1
    assert budget.replans_used == 0


def test_replan_limit_is_enforced():
    limits = AgentLimits(max_replans=1)
    budget = AgentBudget(limits=limits)

    updated = budget.consume_replan()

    with pytest.raises(ValueError):
        updated.consume_replan()


def test_retry_is_tracked_per_step():
    budget = AgentBudget(limits=AgentLimits(max_retries_per_step=2))

    updated = budget.consume_retry("step-1")

    assert updated.retries_by_step["step-1"] == 1
    assert budget.retries_by_step == {}


def test_retry_limit_is_enforced_per_step():
    limits = AgentLimits(max_retries_per_step=1)
    budget = AgentBudget(limits=limits)

    updated = budget.consume_retry("step-1")

    with pytest.raises(ValueError):
        updated.consume_retry("step-1")


def test_retry_limits_are_independent_between_steps():
    limits = AgentLimits(max_retries_per_step=1)
    budget = AgentBudget(limits=limits)

    updated = budget.consume_retry("step-1")
    updated = updated.consume_retry("step-2")

    assert updated.retries_by_step["step-1"] == 1
    assert updated.retries_by_step["step-2"] == 1


def test_retry_rejects_empty_step_id():
    budget = AgentBudget(limits=AgentLimits())

    with pytest.raises(ValueError):
        budget.consume_retry("")


def test_budget_counters_cannot_exceed_limits():
    with pytest.raises(ValueError):
        AgentBudget(
            limits=AgentLimits(),
            iterations_used=11,
        )

def test_constructor_rejects_iteration_count_over_limit():
    with pytest.raises(ValueError):
        AgentBudget(
            limits=AgentLimits(max_iterations=1),
            iterations_used=2,
        )


def test_constructor_rejects_retry_count_over_limit():
    with pytest.raises(ValueError):
        AgentBudget(
            limits=AgentLimits(max_retries_per_step=1),
            retries_by_step={"step-1": 2},
        )


def test_retry_mapping_is_immutable():
    budget = AgentBudget(
        limits=AgentLimits(),
        retries_by_step={"step-1": 1},
    )

    with pytest.raises(TypeError):
        budget.retries_by_step["step-1"] = 2


@pytest.mark.parametrize(
    "retries",
    [
        {"": 1},
        {"step-1": -1},
        {"step-1": True},
        {"step-1": 1.5},
    ],
)
def test_constructor_rejects_invalid_retry_counters(retries):
    with pytest.raises(ValueError):
        AgentBudget(
            limits=AgentLimits(),
            retries_by_step=retries,
        )

