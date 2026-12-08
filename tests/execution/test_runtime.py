"""
Tests for the Sentinel Execution runtime service.
"""

from __future__ import annotations

import sys
import threading
import time

from sentinel.execution.command import CommandResult
from sentinel.execution.context import ExecutionContext
from sentinel.execution.runtime import ExecutionRuntimeService
from sentinel.execution.service import ExecutionServiceFacade
from sentinel.execution.task import Task
from sentinel.execution.task_invocation import TaskOperation, TaskResultPolicy
from sentinel.kernel.kernel import Kernel
from sentinel.kernel.service import Service
from tests.security_fixtures import host_rules, identity, policy_for, task_rule


def add(a: int, b: int) -> int:
    return a + b


def authorized_runtime(
    additional_operations: tuple[TaskOperation, ...] = (),
) -> ExecutionRuntimeService:
    operation = TaskOperation(
        "runtime.add", add, result_policy=TaskResultPolicy.OWNER_JSON
    )
    operations = (operation, *additional_operations)
    return ExecutionRuntimeService(
        action_policy=policy_for(
            *(task_rule(item.operation_id) for item in operations),
            *host_rules([sys.executable, "--version"]),
        ),
        task_operations=operations,
    )


def shutdown_as_kernel_owner(runtime: ExecutionRuntimeService) -> None:
    kernel = Kernel()
    kernel.register(runtime)
    kernel.boot()
    kernel.shutdown()


def test_runtime_name() -> None:
    runtime = ExecutionRuntimeService()

    assert runtime.name == "execution"


def test_runtime_dependencies() -> None:
    runtime = ExecutionRuntimeService()

    assert runtime.dependencies == ()


def test_runtime_default_service() -> None:
    runtime = ExecutionRuntimeService()

    assert isinstance(
        runtime.execution,
        ExecutionServiceFacade,
    )


def test_runtime_is_service() -> None:
    runtime = ExecutionRuntimeService()

    assert isinstance(runtime, Service)


def test_runtime_health_before_initialize() -> None:
    runtime = ExecutionRuntimeService()

    assert runtime.health() == {
        "healthy": False,
    }


def test_runtime_initialize() -> None:
    runtime = ExecutionRuntimeService()

    import pytest

    with pytest.raises(PermissionError, match="lifecycle-controlled"):
        runtime.initialize()
    kernel = Kernel()
    kernel.register(runtime)
    kernel.boot()

    assert runtime.health() == {
        "healthy": True,
    }
    kernel.shutdown()


def test_runtime_initialize_is_idempotent() -> None:
    runtime = ExecutionRuntimeService()

    kernel = Kernel()
    kernel.register(runtime)
    kernel.start("execution")
    import pytest

    with pytest.raises(PermissionError, match="lifecycle-controlled"):
        runtime.initialize()

    assert runtime.health() == {
        "healthy": True,
    }
    kernel.shutdown()


def test_runtime_shutdown() -> None:
    runtime = ExecutionRuntimeService()

    import pytest

    with pytest.raises(PermissionError, match="lifecycle-controlled"):
        runtime.shutdown()
    shutdown_as_kernel_owner(runtime)

    assert runtime.health() == {
        "healthy": False,
    }


def test_runtime_shutdown_is_idempotent() -> None:
    runtime = ExecutionRuntimeService()

    shutdown_as_kernel_owner(runtime)
    import pytest

    with pytest.raises(PermissionError, match="lifecycle-controlled"):
        runtime.shutdown()

    assert runtime.health() == {
        "healthy": False,
    }


def test_runtime_initialize_after_shutdown_restarts() -> None:
    runtime = ExecutionRuntimeService()

    first_execution = runtime.execution

    kernel = Kernel()
    kernel.register(runtime)
    kernel.boot()
    kernel.shutdown()
    kernel.start("execution")

    assert runtime.health() == {
        "healthy": True,
    }
    kernel.shutdown()
    assert runtime.execution is not first_execution


