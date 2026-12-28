import threading
import time

import pytest

from sentinel.execution.constants import TaskStatus
from sentinel.execution.executor import (
    DefaultExecutor as _DefaultExecutor,
)
from sentinel.execution.executor import (
    TaskExecutionError,
)
from sentinel.execution.task import Task
from sentinel.execution.task_invocation import TaskOperation, TaskResultPolicy
from tests.security_fixtures import identity, policy_for, task_rule


class DefaultExecutor(_DefaultExecutor):
    """Test adapter supplies explicit operation registrations and policy rules."""

    def __init__(self, max_workers=4, additional_operations=()):
        operations = (
            TaskOperation(
                "executor.add", add, result_policy=TaskResultPolicy.OWNER_JSON
            ),
            TaskOperation("executor.sleeper", sleeper),
            TaskOperation("executor.fail", fail),
            *additional_operations,
        )
        super().__init__(
            max_workers=max_workers,
            action_policy=policy_for(
                *(task_rule(operation.operation_id) for operation in operations)
            ),
            task_operations=operations,
        )

    def execute(self, task, **kwargs):
        return super().execute(task, identity=identity, **kwargs)

    def submit(self, callback, *args, **kwargs):
        return super().submit(callback, *args, identity=identity, **kwargs)

    def cancel(self, task_id, **kwargs):
        return super().cancel(task_id, identity=identity, **kwargs)

    def get_context(self, task_id, **kwargs):
        return super().get_context(task_id, identity=identity, **kwargs)


def add(a: int, b: int) -> int:
    return a + b


def sleeper() -> None:
    time.sleep(2)


def fail() -> None:
    raise ValueError("boom")


def test_cancel_submitted_task() -> None:
    executor = DefaultExecutor(max_workers=1)

    task_id = executor.submit(sleeper)

    result = executor.cancel(task_id)

    assert isinstance(result, bool)

    executor.shutdown()


def test_execute_task() -> None:
    executor = DefaultExecutor()

    task = Task(callback=add, args=(2, 3))

    result = executor.execute(task)

    assert result == 5

    context = executor.get_context(task.task_id)

    assert context is not None
    assert context.status == TaskStatus.COMPLETED
    assert context.result == 5

    executor.shutdown()


def test_failed_task() -> None:
    executor = DefaultExecutor()

    task = Task(callback=fail)

    with pytest.raises(TaskExecutionError) as raised:
        executor.execute(task)
    assert raised.value.exception_type == "ValueError"
    assert raised.value.__context__ is None
    assert "boom" not in str(raised.value)

    context = executor.get_context(task.task_id)

    assert context is not None
    assert context.status == TaskStatus.FAILED

    executor.shutdown()


def test_cancel_unknown_task() -> None:
    executor = DefaultExecutor()

    assert executor.cancel("future-task") is False

    executor.shutdown()

def test_submit() -> None:
    completed = threading.Event()

    def add_and_signal(a: int, b: int) -> int:
        result = add(a, b)
        completed.set()
        return result

    executor = DefaultExecutor(
        additional_operations=(
            TaskOperation(
                "executor.add_and_signal",
                add_and_signal,
                result_policy=TaskResultPolicy.OWNER_JSON,
            ),
        )
    )

    try:
        task_id = executor.submit(add_and_signal, 4, 6)

        assert completed.wait(timeout=2)

        context = executor.get_context(task_id)
        assert context is not None
        assert context.result == 10
        assert context.status == TaskStatus.COMPLETED
    finally:
        executor.shutdown()


def test_shutdown() -> None:
    executor = DefaultExecutor()

    executor.shutdown()

    with pytest.raises(RuntimeError):
        executor.submit(add, 1, 2)


def test_executor_stats() -> None:
    executor = DefaultExecutor()

    task = Task(callback=add, args=(1, 2))

    executor.execute(task)

    stats = executor.stats()

    assert stats["submitted"] == 1
    assert stats["completed"] == 1
    assert stats["failed"] == 0
    assert stats["cancelled"] == 0
    assert stats["expired"] == 0
    assert stats["running"] == 0

    executor.shutdown()


def test_executor_rejects_invalid_worker_count() -> None:
    with pytest.raises((ValueError, TypeError)):
        DefaultExecutor(max_workers=0)


def test_submit_after_shutdown_is_rejected() -> None:
    executor = DefaultExecutor()
    executor.shutdown()

    with pytest.raises(RuntimeError):
        executor.submit(add, 1, 2)


