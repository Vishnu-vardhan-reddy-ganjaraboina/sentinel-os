"""
Kernel runtime service for the Execution subsystem.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from sentinel.execution.command import CommandResult
from sentinel.execution.context import ExecutionContext
from sentinel.execution.isolated_worker import IsolatedWorker
from sentinel.execution.service import ExecutionService, ExecutionServiceFacade
from sentinel.execution.task import Task, TaskInput
from sentinel.execution.task_invocation import TaskOperation
from sentinel.kernel.lifecycle import LifecycleAuthority
from sentinel.kernel.service import Service
from sentinel.security.action_policy import ActionApproval, ActionPolicy
from sentinel.security.identity import SecurityIdentity


class ExecutionRuntimeService(Service):
    """
    Kernel-managed runtime wrapper for ExecutionService.

    The runtime service exposes the Execution subsystem API directly
    while retaining Kernel lifecycle management.

    ExecutionService owns disposable executor resources, so a stopped
    runtime creates a fresh ExecutionService when started again.
    """

    def __init__(
        self,
        execution: ExecutionService | None = None,
        *,
        action_policy: ActionPolicy | None = None,
        isolated_worker: IsolatedWorker | None = None,
        task_operations: tuple[TaskOperation, ...] = (),
        max_active_tasks: int = 1024,
    ) -> None:
        super().__init__(
            "execution",
            dependencies=(),
        )

        self._execution = (
            execution
            if execution is not None
            else ExecutionService(
                action_policy=action_policy,
                task_operations=task_operations,
                max_active_tasks=max_active_tasks,
            )
        )
        self._action_policy = (
            execution.action_policy if execution is not None else action_policy
        )
        if isolated_worker is not None and not isinstance(
            isolated_worker,
            IsolatedWorker,
        ):
            raise TypeError("isolated_worker must be an IsolatedWorker or None.")
        if (
            isolated_worker is not None
            and self._action_policy is not None
            and isolated_worker.action_policy is not self._action_policy
        ):
            raise ValueError("worker must use the execution ActionPolicy.")
        self._isolated_worker = isolated_worker
        if (
            execution is not None
            and action_policy is not None
            and execution.action_policy is not action_policy
        ):
            raise ValueError("execution must use the supplied action policy.")

        self._initialized = False
        self._started_once = False
        self._lifecycle_authority: LifecycleAuthority | None = None
        self._task_operations = (
            task_operations if execution is None else execution._task_operations
        )
        self._max_active_tasks = max_active_tasks

    @property
    def execution(self) -> ExecutionServiceFacade:
        """Return execution operations without system lifecycle authority."""
        return self._execution.public_facade

    @property
    def isolated_worker(self) -> IsolatedWorker | None:
        """Return the worker configured with this runtime's ActionPolicy."""
        return self._isolated_worker

    def execute_task(
        self,
        task: Task,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
    ) -> Any:
        """Execute a task."""
        return self._execution.execute_task(task, identity=identity, approval=approval)

    def submit(
        self,
        callback: Callable[..., Any],
        *args: Any,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        **kwargs: Any,
    ) -> str:
        """Submit a callable for execution."""
        return self._execution.submit(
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
        return self._execution.submit_operation(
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
        return self._execution.submit_input(
            operation_id, input_snapshot, identity=identity, approval=approval
        )

    def operation_version(self, operation_id: str) -> str | None:
        """Return a registered operation's version, without exposing its callback."""
        if not isinstance(operation_id, str):
            return None
        return next(
            (
                operation.version
                for operation in self._task_operations
                if operation.operation_id == operation_id
            ),
            None,
        )

    def cancel(
        self,
        task_id: str,
        *,
        identity: SecurityIdentity,
    ) -> bool:
        """Cancel a submitted task."""
        return self._execution.cancel(task_id, identity=identity)

    def get_context(
        self,
        task_id: str,
        *,
        identity: SecurityIdentity,
    ) -> ExecutionContext | None:
        """Return the execution context for a task."""
        return self._execution.get_context(task_id, identity=identity)

    def run_command(
        self,
        command: Sequence[str],
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
    ) -> CommandResult:
        """Execute a command."""
        return self._execution.run_command(
            command,
            identity=identity,
            approval=approval,
        )

    def run_command_checked(
        self,
        command: Sequence[str],
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
    ) -> CommandResult:
        """Execute a command and raise on failure."""
        return self._execution.run_command_checked(
            command, identity=identity, approval=approval
        )

    def start_process(
        self,
        command: Sequence[str],
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
    ) -> int:
        """Start a long-running process."""
        return self._execution.start_process(
            command,
            identity=identity,
            approval=approval,
        )

    def wait_for_process(
        self,
        timeout: float | None = None,
        *,
        identity: SecurityIdentity | None = None,
    ) -> int:
        """Wait for the running process."""
        return self._execution.wait_for_process(timeout, identity=identity)

    def terminate_process(self, *, identity: SecurityIdentity | None = None) -> None:
        """Terminate the running process."""
        self._execution.terminate_process(identity=identity)

    def read_process_output(
        self,
        *,
        identity: SecurityIdentity | None = None,
    ) -> tuple[str, str]:
        """Read stdout and stderr from the managed process."""
        return self._execution.read_process_output(identity=identity)

    def _bind_lifecycle_authority(self, authority: object) -> None:
        super()._bind_lifecycle_authority(authority)
        if not isinstance(authority, LifecycleAuthority):
            super()._unbind_lifecycle_authority(authority)
            raise TypeError("A kernel lifecycle authority is required.")
        if (
            self._lifecycle_authority is not None
            and self._lifecycle_authority is not authority
        ):
            raise PermissionError("Execution runtime belongs to another kernel.")
        try:
            self._execution._bind_lifecycle_authority(authority)
        except BaseException:
            super()._unbind_lifecycle_authority(authority)
            raise
        self._lifecycle_authority = authority

    def _unbind_lifecycle_authority(self, authority: object) -> None:
        if authority is not self._lifecycle_authority:
            raise PermissionError("Execution runtime lifecycle owner mismatch.")
        if self._initialized:
            raise RuntimeError("Cannot release a running execution runtime.")
        self._execution._unbind_lifecycle_authority(authority)
        self._lifecycle_authority = None
        super()._unbind_lifecycle_authority(authority)

    def _initialize_from_lifecycle(self, authority: object) -> None:
        if authority is not self._lifecycle_authority or authority is None:
            raise PermissionError("Execution initialization requires its kernel.")
        self._initialize()

    def initialize(self) -> None:
        """Initialization is owned by the Kernel lifecycle manager."""
        raise PermissionError("Execution initialization is lifecycle-controlled.")

    def _initialize(self) -> None:
        """
        Initialize execution resources.

        ExecutionService creates its executor resources during
        construction. A runtime restart therefore creates a fresh
        ExecutionService after the previous execution service has
        been shut down.
        """
        if self._initialized:
            return

        if self._started_once:
            self._execution = ExecutionService(
                action_policy=self._action_policy,
                task_operations=self._task_operations,
                max_active_tasks=self._max_active_tasks,
                lifecycle_authority=self._lifecycle_authority,
            )

        self._initialized = True
        self._started_once = True

    def shutdown(self) -> None:
        """
        Shut down execution resources.

        Shutdown is idempotent.
        """
        raise PermissionError("Execution shutdown is lifecycle-controlled.")

    def _shutdown_from_lifecycle(self, authority: object) -> None:
        if authority is not self._lifecycle_authority or authority is None:
            raise PermissionError("Execution shutdown requires its kernel.")
        if not self._initialized:
            return

        self._execution.shutdown(authority=authority)
        self._initialized = False

    def health(self) -> dict[str, bool]:
        """Return execution service health information."""
        return {
            "healthy": self._initialized,
        }