def test_runtime_exposes_underlying_service_components() -> None:
    runtime = ExecutionRuntimeService()

    assert runtime.execution.executor is not None
    assert runtime.execution.command_executor is not None
    assert runtime.execution.process_manager is not None
    assert not hasattr(runtime.execution.process_manager, "shutdown")
    assert not hasattr(runtime.execution.executor, "_run_task")
    assert not hasattr(runtime.execution.executor, "_records")


def test_runtime_delegates_execute_task() -> None:
    runtime = authorized_runtime()

    task = Task(
        callback=add,
        args=(2, 3),
    )

    result = runtime.execute_task(task, identity=identity)

    assert result == 5


def test_runtime_delegates_submit() -> None:
    completed = threading.Event()

    def add_and_signal(a: int, b: int) -> int:
        result = add(a, b)
        completed.set()
        return result

    operation = TaskOperation(
        "runtime.add_and_signal",
        add_and_signal,
        result_policy=TaskResultPolicy.OWNER_JSON,
    )
    runtime = authorized_runtime((operation,))

    try:
        task_id = runtime.submit(add_and_signal, 4, 6, identity=identity)

        assert completed.wait(timeout=2)

        context = runtime.get_context(task_id, identity=identity)
        assert isinstance(context, ExecutionContext)
        assert context.result == 10
    finally:
        shutdown_as_kernel_owner(runtime)


def test_runtime_delegates_cancel() -> None:
    runtime = ExecutionRuntimeService()

    result = runtime.cancel("unknown-task", identity=identity)

    assert result is False


def test_runtime_delegates_get_context() -> None:
    runtime = authorized_runtime()

    task = Task(
        callback=add,
        args=(5, 7),
    )

    runtime.execute_task(task, identity=identity)

    context = runtime.get_context(task.task_id, identity=identity)

    assert isinstance(context, ExecutionContext)
    assert context.result == 12
    shutdown_as_kernel_owner(runtime)


def test_runtime_delegates_run_command() -> None:
    runtime = authorized_runtime()

    result = runtime.run_command(
        [
            sys.executable,
            "--version",
        ],
        identity=identity,
    )

    assert isinstance(result, CommandResult)
    assert result.succeeded
    assert "Python" in result.stdout or "Python" in result.stderr
    shutdown_as_kernel_owner(runtime)


def test_runtime_delegates_run_command_checked() -> None:
    runtime = authorized_runtime()

    result = runtime.run_command_checked(
        [
            sys.executable,
            "--version",
        ],
        identity=identity,
    )

    assert isinstance(result, CommandResult)
    assert result.succeeded
    shutdown_as_kernel_owner(runtime)


def test_runtime_delegates_start_process() -> None:
    runtime = authorized_runtime()

    try:
        pid = runtime.start_process(
            [
                sys.executable,
                "-c",
                "print('hello')",
            ],
            identity=identity,
        )

        assert isinstance(pid, int)
    finally:
        runtime.terminate_process(identity=identity)
        shutdown_as_kernel_owner(runtime)


def test_runtime_delegates_wait_for_process() -> None:
    runtime = authorized_runtime()

    try:
        runtime.start_process(
            [
                sys.executable,
                "-c",
                "print('hello')",
            ],
            identity=identity,
        )

        exit_code = runtime.wait_for_process(identity=identity)

        assert exit_code == 0
    finally:
        runtime.terminate_process(identity=identity)
        shutdown_as_kernel_owner(runtime)


def test_runtime_delegates_read_process_output() -> None:
    runtime = authorized_runtime()

    runtime.start_process(
        [
            sys.executable,
            "-c",
            "print('hello')",
        ],
        identity=identity,
    )

    stdout, stderr = runtime.read_process_output(identity=identity)

    assert "hello" in stdout
    assert stderr == ""
    shutdown_as_kernel_owner(runtime)


def test_runtime_delegates_terminate_process() -> None:
    runtime = authorized_runtime()

    runtime.start_process(
        [
            sys.executable,
            "-c",
            "import time; time.sleep(5)",
        ],
        identity=identity,
    )

    runtime.terminate_process(identity=identity)

    # Allow the subprocess handle to settle before the runtime object
    # is discarded.
    time.sleep(0.05)
    shutdown_as_kernel_owner(runtime)