def test_execute_after_shutdown_is_rejected() -> None:
    executor = DefaultExecutor()
    executor.shutdown()

    task = Task(callback=add, args=(1, 2))

    with pytest.raises(RuntimeError):
        executor.execute(task)


def test_cancel_running_task_returns_false() -> None:
    started = threading.Event()
    release = threading.Event()

    def blocking_task() -> None:
        started.set()
        release.wait(timeout=5)

    executor = DefaultExecutor(
        max_workers=1,
        additional_operations=(TaskOperation("executor.blocking", blocking_task),),
    )

    task_id = executor.submit(blocking_task)

    assert started.wait(timeout=1)

    # ThreadPoolExecutor cannot cancel a task that has already started.
    assert executor.cancel(task_id) is False

    release.set()
    executor.shutdown()


def test_multiple_tasks_can_execute_concurrently() -> None:
    started_a = threading.Event()
    started_b = threading.Event()
    release = threading.Event()

    def worker_a() -> None:
        started_a.set()
        release.wait(timeout=5)

    def worker_b() -> None:
        started_b.set()
        release.wait(timeout=5)

    executor = DefaultExecutor(
        max_workers=2,
        additional_operations=(
            TaskOperation("executor.worker_a", worker_a),
            TaskOperation("executor.worker_b", worker_b),
        ),
    )

    executor.submit(worker_a)
    executor.submit(worker_b)

    assert started_a.wait(timeout=1)
    assert started_b.wait(timeout=1)

    release.set()
    executor.shutdown()

def test_shutdown_is_idempotent() -> None:
    executor = DefaultExecutor()

    executor.shutdown()
    executor.shutdown()


def test_submit_failure_rolls_back_state() -> None:
    executor = DefaultExecutor()
    original_submit = executor._pool.submit

    def failing_submit(*args: object, **kwargs: object) -> object:
        raise RuntimeError("submit failed")

    executor._pool.submit = failing_submit  # type: ignore[method-assign]

    try:
        with pytest.raises(RuntimeError, match="submit failed"):
            executor.submit(add, 1, 2)

        stats = executor.stats()
        assert stats["submitted"] == 0
        assert stats["completed"] == 0
        assert stats["failed"] == 0
        assert stats["cancelled"] == 0
    finally:
        executor._pool.submit = original_submit  # type: ignore[method-assign]
        executor.shutdown()


def test_get_context_is_safe_during_concurrent_submissions() -> None:
    executor = DefaultExecutor(max_workers=4)

    task_ids: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def submit_tasks() -> None:
        try:
            for _ in range(50):
                task_id = executor.submit(add, 1, 2)
                with lock:
                    task_ids.append(task_id)
        except BaseException as exc:
            with lock:
                errors.append(exc)

    threads = [
        threading.Thread(target=submit_tasks)
        for _ in range(4)
    ]

    try:
        for thread in threads:
            thread.start()

        for thread in threads:
            thread.join(timeout=5)

        assert all(not thread.is_alive() for thread in threads)
        assert errors == []
        assert len(task_ids) == 200

        for task_id in task_ids:
            context = executor.get_context(task_id)
            assert context is not None
    finally:
        executor.shutdown()


def test_cancel_only_marks_context_when_future_cancels() -> None:
    started = threading.Event()
    release = threading.Event()

    def blocking_task() -> None:
        started.set()
        release.wait(timeout=5)

    executor = DefaultExecutor(
        max_workers=1,
        additional_operations=(TaskOperation("executor.blocking", blocking_task),),
    )

    try:
        first_task = executor.submit(blocking_task)

        assert started.wait(timeout=1)

        second_task = executor.submit(add, 1, 2)

        assert executor.cancel(second_task) is True

        second_context = executor.get_context(second_task)
        assert second_context is not None
        assert second_context.status == TaskStatus.CANCELLED

        assert executor.cancel(first_task) is False

        first_context = executor.get_context(first_task)
        assert first_context is not None
        assert first_context.status == TaskStatus.RUNNING

    finally:
        release.set()
        executor.shutdown()


def test_direct_executor_without_policy_rejects_callback() -> None:
    executed = False

    def callback() -> None:
        nonlocal executed
        executed = True

    executor = _DefaultExecutor(
        task_operations=(TaskOperation("executor.callback", callback),)
    )
    try:
        with pytest.raises(PermissionError, match="action policy"):
            executor.execute(Task(callback=callback), identity=identity)
        assert executed is False
    finally:
        executor.shutdown()
