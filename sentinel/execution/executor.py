"""Receipt-gated executor for registered task operations."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import RLock
from types import MappingProxyType
from typing import Any

from sentinel.execution.constants import (
    DEFAULT_MAX_WORKERS,
    MAX_TASK_RESULT_BYTES,
    TaskStatus,
)
from sentinel.execution.context import ExecutionContext, TaskErrorInfo
from sentinel.execution.interfaces import Executor
from sentinel.execution.task import Task, TaskInput
from sentinel.execution.task_invocation import (
    TaskInvocation,
    TaskOperation,
    TaskResultPolicy,
    _validate_json_value,
    freeze_json,
    thaw,
)
from sentinel.security.action_policy import (
    ActionApproval,
    ActionPolicy,
    ProposedAction,
)
from sentinel.security.identity import SecurityIdentity


class TaskOutcomeAuditError(RuntimeError):
    """Raised when outcome audit failed after the callback already completed."""

    side_effect_completed = True

    def __init__(self) -> None:
        super().__init__(
            "Task callback completed, but outcome audit recording failed. "
            "The callback will not be retried."
        )


class TaskResultDisclosureError(RuntimeError):
    """Callback completed, but its result violated the registered disclosure policy."""

    side_effect_completed = True

    def __init__(self) -> None:
        super().__init__(
            "Task callback completed, but its result could not be disclosed."
        )


class TaskExecutionError(RuntimeError):
    """Sanitized callback failure that carries no original exception data."""

    def __init__(self, exception_type: str) -> None:
        self.exception_type = exception_type
        super().__init__(f"Task callback failed ({exception_type}).")


class TaskAdmissionError(PermissionError):
    """Sanitized failure that prevented task callback admission."""

    def __init__(self, failure_type: str) -> None:
        self.failure_type = failure_type
        super().__init__("Task was not admitted.")


class TaskCapacityExceededError(RuntimeError):
    """Raised when pending and running task capacity is exhausted."""


class _AdmissionCancelled(Exception):
    """Internal signal for cancellation winning before callback admission."""


@dataclass(slots=True)
class _TaskRecord:
    identity: SecurityIdentity | None
    invocation: TaskInvocation | None
    approval: ActionApproval | None
    token: object
    status: TaskStatus = TaskStatus.PENDING
    admitting: bool = False
    cancel_requested: bool = False
    started_at: datetime | None = None
    finished_at: datetime | None = None
    started_monotonic: float | None = None
    result: Any = None
    result_unavailable: bool = False
    result_disclosed: bool = False
    error: TaskErrorInfo | None = None
    metadata: Any = None
    timeout_exceeded: bool = False
    outcome_audit_failed: bool = False
    future: Future[Any] | None = None


class DefaultExecutor(Executor):
    """Thread pool that executes only explicitly registered task callbacks.

    Task timeout is a soft elapsed-time limit: Python threads cannot safely be
    forcefully terminated. The executor reports whether a callback exceeded
    the configured duration after it returns. Queued work has a separate TTL.
    """

    def __init__(
        self,
        max_workers: int = DEFAULT_MAX_WORKERS,
        *,
        action_policy: ActionPolicy | None = None,
        task_operations: tuple[TaskOperation, ...] = (),
        queue_ttl_seconds: float = 300.0,
        terminal_record_limit: int = 1024,
        max_active_tasks: int = 1024,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if (
            isinstance(queue_ttl_seconds, bool)
            or not isinstance(queue_ttl_seconds, (int, float))
            or not math.isfinite(queue_ttl_seconds)
            or queue_ttl_seconds <= 0
        ):
            raise ValueError("queue_ttl_seconds must be finite and positive.")
        if (
            isinstance(terminal_record_limit, bool)
            or not isinstance(terminal_record_limit, int)
            or terminal_record_limit < 1
        ):
            raise ValueError("terminal_record_limit must be a positive integer.")
        if (
            isinstance(max_active_tasks, bool)
            or not isinstance(max_active_tasks, int)
            or max_active_tasks < 1
        ):
            raise ValueError("max_active_tasks must be a positive integer.")
        if not isinstance(task_operations, tuple) or not all(
            isinstance(operation, TaskOperation) for operation in task_operations
        ):
            raise TypeError("task_operations must be a tuple of TaskOperation values.")

        by_id = {operation.operation_id: operation for operation in task_operations}
        if len(by_id) != len(task_operations):
            raise ValueError("Task operation IDs must be unique.")
        self._operations = MappingProxyType(by_id)
        self._queue_ttl_seconds = float(queue_ttl_seconds)
        self._terminal_record_limit = terminal_record_limit
        self._max_active_tasks = max_active_tasks
        self._clock = clock
        self._pool = ThreadPoolExecutor(max_workers=max_workers)
        self._action_policy = action_policy
        self._records: dict[str, _TaskRecord] = {}
        self._active_reservations = 0
        self._shutdown = False
        self._lock = RLock()
        self._submitted = 0
        self._completed = 0
        self._failed = 0
        self._cancelled = 0
        self._expired = 0

    def submit(
        self,
        callback: Any,
        *args: Any,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        **kwargs: Any,
    ) -> str:
        task = Task(callback=callback, input_snapshot=_make_task_input(args, kwargs))
        return self._submit_task(task, identity=identity, approval=approval)

    def submit_operation(
        self,
        operation_id: str,
        *args: Any,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        **kwargs: Any,
    ) -> str:
        operation = self._operations.get(operation_id)
        if operation is None:
            raise PermissionError("Task operation is not registered.")
        task = Task(
            callback=operation.callback,
            input_snapshot=_make_task_input(args, kwargs),
            operation_id=operation_id,
        )
        return self._submit_task(task, identity=identity, approval=approval)

    def submit_input(
        self,
        operation_id: str,
        input_snapshot: TaskInput,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
    ) -> str:
        """Queue structured input from an immutable canonical TaskInput."""
        operation = self._operations.get(operation_id)
        if operation is None:
            raise PermissionError("Task operation is not registered.")
        task = Task(
            callback=operation.callback,
            input_snapshot=input_snapshot,
            operation_id=operation_id,
        )
        return self._submit_task(task, identity=identity, approval=approval)

    def _submit_task(
        self,
        task: Task,
        *,
        identity: SecurityIdentity | None,
        approval: ActionApproval | None,
    ) -> str:
        invocation, record = self._prepare(task, identity, approval)
        task_id = invocation.task_id
        policy = self._require_policy()
        self._reserve_task_slot(task_id)
        try:
            policy.authorize_queued_intent(identity, invocation.action)
        except BaseException:
            self._release_task_reservation()
            raise
        with self._lock:
            self._active_reservations -= 1
            self._ensure_accepting_work()
            if task_id in self._records:
                raise ValueError("Task IDs cannot be reused by this executor.")
            self._records[task_id] = record
            self._submitted += 1
            submit_error: BaseException | None = None
            try:
                future = self._pool.submit(
                    self._run_task,
                    task_id,
                    record.token,
                )
                record.future = future

                def forget_future(completed: Future[Any]) -> None:
                    self._forget_future(task_id, completed)

                future.add_done_callback(forget_future)
            except BaseException as exc:
                self._records.pop(task_id, None)
                self._submitted -= 1
                submit_error = exc
        if submit_error is not None:
            try:
                self._require_policy().record_outcome(
                    identity,
                    invocation.action,
                    succeeded=False,
                    detail="submission_failed",
                )
            except Exception:
                pass
            raise submit_error
        return task_id

    def execute(
        self,
        task: Task,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
    ) -> Any:
        invocation, record = self._prepare(task, identity, approval)
        task_id = invocation.task_id
        policy = self._require_policy()
        self._reserve_task_slot(task_id)
        try:
            policy.authorize_queued_intent(identity, invocation.action)
        except BaseException:
            self._release_task_reservation()
            raise
        with self._lock:
            self._active_reservations -= 1
            self._ensure_accepting_work()
            if task_id in self._records:
                raise ValueError("Task IDs cannot be reused by this executor.")
            self._records[task_id] = record
            self._submitted += 1
        return self._run_task(task_id, record.token)

    def _prepare(
        self,
        task: Task,
        identity: SecurityIdentity | None,
        approval: ActionApproval | None,
    ) -> tuple[TaskInvocation, _TaskRecord]:
        if not isinstance(task, Task):
            raise TypeError("task must be a Task instance.")
        if not isinstance(identity, SecurityIdentity):
            raise PermissionError("An authenticated identity is required.")
        invocation = TaskInvocation.capture(
            task,
            tuple(self._operations.values()),
            identity,
            queue_ttl_seconds=self._queue_ttl_seconds,
            now=self._clock(),
        )
        invocation_data = thaw(invocation.action.arguments)
        _validate_json_value(invocation_data, path="invocation")
        return invocation, _TaskRecord(
            identity=identity,
            invocation=invocation,
            approval=approval,
            token=object(),
            metadata=invocation.metadata_snapshot(),
        )

    def _run_task(self, task_id: str, dispatch_token: object) -> Any:
        """Worker boundary; a scheduled token is required and receipt is consumed."""
        with self._lock:
            record = self._records.get(task_id)
            if (
                record is None
                or record.token is not dispatch_token
                or record.status is not TaskStatus.PENDING
                or record.admitting
            ):
                raise PermissionError("Task dispatch is invalid or already claimed.")
            record.admitting = True
            invocation = record.invocation
            if invocation is None:
                raise PermissionError("Task invocation is unavailable.")
            expired = self._clock() >= invocation.expires_at
            cancelled = record.cancel_requested or self._shutdown

        if expired or cancelled:
            self._finish_before_callback(
                task_id,
                record,
                TaskStatus.EXPIRED if expired else TaskStatus.CANCELLED,
                detail="expired" if expired else "cancelled",
            )
            if expired:
                raise TimeoutError("Queued task expired before admission.")
            raise _AdmissionCancelled("Task was cancelled before admission.")

        policy = self._require_policy()
        admission_failure: str | None = None
        admission_cancelled = False
        admission_committed = False
        try:
            receipt = policy.authorize_and_issue_receipt(
                record.identity,
                invocation.action,
                approval=record.approval,
            )

            def mark_admitted() -> bool:
                with self._lock:
                    if (
                        self._records.get(task_id) is not record
                        or record.status is not TaskStatus.PENDING
                        or record.cancel_requested
                        or self._shutdown
                        or self._clock() >= invocation.expires_at
                    ):
                        return False

                    # Linearization point: while SecurityManager still holds
                    # its permission lock, this lock-protected transition wins
                    # against cancellation/shutdown. Audit ran before both locks.
                    record.admitting = False
                    record.status = TaskStatus.RUNNING
                    record.started_at = datetime.now(UTC)
                    record.started_monotonic = self._clock()
                    return True

            admission_committed = policy.consume_receipt(
                receipt,
                record.identity,
                invocation.action,
                on_admitted=mark_admitted,
            )
        except BaseException as exc:
            with self._lock:
                admission_cancelled = record.cancel_requested or isinstance(
                    exc, _AdmissionCancelled
                )
            if admission_cancelled:
                self._finish_before_callback(
                    task_id, record, TaskStatus.CANCELLED, detail="cancelled"
                )
            else:
                admission_failure = type(exc).__name__
                self._finish_admission_failure(task_id, record, exc)
        if not admission_committed and admission_failure is None:
            with self._lock:
                admission_cancelled = (
                    record.cancel_requested
                    or self._shutdown
                    or self._clock() >= invocation.expires_at
                )
            if admission_cancelled:
                self._finish_before_callback(
                    task_id,
                    record,
                    TaskStatus.EXPIRED
                    if self._clock() >= invocation.expires_at
                    else TaskStatus.CANCELLED,
                    detail=(
                        "expired"
                        if self._clock() >= invocation.expires_at
                        else "cancelled"
                    ),
                )
            else:
                admission_failure = "AdmissionNotCommitted"
                self._finish_admission_failure(
                    task_id,
                    record,
                    RuntimeError("Task admission did not commit."),
                )
        if admission_cancelled:
            raise _AdmissionCancelled("Task was cancelled before admission.")
        if admission_failure is not None:
            raise TaskAdmissionError(admission_failure)

        positional, keyword = invocation.callback_arguments()
        failure_type: str | None = None
        try:
            policy.record_execution_started(
                record.identity,
                invocation.action,
                approval=record.approval,
            )
            result = invocation.operation.callback(*positional, **keyword)
        except BaseException as exc:
            failure_type = type(exc).__name__
            self._finish_callback_failure(
                task_id, record, invocation.action, failure_type
            )

        if failure_type is not None:
            raise TaskExecutionError(failure_type)

        disclosed, safe_result = self._finish_callback_success(
            task_id, record, invocation.action, result
        )
        if record.outcome_audit_failed:
            raise TaskOutcomeAuditError()
        if (
            invocation.operation.result_policy is TaskResultPolicy.OWNER_JSON
            and record.result_unavailable
        ):
            raise TaskResultDisclosureError()
        return safe_result if disclosed else None

    def _finish_before_callback(
        self,
        task_id: str,
        record: _TaskRecord,
        status: TaskStatus,
        *,
        detail: str,
    ) -> None:
        with self._lock:
            if record.status in {
                TaskStatus.COMPLETED,
                TaskStatus.FAILED,
                TaskStatus.CANCELLED,
                TaskStatus.EXPIRED,
            }:
                return
            record.status = status
            record.finished_at = datetime.now(UTC)
            record.admitting = False
            if status is TaskStatus.CANCELLED:
                self._cancelled += 1
            elif status is TaskStatus.EXPIRED:
                self._expired += 1
            invocation = record.invocation
        try:
            if invocation is not None:
                self._require_policy().record_outcome(
                    record.identity,
                    invocation.action,
                    succeeded=False,
                    detail=detail,
                    approval=record.approval,
                )
        except Exception:
            with self._lock:
                record.outcome_audit_failed = True
        finally:
            with self._lock:
                record.invocation = None
                record.approval = None
                self._evict_terminal_records_locked()

    def _finish_admission_failure(
        self,
        task_id: str,
        record: _TaskRecord,
        error: BaseException,
    ) -> None:
        with self._lock:
            if record.status in {TaskStatus.CANCELLED, TaskStatus.EXPIRED}:
                return
            record.status = TaskStatus.FAILED
            record.error = TaskErrorInfo(type(error).__name__)
            record.finished_at = datetime.now(UTC)
            record.admitting = False
            self._failed += 1
            record.invocation = None
            record.approval = None
            self._evict_terminal_records_locked()

    def _finish_callback_failure(
        self,
        task_id: str,
        record: _TaskRecord,
        action: ProposedAction,
        exception_type: str,
    ) -> None:
        with self._lock:
            record.status = TaskStatus.FAILED
            record.error = TaskErrorInfo(exception_type)
            record.finished_at = datetime.now(UTC)
            self._failed += 1
        try:
            self._require_policy().record_outcome(
                record.identity,
                action,
                succeeded=False,
                detail="task_failed",
                approval=record.approval,
            )
        except Exception:
            with self._lock:
                record.outcome_audit_failed = True
        finally:
            with self._lock:
                record.invocation = None
                record.approval = None
                self._evict_terminal_records_locked()

    def _finish_callback_success(
        self,
        task_id: str,
        record: _TaskRecord,
        action: ProposedAction,
        result: Any,
    ) -> tuple[bool, Any]:
        operation = (
            record.invocation.operation if record.invocation is not None else None
        )
        disclosed = (
            operation is not None
            and operation.result_policy is TaskResultPolicy.OWNER_JSON
        )
        safe_result: Any = None
        with self._lock:
            if record.started_monotonic is not None and record.invocation is not None:
                timeout = record.invocation.action.arguments["timeout"]
                record.timeout_exceeded = (
                    self._clock() - record.started_monotonic > timeout
                )
            if disclosed:
                try:
                    _validate_json_value(result, path="result")
                    serialized_result = json.dumps(
                        result, sort_keys=True, allow_nan=False
                    ).encode("utf-8")
                    if len(serialized_result) > MAX_TASK_RESULT_BYTES:
                        raise ValueError(
                            "Task result exceeds the configured size limit."
                        )
                    result_copy = json.loads(serialized_result)
                    safe_result = freeze_json(result_copy)
                    record.result = safe_result
                    record.result_disclosed = True
                except (TypeError, ValueError, RecursionError):
                    record.result = None
                    record.result_unavailable = True
            else:
                record.result = None
                record.result_disclosed = False
            record.status = TaskStatus.COMPLETED
            record.finished_at = datetime.now(UTC)
            self._completed += 1
        try:
            self._require_policy().record_outcome(
                record.identity,
                action,
                succeeded=True,
                detail="completed",
                approval=record.approval,
            )
        except Exception:
            with self._lock:
                record.outcome_audit_failed = True
        finally:
            with self._lock:
                record.invocation = None
                record.approval = None
                self._evict_terminal_records_locked()
        return (
            disclosed and not record.result_unavailable,
            thaw(safe_result) if disclosed and not record.result_unavailable else None,
        )

    def cancel(self, task_id: str, *, identity: SecurityIdentity) -> bool:
        action: ProposedAction | None = None
        with self._lock:
            record = self._owned_record(task_id, identity)
            if record is None:
                return False
            if record.status is TaskStatus.PENDING:
                if record.admitting:
                    if record.cancel_requested:
                        return False
                    record.cancel_requested = True
                    return True
                record.cancel_requested = True
                record.status = TaskStatus.CANCELLED
                record.finished_at = datetime.now(UTC)
                self._cancelled += 1
                if record.future is not None:
                    record.future.cancel()
                invocation = record.invocation
                action = invocation.action if invocation is not None else None
            else:
                return False

        if action is not None:
            try:
                self._require_policy().record_outcome(
                    identity, action, succeeded=False, detail="cancelled"
                )
            except Exception:
                with self._lock:
                    record.outcome_audit_failed = True
        with self._lock:
            record.invocation = None
            record.approval = None
            self._evict_terminal_records_locked()
        return True

    def is_running(self, task_id: str, *, identity: SecurityIdentity) -> bool:
        with self._lock:
            record = self._owned_record(task_id, identity)
            return record is not None and record.status is TaskStatus.RUNNING

    def get_context(
        self,
        task_id: str,
        *,
        identity: SecurityIdentity,
    ) -> ExecutionContext | None:
        with self._lock:
            record = self._owned_record(task_id, identity)
            if record is None:
                return None
            return ExecutionContext(
                task_id=task_id,
                status=record.status,
                started_at=record.started_at,
                finished_at=record.finished_at,
                result=record.result,
                error=record.error,
                metadata=record.metadata,
                timeout_exceeded=record.timeout_exceeded,
                outcome_audit_failed=record.outcome_audit_failed,
                result_unavailable=record.result_unavailable,
                result_disclosed=record.result_disclosed,
            )

    def stats(self) -> dict[str, int]:
        with self._lock:
            running = sum(
                record.status is TaskStatus.RUNNING for record in self._records.values()
            )
            return {
                "submitted": self._submitted,
                "running": running,
                "completed": self._completed,
                "failed": self._failed,
                "cancelled": self._cancelled,
                "expired": self._expired,
            }

    def shutdown(self) -> None:
        cancellations: list[tuple[str, SecurityIdentity, ProposedAction]] = []
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
            for record in self._records.values():
                if record.status is not TaskStatus.PENDING:
                    continue
                if record.admitting:
                    record.cancel_requested = True
                    continue
                record.cancel_requested = True
                record.status = TaskStatus.CANCELLED
                record.finished_at = datetime.now(UTC)
                self._cancelled += 1
                if record.future is not None:
                    record.future.cancel()
                if record.invocation is not None and record.identity is not None:
                    cancellations.append(
                        (
                            record.invocation.task_id,
                            record.identity,
                            record.invocation.action,
                        )
                    )

        for task_id, identity, action in cancellations:
            try:
                self._require_policy().record_outcome(
                    identity, action, succeeded=False, detail="cancelled"
                )
            except Exception:
                with self._lock:
                    cancelled_record = self._records.get(task_id)
                    if cancelled_record is not None:
                        cancelled_record.outcome_audit_failed = True
        with self._lock:
            for record in self._records.values():
                if record.status is TaskStatus.CANCELLED:
                    record.invocation = None
                    record.approval = None
            self._evict_terminal_records_locked()
        self._pool.shutdown(wait=True, cancel_futures=True)

    def _owned_record(
        self,
        task_id: str,
        identity: SecurityIdentity,
    ) -> _TaskRecord | None:
        if not isinstance(identity, SecurityIdentity):
            return None
        record = self._records.get(task_id)
        if record is None or record.identity is not identity:
            return None
        return record

    def _forget_future(self, task_id: str, future: Future[Any]) -> None:
        try:
            worker_error = future.exception()
        except CancelledError:
            worker_error = None
        outcome: tuple[SecurityIdentity, ProposedAction] | None = None
        with self._lock:
            record = self._records.get(task_id)
            if record is not None and record.future is future:
                record.future = None
            if (
                record is not None
                and worker_error is not None
                and record.status in {TaskStatus.PENDING, TaskStatus.RUNNING}
            ):
                invocation = record.invocation
                if invocation is not None and record.identity is not None:
                    outcome = (record.identity, invocation.action)
                record.status = TaskStatus.FAILED
                record.error = TaskErrorInfo(type(worker_error).__name__)
                record.finished_at = datetime.now(UTC)
                record.admitting = False
                record.invocation = None
                record.approval = None
                self._failed += 1
        if outcome is not None:
            try:
                self._require_policy().record_outcome(
                    outcome[0],
                    outcome[1],
                    succeeded=False,
                    detail="submission_failed",
                )
            except Exception:
                with self._lock:
                    if record is not None:
                        record.outcome_audit_failed = True
        with self._lock:
            self._evict_terminal_records_locked()

    def _evict_terminal_records_locked(self) -> None:
        """Retain only the newest configured number of terminal task records."""
        terminal = {
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
            TaskStatus.EXPIRED,
        }
        terminal_ids = [
            task_id
            for task_id, record in self._records.items()
            if record.status in terminal
        ]
        excess = len(terminal_ids) - self._terminal_record_limit
        for task_id in terminal_ids[: max(0, excess)]:
            record = self._records.pop(task_id)
            record.invocation = None
            record.approval = None
            record.result = None
            record.result_unavailable = False
            record.result_disclosed = False
            record.error = None
            record.metadata = None
            record.identity = None
            record.token = object()
            record.future = None

    def _require_policy(self) -> ActionPolicy:
        if self._action_policy is None:
            raise PermissionError("Task execution requires an action policy.")
        return self._action_policy

    def _ensure_accepting_work(self) -> None:
        if self._shutdown:
            raise RuntimeError("Executor has been shut down.")

    def _ensure_capacity_locked(self) -> None:
        active = sum(
            record.status in {TaskStatus.PENDING, TaskStatus.RUNNING}
            for record in self._records.values()
        )
        if active + self._active_reservations >= self._max_active_tasks:
            raise TaskCapacityExceededError("Task executor capacity is exhausted.")

    def _reserve_task_slot(self, task_id: str) -> None:
        with self._lock:
            self._ensure_accepting_work()
            if task_id in self._records:
                raise ValueError("Task IDs cannot be reused by this executor.")
            self._ensure_capacity_locked()
            self._active_reservations += 1

    def _release_task_reservation(self) -> None:
        with self._lock:
            self._active_reservations -= 1

    @property
    def action_policy(self) -> ActionPolicy | None:
        return self._action_policy


def _make_task_input(args: tuple[Any, ...], kwargs: dict[str, Any]) -> TaskInput:
    def require_scalars(value: Any, path: str) -> None:
        if value is None or type(value) in (bool, int, str):
            return
        if type(value) is float and math.isfinite(value):
            return
        raise ValueError(
            f"{path} must be a scalar; use canonical TaskInput bytes "
            "for structured data."
        )

    for index, value in enumerate(args):
        require_scalars(value, f"args[{index}]")
    for key, value in kwargs.items():
        if type(key) is not str:
            raise ValueError("Task keyword names must be strings.")
        require_scalars(value, f"kwargs.{key}")
    payload = json.dumps(
        {"args": list(args), "kwargs": kwargs, "metadata": {}},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return TaskInput(payload)
