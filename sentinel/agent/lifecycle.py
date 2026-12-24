"""Trusted execution-lifecycle primitives for Agent dispatch hardening.

This module is deliberately descriptive: it does not authorize actions, grant
retries, or assert provenance. The caller at a trusted execution boundary must
construct and validate the correlation record.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class ExecutionLifecycle(StrEnum):
    NOT_STARTED = "not_started"
    STARTED = "started"
    COMPLETED = "completed"
    AMBIGUOUS = "ambiguous"


class AuditLifecycle(StrEnum):
    NOT_ATTEMPTED = "not_attempted"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class PreGrantCorrelation:
    """Observability-only correlation before a dispatch grant exists."""

    goal_id: str
    plan_id: str
    step_id: str
    attempt_id: str
    request_id: str
    capability_id: str

    def __post_init__(self) -> None:
        for field in self.__dataclass_fields__:
            value = getattr(self, field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field} must be a non-empty string")


@dataclass(frozen=True, slots=True)
class DispatchCorrelation:
    goal_id: str
    plan_id: str
    step_id: str
    attempt_id: str
    request_id: str
    capability_id: str
    grant_id: str

    def __post_init__(self) -> None:
        for field in self.__dataclass_fields__:
            value = getattr(self, field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field} must be a non-empty string")


@dataclass(frozen=True, slots=True)
class LifecycleEvidence:
    correlation: DispatchCorrelation
    execution: ExecutionLifecycle
    audit: AuditLifecycle = AuditLifecycle.NOT_ATTEMPTED
    detail: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.correlation, DispatchCorrelation):
            raise TypeError("correlation must be DispatchCorrelation")
        if not isinstance(self.execution, ExecutionLifecycle):
            raise TypeError("execution must be ExecutionLifecycle")
        if not isinstance(self.audit, AuditLifecycle):
            raise TypeError("audit must be AuditLifecycle")
        if self.detail is not None and not isinstance(self.detail, str):
            raise TypeError("detail must be a string or None")

    def to_dict(self) -> dict[str, Any]:
        return {
            "correlation": {
                name: getattr(self.correlation, name)
                for name in self.correlation.__dataclass_fields__
            },
            "execution": self.execution.value,
            "audit": self.audit.value,
            "detail": self.detail,
        }


def classify_boundary_exception(
    *, callback_started: bool, callback_returned: bool
) -> ExecutionLifecycle:
    """Fail closed: exception evidence alone never implies no side effects."""
    if callback_returned:
        return ExecutionLifecycle.COMPLETED
    if callback_started:
        return ExecutionLifecycle.AMBIGUOUS
    return ExecutionLifecycle.NOT_STARTED
