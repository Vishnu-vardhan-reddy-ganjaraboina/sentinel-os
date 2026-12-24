import sys
import threading

from sentinel.execution.constants import TaskStatus
from sentinel.execution.service import ExecutionService
from sentinel.execution.task import Task
from sentinel.execution.task_invocation import TaskOperation, TaskResultPolicy
from sentinel.kernel.lifecycle import LifecycleAuthority
from tests.security_fixtures import (
    host_rules,
    identity,
    policy_for,
    task_rule,
)


def add(a: int, b: int) -> int:
    return a + b


def make_policy(*operations: TaskOperation):
    return policy_for(
        *(task_rule(operation.operation_id) for operation in operations),
        *host_rules([sys.executable, "--version"]),
    )


def owned_service(**kwargs):
    authority = LifecycleAuthority()
    return ExecutionService(lifecycle_authority=authority, **kwargs), authority


def test_execute_task():
    operation = TaskOperation(
        "service.add", add, result_policy=TaskResultPolicy.OWNER_JSON
    )
    service, authority = owned_service(
        action_policy=make_policy(operation),
        task_operations=(operation,),
    )

    task = Task(callback=add, args=(3, 4))

    result = service.execute_task(task, identity=identity)

    assert result == 7

    context = service.get_context(task.task_id, identity=identity)

    assert context is not None
    assert context.status == TaskStatus.COMPLETED
    service.shutdown(authority=authority)


def test_submit():
    completed = threading.Event()

    def add_and_signal(a: int, b: int) -> int:
        result = add(a, b)
        completed.set()
        return result

    operation = TaskOperation(
        "service.add_and_signal",
        add_and_signal,
        result_policy=TaskResultPolicy.OWNER_JSON,
    )
    service, authority = owned_service(
        action_policy=policy_for(
            task_rule(operation.operation_id), *host_rules([sys.executable])
        ),
        task_operations=(operation,),
    )

    try:
        task_id = service.submit(add_and_signal, 10, 20, identity=identity)

        assert completed.wait(timeout=2)

        context = service.get_context(task_id, identity=identity)
        assert context is not None
        assert context.result == 30
        assert context.status == TaskStatus.COMPLETED
    finally:
        service.shutdown(authority=authority)


def test_run_command():
    service, authority = owned_service(action_policy=make_policy())

    result = service.run_command(
        [sys.executable, "--version"], identity=identity
    )

    assert result.succeeded
    service.shutdown(authority=authority)


def test_process():
    service, authority = owned_service(action_policy=make_policy())

    pid = service.start_process(
        [sys.executable, "-c", "print('hello')"], identity=identity
    )

    assert isinstance(pid, int)

    service.wait_for_process(identity=identity)

    stdout, stderr = service.read_process_output(identity=identity)

    assert "hello" in stdout
    assert stderr == ""
    service.shutdown(authority=authority)


def test_shutdown():
    service, authority = owned_service()

    service.shutdown(authority=authority)

    assert service.executor is not None

def test_shutdown_cleans_up_process_manager_when_executor_fails():
    service, authority = owned_service()
    process_shutdown_called = False

    def fail_executor_shutdown():
        raise RuntimeError("executor shutdown failed")

    def track_process_shutdown():
        nonlocal process_shutdown_called
        process_shutdown_called = True

    service._executor.shutdown = fail_executor_shutdown
    service.process_manager.shutdown = track_process_shutdown

    import pytest

    with pytest.raises(RuntimeError, match="executor shutdown failed"):
        service.shutdown(authority=authority)

    assert process_shutdown_called


def test_shutdown_cleans_up_executor_when_process_manager_fails():
    service, authority = owned_service()
    executor_shutdown_called = False

    def track_executor_shutdown():
        nonlocal executor_shutdown_called
        executor_shutdown_called = True

    def fail_process_shutdown():
        raise RuntimeError("process shutdown failed")

    service._executor.shutdown = track_executor_shutdown
    service.process_manager.shutdown = fail_process_shutdown

    import pytest

    with pytest.raises(RuntimeError, match="process shutdown failed"):
        service.shutdown(authority=authority)

    assert executor_shutdown_called



def test_shutdown_cleans_up_process_manager_when_executor_is_interrupted():
    service, authority = owned_service()
    process_shutdown_called = False

    def interrupt_executor_shutdown():
        raise KeyboardInterrupt()

    def track_process_shutdown():
        nonlocal process_shutdown_called
        process_shutdown_called = True

    service._executor.shutdown = interrupt_executor_shutdown
    service.process_manager.shutdown = track_process_shutdown

    import pytest

    with pytest.raises(KeyboardInterrupt):
        service.shutdown(authority=authority)

    assert process_shutdown_called
