"""Immutable task operations and invocation snapshots."""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, cast

from sentinel.execution.constants import MAX_PRIORITY, MIN_PRIORITY
from sentinel.execution.task import Task, _thaw_json
from sentinel.security.action_policy import ActionOrigin, ActionType, ProposedAction
from sentinel.security.identity import SecurityIdentity


class TaskResultPolicy(StrEnum):
    """Explicit disclosure rule for callback results."""

    NONE = "none"
    OWNER_JSON = "owner_json"


def _validate_json_value(value: Any, *, path: str) -> None:
    value_type = type(value)
    if value is None or value_type in (bool, int, str):
        return
    if value_type is float:
        if not math.isfinite(value):
            raise ValueError(f"{path} must contain only finite JSON numbers.")
        return
    if value_type is list:
        for index, item in enumerate(value):
            _validate_json_value(item, path=f"{path}[{index}]")
        return
    if value_type is dict:
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{path} object keys must be strings.")
            _validate_json_value(item, path=f"{path}.{key}")
        return
    raise ValueError(f"{path} contains an unsupported argument type.")


def freeze_json(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: freeze_json(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(freeze_json(item) for item in value)
    return value


def thaw(value: Any) -> Any:
    """Reconstruct fresh JSON values from an immutable snapshot."""
    if isinstance(value, Mapping):
        return {key: thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [thaw(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class TaskOperation:
    """Trusted registration binding a stable operation ID to one callback."""

    operation_id: str
    callback: Callable[..., Any]
    version: str = "1"
    result_policy: TaskResultPolicy = TaskResultPolicy.NONE

    def __post_init__(self) -> None:
        if not isinstance(self.operation_id, str) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", self.operation_id
        ):
            raise ValueError("operation_id must be a stable registered identifier.")
        if not isinstance(self.version, str) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", self.version
        ):
            raise ValueError("version must be a stable operation version.")
        if not callable(self.callback):
            raise TypeError("registered task callback must be callable.")
        if not isinstance(self.result_policy, TaskResultPolicy):
            raise TypeError("result_policy must be a TaskResultPolicy value.")

    @property
    def policy_operation(self) -> str:
        return f"task:{self.operation_id}@{self.version}"


@dataclass(frozen=True, slots=True)
class TaskInvocation:
    """Immutable invocation whose exact snapshot is authorized and executed."""

    identity: SecurityIdentity
    operation: TaskOperation
    task_id: str
    action: ProposedAction
    expires_at: float

    @classmethod
    def capture(
        cls,
        task: Task,
        operations: tuple[TaskOperation, ...],
        identity: SecurityIdentity,
        *,
        queue_ttl_seconds: float,
        origin: ActionOrigin = ActionOrigin.USER,
        now: float | None = None,
    ) -> TaskInvocation:
        if type(task) is not Task:
            raise TypeError("task must be an immutable Task value.")

        # Task is a frozen value object with recursively frozen JSON fields.
        # Read its captured definition once and construct the action only from
        # these stable locals.
        task_id = task.task_id
        timeout = task.timeout
        priority = task.priority
        retries = task.retries
        callback = task.callback
        operation_id = task.operation_id
        args_value = task.args
        kwargs_value = task.kwargs
        metadata_value = task.metadata
        created_at = task.created_at

        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string.")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, int)
            or timeout <= 0
        ):
            raise ValueError("timeout must be a positive integer.")
        if (
            isinstance(priority, bool)
            or not isinstance(priority, int)
            or not MIN_PRIORITY <= priority <= MAX_PRIORITY
        ):
            raise ValueError("priority must be between 1 and 10.")
        if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
            raise ValueError("retries must be a non-negative integer.")
        if (
            not isinstance(created_at, datetime)
            or created_at.tzinfo is None
            or created_at.utcoffset() is None
        ):
            raise ValueError("created_at must be a timezone-aware datetime.")
        if not isinstance(args_value, tuple):
            raise TypeError("args must be a tuple.")
        if not isinstance(kwargs_value, Mapping) or not isinstance(
            metadata_value, Mapping
        ):
            raise TypeError("kwargs and metadata must be dictionaries.")

        matches = tuple(
            operation
            for operation in operations
            if operation.callback is callback
            and (operation_id is None or operation.operation_id == operation_id)
        )
        if len(matches) != 1:
            raise PermissionError(
                "Task callback must match the exact registered operation."
            )
        operation = matches[0]

        args = [_thaw_json(value) for value in args_value]
        kwargs = _thaw_json(kwargs_value)
        metadata = _thaw_json(metadata_value)
        try:
            _validate_json_value(args, path="args")
            _validate_json_value(kwargs, path="kwargs")
            _validate_json_value(metadata, path="metadata")
        except RecursionError as exc:
            raise ValueError("Task arguments cannot contain cycles.") from exc

        # JSON round-tripping severs all references to caller-owned containers.
        try:
            snapshot = json.loads(
                json.dumps(
                    {"args": args, "kwargs": kwargs, "metadata": metadata},
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                )
            )
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("Task invocation is not supported JSON data.") from exc

        expires_at = (time.monotonic() if now is None else now) + queue_ttl_seconds
        action = ProposedAction(
            principal_id=identity.id,
            action_type=ActionType.TASK,
            operation=operation.policy_operation,
            resource=f"task:{operation.operation_id}:{task_id}",
            origin=origin,
            arguments={
                **snapshot,
                "timeout": timeout,
                "priority": priority,
                "retries": retries,
                "created_at": created_at.isoformat(),
                "expires_at": expires_at,
                "result_policy": operation.result_policy.value,
            },
        )
        return cls(identity, operation, task_id, action, expires_at)

    def callback_arguments(self) -> tuple[tuple[Any, ...], dict[str, Any]]:
        arguments = thaw(self.action.arguments)
        return tuple(arguments["args"]), dict(arguments["kwargs"])

    def metadata_snapshot(self) -> Mapping[str, Any]:
        return cast(
            Mapping[str, Any],
            freeze_json(thaw(self.action.arguments["metadata"])),
        )

