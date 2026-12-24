"""
Task model for the Execution subsystem.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any
from uuid import uuid4

from sentinel.execution.constants import (
    DEFAULT_PRIORITY,
    DEFAULT_TIMEOUT_SECONDS,
    MAX_PRIORITY,
    MAX_TASK_INPUT_BYTES,
    MAX_TASK_INPUT_DEPTH,
    MIN_PRIORITY,
)


def _freeze_json(value: Any, *, path: str) -> Any:
    value_type = type(value)
    if value is None or value_type in (bool, int, str):
        return value
    if value_type is float:
        if not math.isfinite(value):
            raise ValueError(f"{path} must contain only finite JSON numbers.")
        return value
    raise ValueError(
        f"{path} contains an unsupported argument type; use TaskInput "
        "for structured JSON. "
        "Mutable containers are not accepted at the Task boundary."
    )


def _thaw_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(item) for item in value]
    return value


def _empty_mapping() -> Mapping[str, Any]:
    return MappingProxyType({})


@dataclass(frozen=True, slots=True, repr=False)
class Task:
    """
    Represents a unit of executable work.
    """

    callback: Callable[..., Any]

    args: tuple[Any, ...] = field(default_factory=tuple)

    kwargs: Mapping[str, Any] = field(default_factory=_empty_mapping)

    name: str = ""

    priority: int = DEFAULT_PRIORITY

    timeout: int = DEFAULT_TIMEOUT_SECONDS

    metadata: Mapping[str, Any] = field(default_factory=_empty_mapping)

    task_id: str = field(default_factory=lambda: str(uuid4()))

    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    retries: int = 0

    operation_id: str | None = None

    input_snapshot: TaskInput | None = None

    def __post_init__(self) -> None:
        if not callable(self.callback):
            raise TypeError("callback must be callable.")

        if type(self.args) is not tuple:
            raise TypeError("args must be a tuple.")
        if not isinstance(self.kwargs, Mapping):
            raise TypeError("kwargs must be a mapping.")
        if not isinstance(self.metadata, Mapping):
            raise TypeError("metadata must be a mapping.")
        if self.operation_id is not None and (
            not isinstance(self.operation_id, str)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", self.operation_id)
        ):
            raise ValueError("operation_id must be a stable registered identifier.")

        if (
            isinstance(self.priority, bool)
            or not isinstance(self.priority, int)
            or not (MIN_PRIORITY <= self.priority <= MAX_PRIORITY)
        ):
            raise ValueError(
                f"priority must be between "
                f"{MIN_PRIORITY} and {MAX_PRIORITY}."
            )

        if (
            isinstance(self.timeout, bool)
            or not isinstance(self.timeout, int)
            or self.timeout <= 0
        ):
            raise ValueError(
                "timeout must be greater than zero."
            )

        if (
            isinstance(self.retries, bool)
            or not isinstance(self.retries, int)
            or self.retries < 0
        ):
            raise ValueError(
                "retries cannot be negative."
            )

        if not self.name:
            object.__setattr__(
                self,
                "name",
                getattr(self.callback, "__name__", type(self.callback).__name__),
            )

        if not isinstance(self.task_id, str) or not self.task_id.strip():
            raise ValueError("task_id must be a non-empty string.")
        if type(self.created_at) is not datetime or self.created_at.tzinfo is None:
            raise ValueError("created_at must be a timezone-aware datetime.")
        if self.created_at.utcoffset() is None:
            raise ValueError("created_at must be a timezone-aware datetime.")
        object.__setattr__(self, "created_at", self.created_at.astimezone(UTC))

        if self.input_snapshot is not None:
            if type(self.input_snapshot) is not TaskInput:
                raise TypeError("input_snapshot must be a TaskInput value.")
            if self.args or self.kwargs or self.metadata:
                raise ValueError(
                    "input_snapshot cannot be combined with args, kwargs, or metadata."
                )
            object.__setattr__(self, "args", self.input_snapshot.args)
            object.__setattr__(self, "kwargs", self.input_snapshot.kwargs)
            object.__setattr__(self, "metadata", self.input_snapshot.metadata)
        else:
            empty_mapping_type: type[Any] = type(MappingProxyType({}))
            if (
                type(self.kwargs) is not empty_mapping_type
                or type(self.metadata) is not empty_mapping_type
                or self.kwargs
                or self.metadata
            ):
                raise ValueError("Use TaskInput for keyword arguments or metadata.")
            object.__setattr__(
                self, "args", tuple(
                    _freeze_json(value, path=f"args[{index}]")
                    for index, value in enumerate(self.args)
                ),
            )
            object.__setattr__(self, "kwargs", MappingProxyType({}))
            object.__setattr__(self, "metadata", MappingProxyType({}))

    def execute(self) -> Any:
        """
        Direct task execution is disabled. Tasks must be dispatched by an
        executor that validates and consumes an admission receipt.
        """
        raise PermissionError(
            "Task callbacks can only run through an admitted executor."
        )

    def to_dict(self) -> dict[str, Any]:
        """
        Serialize the task.
        """
        return {
            "task_id": self.task_id,
            "name": self.name,
            "priority": self.priority,
            "timeout": self.timeout,
            "retries": self.retries,
            "metadata": _thaw_json(self.metadata),
            "created_at": self.created_at.isoformat(),
        }

    def __str__(self) -> str:
        return (
            f"Task("
            f"id={self.task_id}, "
            f"name={self.name}, "
            f"priority={self.priority})"
        )

    __repr__ = __str__


@dataclass(frozen=True, slots=True)
class TaskInput:
    """Immutable canonical JSON transport for structured task inputs.

    Construct from canonical UTF-8 JSON bytes. The bytes define the exact
    invocation at the boundary and cannot change while Task captures it.
    Expected shape: {"args": [], "kwargs": {}, "metadata": {}}.
    """

    canonical_json: bytes
    args: tuple[Any, ...] = field(init=False)
    kwargs: Mapping[str, Any] = field(init=False)
    metadata: Mapping[str, Any] = field(init=False)

    def __post_init__(self) -> None:
        if type(self.canonical_json) is not bytes:
            raise TypeError("TaskInput requires immutable bytes.")
        if len(self.canonical_json) > MAX_TASK_INPUT_BYTES:
            raise ValueError("TaskInput exceeds the configured size limit.")
        try:
            decoded = json.loads(
                self.canonical_json,
                object_pairs_hook=_unique_json_object,
                parse_constant=_reject_json_constant,
            )
            canonical = json.dumps(
                decoded, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
        except (
            UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError,
            RecursionError,
        ) as exc:
            raise ValueError("TaskInput must contain valid canonical JSON.") from exc

        _check_json_depth(decoded)
        if canonical != self.canonical_json:
            raise ValueError("TaskInput JSON is not in canonical form.")
        if (
            type(decoded) is not dict
            or set(decoded) != {"args", "kwargs", "metadata"}
            or type(decoded["args"]) is not list
            or type(decoded["kwargs"]) is not dict
            or type(decoded["metadata"]) is not dict
        ):
            raise ValueError("TaskInput has an invalid shape.")
        try:
            frozen_args = tuple(
                _freeze_decoded(value, f"args[{index}]")
                for index, value in enumerate(decoded["args"])
            )
            frozen_kwargs = MappingProxyType(
                {
                    key: _freeze_decoded(value, f"kwargs.{key}")
                    for key, value in decoded["kwargs"].items()
                }
            )
            frozen_metadata = MappingProxyType(
                {
                    key: _freeze_decoded(value, f"metadata.{key}")
                    for key, value in decoded["metadata"].items()
                }
            )
        except RecursionError as exc:
            raise ValueError("TaskInput nesting exceeds supported limits.") from exc
        object.__setattr__(self, "args", frozen_args)
        object.__setattr__(self, "kwargs", frozen_kwargs)
        object.__setattr__(self, "metadata", frozen_metadata)


def _check_json_depth(value: Any) -> None:
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        if type(current) not in (dict, list):
            continue
        if depth > MAX_TASK_INPUT_DEPTH:
            raise ValueError("TaskInput nesting exceeds supported limits.")
        if type(current) is dict:
            stack.extend((item, depth + 1) for item in current.values())
        else:
            stack.extend((item, depth + 1) for item in current)


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("TaskInput contains a duplicate object key.")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON number: {value}")


def _freeze_decoded(value: Any, path: str) -> Any:
    if value is None or type(value) in (bool, int, str):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if type(value) is list:
        return tuple(_freeze_decoded(item, path) for item in value)
    if type(value) is dict:
        return MappingProxyType(
            {key: _freeze_decoded(item, path) for key, item in value.items()}
        )
    raise ValueError(f"{path} contains an unsupported JSON value.")
