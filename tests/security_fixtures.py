"""Explicit low-risk policy fixtures for harmless unit-test operations."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

from sentinel.execution.invocation import resolve_executable_identity
from sentinel.execution.task_invocation import TaskOperation
from sentinel.security.action_policy import (
    ActionAuditRecorder,
    ActionPolicy,
    ActionRisk,
    ActionRule,
    ActionType,
    InMemoryActionAuditRecorder,
)
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager

_security = SecurityManager()
_security.grant(Role.USER, Permission.EXECUTE)
identity = SecurityIdentity("test-operator", "Test Operator", {Role.USER})
_security.register_identity(identity, SecurityCredentials("test-operator", "test-only"))


def policy_for(
    *rules: ActionRule,
    audit_recorder: ActionAuditRecorder | None = None,
) -> ActionPolicy:
    """Build a test policy with exact rules and a registered test identity."""
    return ActionPolicy(
        _security,
        tuple(rules),
        audit_recorder=audit_recorder or InMemoryActionAuditRecorder(),
    )


def task_rule(operation_id: str, *, version: str = "1") -> ActionRule:
    """Return a low-risk rule for one explicitly named task operation."""
    return ActionRule(
        action_type=ActionType.TASK,
        operation=f"task:{operation_id}@{version}",
        risk=ActionRisk.LOW,
        resource_prefix=f"task:{operation_id}:",
    )


def task_policy(*operations: TaskOperation) -> ActionPolicy:
    """Build a policy for explicitly registered test operations."""
    return policy_for(
        *(
            task_rule(operation.operation_id, version=operation.version)
            for operation in operations
        )
    )


def capability_rule(capability_id: str) -> ActionRule:
    """Return a low-risk rule for one test capability."""
    return ActionRule(
        ActionType.CAPABILITY,
        f"capability:{capability_id}",
        risk=ActionRisk.LOW,
        resource_prefix=f"capability:{capability_id}@",
    )


def worker_rule(
    *,
    resource_prefix: str = "tests.execution.worker_fixtures:",
) -> ActionRule:
    """Permit one explicitly named family of harmless worker callbacks."""
    return ActionRule(
        ActionType.WORKER,
        "worker:execute@1",
        risk=ActionRisk.LOW,
        resource_prefix=resource_prefix,
    )


def worker_policy(
    *,
    resource_prefix: str = "tests.execution.worker_fixtures:",
) -> ActionPolicy:
    """Build a test policy for a narrowly allowlisted worker module."""
    return policy_for(worker_rule(resource_prefix=resource_prefix))


def plugin_hook_rule(
    plugin_id: str,
    hook: str,
    *,
    version: str = "1.0.0",
) -> ActionRule:
    """Return a low-risk worker rule for one exact isolated plugin hook."""
    callable_ref = "tests.execution.worker_fixtures:plugin_hook"
    return ActionRule(
        ActionType.WORKER,
        f"plugin:{plugin_id}:hook:{hook}@{version}",
        risk=ActionRisk.LOW,
        resource=callable_ref,
        argument_schema={
            "type": "object",
            "properties": {
                "context": {
                    "type": "object",
                    "properties": {
                        "plugin_name": {"const": plugin_id},
                        "plugin_version": {"const": version},
                        "hook": {"const": hook},
                        "publisher_id": {"type": "string"},
                        "key_id": {"type": "string"},
                        "manifest_digest": {
                            "type": "string",
                            "pattern": "^[0-9a-f]{64}$",
                        },
                    },
                    "required": ["plugin_name", "plugin_version", "hook"],
                    "additionalProperties": False,
                },
                "invocation": {
                    "type": "object",
                    "properties": {
                        "callable": {"const": callable_ref},
                        "kwargs": {
                            "type": "object",
                            "properties": {"plugin_name": {"const": plugin_id}},
                            "required": ["plugin_name"],
                        },
                    },
                    "required": ["callable", "kwargs"],
                },
            },
            "required": ["context", "invocation"],
        },
    )


def host_rules(
    command: Sequence[str],
    *,
    cwd: str | Path | None = None,
) -> tuple[ActionRule, ActionRule]:
    """Return low-risk command and process rules for one test executable."""
    working_directory = Path.cwd() if cwd is None else Path(cwd)
    working_directory = working_directory.resolve()
    resource = resolve_executable_identity(
        command[0], cwd=working_directory, environment=os.environ
    )
    return (
        ActionRule(
            ActionType.COMMAND,
            "command",
            risk=ActionRisk.LOW,
            resource=resource,
        ),
        ActionRule(
            ActionType.PROCESS,
            "process",
            risk=ActionRisk.LOW,
            resource=resource,
        ),
    )
