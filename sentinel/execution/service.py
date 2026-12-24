"""
High-level execution service.

This module provides a unified interface for task execution, command
execution, and process management.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from sentinel.execution.command import CommandExecutor, CommandResult
from sentinel.execution.context import ExecutionContext
from sentinel.execution.executor import DefaultExecutor
from sentinel.execution.process import ProcessManager
from sentinel.execution.task import Task, TaskInput
from sentinel.execution.task_invocation import TaskOperation
from sentinel.kernel.lifecycle import LifecycleAuthority
from sentinel.security.action_policy import ActionApproval, ActionPolicy
from sentinel.security.identity import SecurityIdentity


class ExecutorFacade:
    """Caller-facing task API without worker queues or dispatch capabilities.

    This facade prevents access through supported APIs; Python object privacy
    does not contain hostile code already running in the same process.
    """

    __slots__ = ("__executor",)

    def __init__(self, executor: DefaultExecutor) -> None:
        self.__executor = executor

    def execute(
        self,
        task: Task,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
    ) -> Any:
        return self.__executor.execute(task, identity=identity, approval=approval)

    def submit(
        self,
        callback: Callable[..., Any],
        *args: Any,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        **kwargs: Any,
    ) -> str:
        return self.__executor.submit(
            callback, *args, identity=identity, approval=approval, **kwargs
        )

    def submit_operation(
        self,
        operation_id: str,
        *args: Any,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        **kwargs: Any,
    ) -> str:
        return self.__executor.submit_operation(
            operation_id, *args, identity=identity, approval=approval, **kwargs
        )

    def submit_input(self, *args: Any, **kwargs: Any) -> str:
        return self.__executor.submit_input(*args, **kwargs)

    def cancel(self, task_id: str, *, identity: SecurityIdentity) -> bool:
        return self.__executor.cancel(task_id, identity=identity)

    def is_running(self, task_id: str, *, identity: SecurityIdentity) -> bool:
        return self.__executor.is_running(task_id, identity=identity)

    def get_context(
        self, task_id: str, *, identity: SecurityIdentity
    ) -> ExecutionContext | None:
        return self.__executor.get_context(task_id, identity=identity)

    def stats(self) -> dict[str, int]:
        return self.__executor.stats()


class ExecutionServiceFacade:
    """Public execution operations without system lifecycle controls."""

    __slots__ = ("__service",)

    def __init__(self, service: ExecutionService) -> None:
        self.__service = service

    @property
    def executor(self) -> ExecutorFacade:
        return self.__service.executor

    @property
    def command_executor(self) -> CommandExecutor:
        return self.__service.command_executor

    @property
    def process_manager(self) -> ProcessManagerFacade:
        return ProcessManagerFacade(self.__service.process_manager)

    @property
    def action_policy(self) -> ActionPolicy | None:
        return self.__service.action_policy

    def execute_task(self, *args: Any, **kwargs: Any) -> Any:
        return self.__service.execute_task(*args, **kwargs)

    def submit(self, *args: Any, **kwargs: Any) -> str:
        return self.__service.submit(*args, **kwargs)

    def submit_operation(self, *args: Any, **kwargs: Any) -> str:
        return self.__service.submit_operation(*args, **kwargs)

    def submit_input(self, *args: Any, **kwargs: Any) -> str:
        return self.__service.submit_input(*args, **kwargs)

    def cancel(self, *args: Any, **kwargs: Any) -> bool:
        return self.__service.cancel(*args, **kwargs)

    def get_context(self, *args: Any, **kwargs: Any) -> ExecutionContext | None:
        return self.__service.get_context(*args, **kwargs)

    def run_command(self, *args: Any, **kwargs: Any) -> CommandResult:
        return self.__service.run_command(*args, **kwargs)

    def run_command_checked(self, *args: Any, **kwargs: Any) -> CommandResult:
        return self.__service.run_command_checked(*args, **kwargs)

    def start_process(self, *args: Any, **kwargs: Any) -> int:
        return self.__service.start_process(*args, **kwargs)

    def wait_for_process(self, *args: Any, **kwargs: Any) -> int:
        return self.__service.wait_for_process(*args, **kwargs)

    def terminate_process(self, *args: Any, **kwargs: Any) -> None:
        self.__service.terminate_process(*args, **kwargs)

    def read_process_output(self, *args: Any, **kwargs: Any) -> tuple[str, str]:
        return self.__service.read_process_output(*args, **kwargs)


class ProcessManagerFacade:
    """Process operations without manager-wide lifecycle controls."""

    __slots__ = ("__manager",)

    def __init__(self, manager: ProcessManager) -> None:
        self.__manager = manager

    def start(self, *args: Any, **kwargs: Any) -> int:
        return self.__manager.start(*args, **kwargs)

    def wait(self, *args: Any, **kwargs: Any) -> int:
        return self.__manager.wait(*args, **kwargs)

    def terminate(self, *args: Any, **kwargs: Any) -> None:
        self.__manager.terminate(*args, **kwargs)

    def read_output(self, *args: Any, **kwargs: Any) -> tuple[str, str]:
        return self.__manager.read_output(*args, **kwargs)


class ExecutionService:
    """
    High-level service for the Execution subsystem.
    """

    def __init__(
        self,
        executor: DefaultExecutor | None = None,
        command_executor: CommandExecutor | None = None,
        process_manager: ProcessManager | None = None,
        action_policy: ActionPolicy | None = None,
        task_operations: tuple[TaskOperation, ...] = (),
        max_active_tasks: int = 1024,
        lifecycle_authority: LifecycleAuthority | None = None,
    ) -> None:
        self._executor = executor or DefaultExecutor(
            action_policy=action_policy,
            task_operations=task_operations,
            max_active_tasks=max_active_tasks,
        )
        self._executor_facade = ExecutorFacade(self._executor)
        self._service_facade = ExecutionServiceFacade(self)
        self._lifecycle_authority = lifecycle_authority
        self._action_policy = action_policy
        self._command_executor = command_executor or CommandExecutor(
            action_policy=action_policy
        )
        self._process_manager = process_manager or ProcessManager(
            action_policy=action_policy
        )
        if (
            command_executor is not None
            and command_executor.action_policy is not action_policy
        ):
            raise ValueError("command_executor must use the service action policy.")
        if (
            process_manager is not None
            and process_manager.action_policy is not action_policy
        ):
            raise ValueError("process_manager must use the service action policy.")
        if executor is not None:
            if executor.action_policy is not action_policy:
                raise ValueError("executor must use the service action policy.")
            if task_operations and (
                tuple(executor._operations.values()) != task_operations
            ):
                raise ValueError("executor must use the service task operations.")
        self._task_operations = task_operations or tuple(
            self._executor._operations.values()
        )

    @property
    def executor(self) -> ExecutorFacade:
        """Return task management methods without internal dispatch state."""
        return self._executor_facade

    @property
    def public_facade(self) -> ExecutionServiceFacade:
        """Return execution operations without shutdown authority."""
        return self._service_facade

    @property
    def command_executor(self) -> CommandExecutor:
        return self._command_executor

    @property
    def process_manager(self) -> ProcessManager:
        return self._process_manager

    # ------------------------------------------------------------------
    # Task execution
    # ------------------------------------------------------------------

    def execute_task(
        self,
        task: Task,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
    ) -> Any:
        """
        Execute a Task.
        """
        return self._executor.execute(
            task, identity=identity, approval=approval
        )

    def submit(
        self,
        callback: Callable[..., Any],
        *args: Any,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        **kwargs: Any,
    ) -> str:
        """
        Submit a callable for execution.
        """
        return self._executor.submit(
            callback,
            *args,
            identity=identity,
            approval=approval,
            **kwargs,
        )

    def submit_operation(
        self,
        operation_id: str,
        *args: Any,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        **kwargs: Any,
    ) -> str:
        """Submit through one explicitly named registered operation."""
        return self._executor.submit_operation(
            operation_id,
            *args,
            identity=identity,
            approval=approval,
            **kwargs,
        )

    def submit_input(
        self,
        operation_id: str,
        input_snapshot: TaskInput,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
    ) -> str:
        return self._executor.submit_input(
            operation_id, input_snapshot, identity=identity, approval=approval
        )

    def cancel(
        self,
        task_id: str,
        *,
        identity: SecurityIdentity,
    ) -> bool:
        """
        Cancel a submitted task.
        """
        return self._executor.cancel(task_id, identity=identity)

    def get_context(
        self,
        task_id: str,
        *,
        identity: SecurityIdentity,
    ) -> ExecutionContext | None:
        """
        Return the execution context for a task.
        """
        return self._executor.get_context(task_id, identity=identity)

    def _bind_lifecycle_authority(self, authority: object) -> None:
        if self._lifecycle_authority is None:
            if not isinstance(authority, LifecycleAuthority):
                raise TypeError("A kernel lifecycle authority is required.")
            self._lifecycle_authority = authority
        elif self._lifecycle_authority is not authority:
            raise PermissionError(
                "Execution service belongs to another lifecycle owner."
            )

    def _unbind_lifecycle_authority(self, authority: object) -> None:
        if self._lifecycle_authority is not authority:
            raise PermissionError("Execution service lifecycle owner mismatch.")
        self._lifecycle_authority = None

    def shutdown(self, *, authority: LifecycleAuthority | None = None) -> None:
        """
        Shut down all execution resources.

        Executor and process resources are both released. If multiple
        resources fail during shutdown, the first failure is preserved
        while cleanup of the remaining resource is still attempted.
        """
        if (
            self._lifecycle_authority is None
            or authority is not self._lifecycle_authority
        ):
            raise PermissionError(
                "Execution shutdown requires its lifecycle authority."
            )

        failures: list[BaseException] = []

        for component in (self._executor, self._process_manager):
            try:
                component.shutdown()
            except BaseException as exc:
                failures.append(exc)

        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise BaseExceptionGroup(
                "Execution service shutdown failed.",
                failures,
            )

    # ------------------------------------------------------------------
    # Command execution
    # ------------------------------------------------------------------

    def run_command(
        self,
        command: Sequence[str],
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
    ) -> CommandResult:
        """
        Execute a command.
        """
        return self._command_executor.run(
            command, identity=identity, approval=approval
        )

    def run_command_checked(
        self,
        command: Sequence[str],
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
    ) -> CommandResult:
        """
        Execute a command and raise on failure.
        """
        return self._command_executor.run_checked(
            command, identity=identity, approval=approval
        )

    # ------------------------------------------------------------------
    # Process management
    # ------------------------------------------------------------------

    def start_process(
        self,
        command: Sequence[str],
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
    ) -> int:
        """
        Start a long-running process.
        """
        return self._process_manager.start(
            command, identity=identity, approval=approval
        )

    def wait_for_process(
        self,
        timeout: float | None = None,
        *,
        identity: SecurityIdentity | None = None,
    ) -> int:
        """
        Wait for the running process.
        """
        self._require_owner(identity)
        return self._process_manager.wait(timeout, identity=identity)

    def terminate_process(self, *, identity: SecurityIdentity | None = None) -> None:
        """
        Terminate the running process.
        """
        self._require_owner(identity)
        self._process_manager.terminate(identity=identity)

    def read_process_output(
        self,
        *,
        identity: SecurityIdentity | None = None,
    ) -> tuple[str, str]:
        """
        Read stdout and stderr from the managed process.
        """
        self._require_owner(identity)
        return self._process_manager.read_output(identity=identity)

    @property
    def action_policy(self) -> ActionPolicy | None:
        """Return the configured policy boundary, if any."""
        return self._action_policy

    def _require_owner(self, identity: SecurityIdentity | None) -> None:
        if identity is None or self._process_manager.owner_id != identity.id:
            raise PermissionError("Identity does not own the managed process.")
