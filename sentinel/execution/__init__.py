"""Sentinel task and process execution primitives."""

from sentinel.execution.executor import TaskCapacityExceededError
from sentinel.execution.task import Task, TaskInput
from sentinel.execution.task_invocation import TaskOperation, TaskResultPolicy

__all__ = [
    "Task", "TaskInput", "TaskOperation", "TaskResultPolicy",
    "TaskCapacityExceededError",
]
