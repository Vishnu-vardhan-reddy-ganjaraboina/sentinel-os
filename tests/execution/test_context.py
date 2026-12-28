from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta

import pytest

from sentinel.execution.constants import TaskStatus
from sentinel.execution.context import ExecutionContext, TaskErrorInfo


def test_initial_state() -> None:
    context = ExecutionContext(task_id="task-1", status=TaskStatus.PENDING)

    assert context.task_id == "task-1"
    assert context.status == TaskStatus.PENDING
    assert context.duration is None
    assert context.is_finished is False


def test_context_is_an_immutable_view() -> None:
    started = datetime.now(UTC)
    context = ExecutionContext(
        task_id="task-1",
        status=TaskStatus.COMPLETED,
        started_at=started,
        finished_at=started + timedelta(seconds=1),
        result=123,
    )

    assert context.duration == 1
    assert context.is_finished is True
    with pytest.raises(FrozenInstanceError):
        context.status = TaskStatus.FAILED  # type: ignore[misc]


def test_error_view_contains_no_exception_object_or_traceback() -> None:
    error = TaskErrorInfo("ValueError")
    context = ExecutionContext(
        task_id="task-1",
        status=TaskStatus.FAILED,
        error=error,
    )

    assert context.error == error
    assert "traceback" not in repr(context).lower()
