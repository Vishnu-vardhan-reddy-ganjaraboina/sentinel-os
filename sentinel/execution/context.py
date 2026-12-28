"""Immutable, owner-scoped task execution result views."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sentinel.execution.constants import TaskStatus


@dataclass(frozen=True, slots=True)
class TaskErrorInfo:
    """Sanitized callback failure metadata without traceback or message data."""

    exception_type: str
    message: str = "Task callback failed."


@dataclass(frozen=True, slots=True)
class ExecutionContext:
    """Read-only execution state returned only to the owning principal."""

    task_id: str
    status: TaskStatus
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result: Any = None
    error: TaskErrorInfo | None = None
    metadata: Any = None
    result_disclosed: bool = False
    timeout_exceeded: bool = False
    outcome_audit_failed: bool = False
    result_unavailable: bool = False

    @property
    def duration(self) -> float | None:
        if self.started_at is None or self.finished_at is None:
            return None
        return (self.finished_at - self.started_at).total_seconds()

    @property
    def is_finished(self) -> bool:
        return self.status in {
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
            TaskStatus.EXPIRED,
        }
