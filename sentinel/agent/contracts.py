"""Validated, bounded and explicit Agent Core contracts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from math import isfinite
from types import MappingProxyType


class AgentState(StrEnum):
    """Lifecycle states for a bounded agent goal."""

    CREATED = "created"
    CONTEXTUALIZING = "contextualizing"
    PLANNING = "planning"
    READY = "ready"
    EXECUTING = "executing"
    OBSERVING = "observing"
    EVALUATING = "evaluating"
    REPLANNING = "replanning"
    WAITING_APPROVAL = "waiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    LIMIT_REACHED = "limit_reached"


_TERMINAL_STATES: frozenset[AgentState] = frozenset(
    {
        AgentState.COMPLETED,
        AgentState.FAILED,
        AgentState.CANCELLED,
        AgentState.LIMIT_REACHED,
    }
)

_ALLOWED_TRANSITIONS: dict[AgentState, frozenset[AgentState]] = {
    AgentState.CREATED: frozenset(
        {
            AgentState.CONTEXTUALIZING,
            AgentState.CANCELLED,
            AgentState.FAILED,
            AgentState.LIMIT_REACHED,
        }
    ),
    AgentState.CONTEXTUALIZING: frozenset(
        {
            AgentState.PLANNING,
            AgentState.CANCELLED,
            AgentState.FAILED,
            AgentState.LIMIT_REACHED,
        }
    ),
    AgentState.PLANNING: frozenset(
        {
            AgentState.READY,
            AgentState.WAITING_APPROVAL,
            AgentState.CANCELLED,
            AgentState.FAILED,
            AgentState.LIMIT_REACHED,
        }
    ),
    AgentState.READY: frozenset(
        {
            AgentState.EXECUTING,
            AgentState.WAITING_APPROVAL,
            AgentState.CANCELLED,
            AgentState.FAILED,
            AgentState.LIMIT_REACHED,
        }
    ),
    AgentState.EXECUTING: frozenset(
        {
            AgentState.OBSERVING,
            AgentState.WAITING_APPROVAL,
            AgentState.CANCELLED,
            AgentState.FAILED,
            AgentState.LIMIT_REACHED,
        }
    ),
    AgentState.OBSERVING: frozenset(
        {
            AgentState.EVALUATING,
            AgentState.CANCELLED,
            AgentState.FAILED,
            AgentState.LIMIT_REACHED,
        }
    ),
    AgentState.EVALUATING: frozenset(
        {
            AgentState.COMPLETED,
            AgentState.REPLANNING,
            AgentState.WAITING_APPROVAL,
            AgentState.CANCELLED,
            AgentState.FAILED,
            AgentState.LIMIT_REACHED,
        }
    ),
    AgentState.REPLANNING: frozenset(
        {
            AgentState.PLANNING,
            AgentState.WAITING_APPROVAL,
            AgentState.CANCELLED,
            AgentState.FAILED,
            AgentState.LIMIT_REACHED,
        }
    ),
    AgentState.WAITING_APPROVAL: frozenset(
        {
            AgentState.PLANNING,
            AgentState.READY,
            AgentState.EXECUTING,
            AgentState.CANCELLED,
            AgentState.FAILED,
            AgentState.LIMIT_REACHED,
        }
    ),
}


class RetryFailureCategory(StrEnum):
    """Categorize a failure without implying retry authority."""

    TRANSIENT = "transient"
    AUTHORIZATION = "authorization"
    VALIDATION = "validation"
    POLICY = "policy"
    CAPABILITY_UNAVAILABLE = "capability_unavailable"
    EXECUTION = "execution"
    UNKNOWN = "unknown"


class RetryExecutionOutcome(StrEnum):
    """Describe what is known about the execution outcome."""

    NOT_STARTED = "not_started"
    COMPLETED = "completed"
    AMBIGUOUS = "ambiguous"


class RetrySafety(StrEnum):
    """Describe the retry safety assessment."""

    SAFE = "safe"
    IDEMPOTENT = "idempotent"
    UNSAFE = "unsafe"
    UNKNOWN = "unknown"


class RetryClassificationSource(StrEnum):
    """Label the claimed origin of retry classification evidence."""

    ORCHESTRATION = "orchestration"
    CAPABILITY_MANAGER = "capability_manager"
    EXECUTION_BOUNDARY = "execution_boundary"
    UNTRUSTED = "untrusted"


@dataclass(frozen=True, slots=True)
class RetryClassification:
    """Descriptive retry classification; this contract grants no authority."""

    failure_category: RetryFailureCategory
    retry_eligible: bool
    execution_outcome: RetryExecutionOutcome
    retry_safety: RetrySafety
    source: RetryClassificationSource
    attempt: int
    correlation_id: str

    def __post_init__(self) -> None:
        enum_fields = (
            ("failure_category", RetryFailureCategory),
            ("execution_outcome", RetryExecutionOutcome),
            ("retry_safety", RetrySafety),
            ("source", RetryClassificationSource),
        )

        for field_name, expected_type in enum_fields:
            value = getattr(self, field_name)
            if not isinstance(value, expected_type):
                raise ValueError(
                    f"{field_name} must be a {expected_type.__name__}"
                )

        if not isinstance(self.retry_eligible, bool):
            raise ValueError("retry_eligible must be a boolean")

        if (
            isinstance(self.attempt, bool)
            or not isinstance(self.attempt, int)
            or self.attempt <= 0
        ):
            raise ValueError("attempt must be a positive integer")

        if (
            not isinstance(self.correlation_id, str)
            or not self.correlation_id.strip()
        ):
            raise ValueError("correlation_id must be a non-empty string")

@dataclass(frozen=True, slots=True)
class AgentGoal:
    """A validated user goal, without execution authority."""

    goal_id: str
    description: str

    def __post_init__(self) -> None:
        if not isinstance(self.goal_id, str) or not self.goal_id.strip():
            raise ValueError("goal_id must be a non-empty string")

        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError("description must be a non-empty string")


@dataclass(frozen=True, slots=True)
class AgentLimits:
    """Immutable limits for a single agent run."""

    max_iterations: int = 10
    max_actions: int = 10
    max_replans: int = 3
    max_retries_per_step: int = 1
    max_parallel_steps: int = 1
    max_duration_seconds: int = 300

    def __post_init__(self) -> None:
        positive_fields = (
            "max_iterations",
            "max_actions",
            "max_parallel_steps",
            "max_duration_seconds",
        )
        non_negative_fields = (
            "max_replans",
            "max_retries_per_step",
        )

        for field_name in positive_fields:
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{field_name} must be a positive integer")

        for field_name in non_negative_fields:
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")


def _freeze_value(value: object) -> object:
    """Recursively freeze supported JSON-like values."""
    if value is None or isinstance(value, (str, bool, int)):
        return value

    if isinstance(value, float):
        if not isfinite(value):
            raise ValueError("Non-finite floats are not supported")
        return value

    if isinstance(value, Mapping):
        frozen: dict[str, object] = {}
        for key, nested_value in value.items():
            if not isinstance(key, str):
                raise ValueError("Argument mapping keys must be strings")
            frozen[key] = _freeze_value(nested_value)
        return MappingProxyType(frozen)

    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)

    raise ValueError(f"Unsupported argument value: {type(value).__name__}")


@dataclass(frozen=True, slots=True)
class AgentStep:
    """A proposed step; it does not confer execution authority."""

    step_id: str
    description: str
    capability_id: str
    arguments: Mapping[str, object]

    def __post_init__(self) -> None:
        for field_name in ("step_id", "description", "capability_id"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")

        if not isinstance(self.arguments, Mapping):
            raise ValueError("arguments must be a mapping")

        frozen_arguments = _freeze_value(self.arguments)
        if not isinstance(frozen_arguments, Mapping):
            raise ValueError("arguments must be a mapping")

        object.__setattr__(self, "arguments", frozen_arguments)


@dataclass(frozen=True, slots=True)
class AgentPlan:
    """An ordered, goal-bound proposal of steps."""

    plan_id: str
    goal_id: str
    steps: tuple[AgentStep, ...]

    def __post_init__(self) -> None:
        for field_name in ("plan_id", "goal_id"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")

        if not isinstance(self.steps, (tuple, list)):
            raise ValueError("steps must be a tuple or list")

        frozen_steps = tuple(self.steps)

        if not frozen_steps:
            raise ValueError("steps must not be empty")

        if any(not isinstance(step, AgentStep) for step in frozen_steps):
            raise ValueError("all steps must be AgentStep instances")

        step_ids = [step.step_id for step in frozen_steps]
        if len(step_ids) != len(set(step_ids)):
            raise ValueError("step IDs must be unique")

        object.__setattr__(self, "steps", frozen_steps)


class GoalEvaluationStatus(StrEnum):
    """Outcome of evaluating observed evidence against a goal."""

    ACHIEVED = "achieved"
    IN_PROGRESS = "in_progress"
    BLOCKED = "blocked"
    FAILED = "failed"


def _freeze_string_sequence(
    values: tuple[str, ...] | list[str],
    field_name: str,
) -> tuple[str, ...]:
    """Validate and freeze a sequence of unique non-empty strings."""
    if not isinstance(values, (tuple, list)):
        raise ValueError(f"{field_name} must be a tuple or list")

    frozen = tuple(values)

    if any(not isinstance(value, str) or not value.strip() for value in frozen):
        raise ValueError(f"{field_name} must contain non-empty strings")

    if len(frozen) != len(set(frozen)):
        raise ValueError(f"{field_name} must not contain duplicates")

    return frozen


@dataclass(frozen=True, slots=True)
class AgentObservation:
    """Immutable evidence describing observed outcomes of a plan."""

    observation_id: str
    goal_id: str
    plan_id: str
    iteration: int
    summary: str
    evidence: Mapping[str, object]
    completed_step_ids: tuple[str, ...] = ()
    failed_step_ids: tuple[str, ...] = ()
    pending_approval_step_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for field_name in (
            "observation_id",
            "goal_id",
            "plan_id",
            "summary",
        ):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")

        if (
            isinstance(self.iteration, bool)
            or not isinstance(self.iteration, int)
            or self.iteration < 1
        ):
            raise ValueError("iteration must be a positive integer")

        if not isinstance(self.evidence, Mapping):
            raise ValueError("evidence must be a mapping")

        frozen_evidence = _freeze_value(self.evidence)
        if not isinstance(frozen_evidence, Mapping):
            raise ValueError("evidence must be a mapping")

        object.__setattr__(self, "evidence", frozen_evidence)

        completed = _freeze_string_sequence(
            self.completed_step_ids, "completed_step_ids"
        )
        failed = _freeze_string_sequence(
            self.failed_step_ids, "failed_step_ids"
        )
        pending = _freeze_string_sequence(
            self.pending_approval_step_ids, "pending_approval_step_ids"
        )

        all_ids = completed + failed + pending
        if len(all_ids) != len(set(all_ids)):
            raise ValueError("step IDs must not overlap between outcome groups")

        object.__setattr__(self, "completed_step_ids", completed)
        object.__setattr__(self, "failed_step_ids", failed)
        object.__setattr__(self, "pending_approval_step_ids", pending)


@dataclass(frozen=True, slots=True)
class GoalEvaluation:
    """Evidence-based evaluation of goal progress."""

    goal_id: str
    observation_id: str
    status: GoalEvaluationStatus
    rationale: str
    unmet_requirements: tuple[str, ...] = ()
    confidence: float = 0.5

    def __post_init__(self) -> None:
        for field_name in ("goal_id", "observation_id", "rationale"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")

        if not isinstance(self.status, GoalEvaluationStatus):
            raise ValueError("status must be a GoalEvaluationStatus")

        if (
            isinstance(self.confidence, bool)
            or not isinstance(self.confidence, (int, float))
            or not isfinite(self.confidence)
            or not 0.0 <= self.confidence <= 1.0
        ):
            raise ValueError("confidence must be a finite number between 0 and 1")

        requirements = _freeze_string_sequence(
            self.unmet_requirements, "unmet_requirements"
        )
        object.__setattr__(self, "unmet_requirements", requirements)

def transition(current: AgentState, next_state: AgentState) -> AgentState:
    """Validate and return a legal lifecycle transition."""

    if not isinstance(current, AgentState):
        raise ValueError("current must be an AgentState")

    if not isinstance(next_state, AgentState):
        raise ValueError("next_state must be an AgentState")

    if current in _TERMINAL_STATES:
        raise ValueError(f"Terminal state cannot transition: {current.value}")

    allowed = _ALLOWED_TRANSITIONS.get(current, frozenset())

    if next_state not in allowed:
        raise ValueError(
            f"Invalid AgentState transition: {current.value} -> {next_state.value}"
        )

    return next_state




@dataclass(frozen=True, slots=True)
class AgentBudget:
    """Immutable resource accounting for a bounded agent run."""

    limits: AgentLimits
    iterations_used: int = 0
    actions_used: int = 0
    replans_used: int = 0
    retries_by_step: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.limits, AgentLimits):
            raise ValueError("limits must be an AgentLimits instance")

        for field_name in (
            "iterations_used",
            "actions_used",
            "replans_used",
        ):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")

        if not isinstance(self.retries_by_step, Mapping):
            raise ValueError("retries_by_step must be a mapping")

        frozen_retries: dict[str, int] = {}
        for step_id, count in self.retries_by_step.items():
            if not isinstance(step_id, str) or not step_id.strip():
                raise ValueError("retry step IDs must be non-empty strings")
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError("retry counts must be non-negative integers")
            frozen_retries[step_id] = count

        object.__setattr__(
            self,
            "retries_by_step",
            MappingProxyType(frozen_retries),
        )

        self.validate()

    def validate(self) -> None:
        """Validate all counters against the configured limits."""
        if self.iterations_used > self.limits.max_iterations:
            raise ValueError("iteration budget exceeded")

        if self.actions_used > self.limits.max_actions:
            raise ValueError("action budget exceeded")

        if self.replans_used > self.limits.max_replans:
            raise ValueError("replan budget exceeded")

        if any(
            count > self.limits.max_retries_per_step
            for count in self.retries_by_step.values()
        ):
            raise ValueError("retry budget exceeded")

    def consume_iteration(self) -> AgentBudget:
        """Return a new budget with one iteration consumed."""
        self.validate()
        if self.iterations_used >= self.limits.max_iterations:
            raise ValueError("iteration budget exhausted")

        return AgentBudget(
            limits=self.limits,
            iterations_used=self.iterations_used + 1,
            actions_used=self.actions_used,
            replans_used=self.replans_used,
            retries_by_step=self.retries_by_step,
        )

    def consume_action(self) -> AgentBudget:
        """Return a new budget with one action consumed."""
        self.validate()
        if self.actions_used >= self.limits.max_actions:
            raise ValueError("action budget exhausted")

        return AgentBudget(
            limits=self.limits,
            iterations_used=self.iterations_used,
            actions_used=self.actions_used + 1,
            replans_used=self.replans_used,
            retries_by_step=self.retries_by_step,
        )

    def consume_replan(self) -> AgentBudget:
        """Return a new budget with one replan consumed."""
        self.validate()
        if self.replans_used >= self.limits.max_replans:
            raise ValueError("replan budget exhausted")

        return AgentBudget(
            limits=self.limits,
            iterations_used=self.iterations_used,
            actions_used=self.actions_used,
            replans_used=self.replans_used + 1,
            retries_by_step=self.retries_by_step,
        )

    def consume_retry(self, step_id: str) -> AgentBudget:
        """Return a new budget with one retry consumed for a step."""
        self.validate()

        if not isinstance(step_id, str) or not step_id.strip():
            raise ValueError("step_id must be a non-empty string")

        current_retries = self.retries_by_step.get(step_id, 0)
        if current_retries >= self.limits.max_retries_per_step:
            raise ValueError("retry budget exhausted for step")

        updated_retries = dict(self.retries_by_step)
        updated_retries[step_id] = current_retries + 1

        return AgentBudget(
            limits=self.limits,
            iterations_used=self.iterations_used,
            actions_used=self.actions_used,
            replans_used=self.replans_used,
            retries_by_step=updated_retries,
        )



