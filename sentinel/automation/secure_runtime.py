"""Authenticated declarative workflow execution through Task admission.

The older callback-based AutomationService remains a trusted extension API.
Production callers should use this service, whose definitions contain only
registered operation IDs and immutable JSON task input snapshots.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from threading import Event, RLock, Thread
from typing import Any, cast
from uuid import uuid4

from sentinel.execution.constants import TaskStatus
from sentinel.execution.exceptions import (
    ExecutionTimeoutError,
    ProcessError,
    TaskCancelledError,
)
from sentinel.execution.runtime import ExecutionRuntimeService
from sentinel.execution.task import TaskInput
from sentinel.kernel.service import Service
from sentinel.plugins.secure_runtime import SecurePluginRuntimeService
from sentinel.security.action_policy import (
    ActionApproval,
    ActionAuditEvent,
    ActionOrigin,
    ActionPolicy,
    ActionPolicyError,
    ActionType,
    ProposedAction,
)
from sentinel.security.audit import SQLiteActionAuditRecorder
from sentinel.security.identity import SecurityIdentity
from sentinel.security.service import SecurityService


class WorkflowRunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_FOR_APPROVAL = "waiting_for_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNCERTAIN = "uncertain"
    EXPIRED = "expired"


@dataclass(frozen=True, slots=True)
class WorkflowStep:
    """One registered task operation and its immutable canonical input."""

    step_id: str
    operation_id: str
    input: TaskInput
    operation_version: str = "1"
    plugin_id: str | None = None
    plugin_version: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.step_id, str) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", self.step_id
        ):
            raise ValueError("step_id must be a stable identifier.")
        if not isinstance(self.operation_id, str) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", self.operation_id
        ):
            raise ValueError("operation_id must be a stable identifier.")
        if not isinstance(self.operation_version, str) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", self.operation_version
        ):
            raise ValueError("operation_version must be a stable version.")
        if not isinstance(self.input, TaskInput):
            raise TypeError("workflow step input must be a TaskInput.")
        if (self.plugin_id is None) != (self.plugin_version is None):
            raise ValueError("plugin steps require both plugin ID and version.")
        if self.plugin_id is not None and (
            not isinstance(self.plugin_id, str)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", self.plugin_id)
            or not isinstance(self.plugin_version, str)
            or not re.fullmatch(
                r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", self.plugin_version
            )
        ):
            raise ValueError("workflow plugin reference is invalid.")
        if self.plugin_id is not None and self.input.args:
            raise ValueError("plugin workflow inputs must use named JSON arguments.")
        if "sentinel_workflow" in self.input.metadata:
            raise ValueError("workflow metadata is reserved.")


@dataclass(frozen=True, slots=True)
class WorkflowSpec:
    """A proposal containing data only; it cannot carry executable code."""

    workflow_id: str
    version: str
    steps: tuple[WorkflowStep, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.workflow_id, str) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", self.workflow_id
        ):
            raise ValueError("workflow_id must be a stable identifier.")
        if not isinstance(self.version, str) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", self.version
        ):
            raise ValueError("version must be a stable version.")
        if not isinstance(self.steps, tuple) or not self.steps:
            raise ValueError("workflow must contain at least one step.")
        if not all(isinstance(step, WorkflowStep) for step in self.steps):
            raise TypeError("workflow steps must be WorkflowStep values.")
        ids = [step.step_id for step in self.steps]
        if len(ids) != len(set(ids)):
            raise ValueError("workflow step IDs must be unique.")

    @property
    def fingerprint(self) -> str:
        payload = {
            "workflow_id": self.workflow_id,
            "version": self.version,
            "steps": [
                {
                    "step_id": step.step_id,
                    "operation_id": step.operation_id,
                    "operation_version": step.operation_version,
                    "input": step.input.canonical_json.decode("utf-8"),
                    **(
                        {
                            "plugin_id": step.plugin_id,
                            "plugin_version": step.plugin_version,
                        }
                        if step.plugin_id is not None
                        else {}
                    ),
                }
                for step in self.steps
            ],
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class WorkflowRun:
    run_id: str
    workflow_id: str
    workflow_version: str
    owner_id: str
    status: WorkflowRunStatus
    completed_steps: int
    created_at: datetime
    updated_at: datetime
    task_id: str | None = None


@dataclass(slots=True)
class _ActiveRun:
    owner: SecurityIdentity
    cancel: Event
    spec: WorkflowSpec
    session_token: str = field(repr=False)
    approvals: Mapping[str, ActionApproval] | None = field(repr=False)
    task_approvals: Mapping[str, ActionApproval] | None = field(repr=False)
    plugin_approvals: Mapping[str, ActionApproval] | None = field(
        default=None,
        repr=False,
    )
    start_at: int = 0
    task_id: str | None = None
    dispatched: bool = False
    lock: RLock = field(default_factory=RLock)
    done: Event = field(default_factory=Event)


class SecureWorkflowRuntimeService(Service):
    """Production declarative workflow service, dependent on Task execution."""

    def __init__(
        self,
        execution: ExecutionRuntimeService,
        security_service: SecurityService | None,
        action_policy: ActionPolicy | None,
        identity_resolver: Callable[[str], SecurityIdentity | None] | None,
        database: str | Path | None,
        *,
        poll_interval: float = 0.01,
        step_timeout: float = 300.0,
        prepared_run_ttl_seconds: float = 30.0,
        plugins: SecurePluginRuntimeService | None = None,
    ) -> None:
        if plugins is not None and not isinstance(plugins, SecurePluginRuntimeService):
            raise TypeError("plugins must be a SecurePluginRuntimeService or None.")
        dependencies = ("execution",) if plugins is None else ("execution", "plugins")
        super().__init__("workflows", dependencies=dependencies)
        self._execution = execution
        self._plugins = plugins
        self._security = security_service
        self._policy = action_policy
        self._resolve = identity_resolver
        self._database = (
            None if database is None else Path(database).expanduser().resolve()
        )
        if poll_interval <= 0 or step_timeout <= 0 or prepared_run_ttl_seconds <= 0:
            raise ValueError("workflow timing limits must be positive.")
        self._poll_interval = poll_interval
        self._step_timeout = step_timeout
        self._prepared_run_ttl_seconds = prepared_run_ttl_seconds
        self._lock = RLock()
        self._specs: dict[tuple[str, str], tuple[str, WorkflowSpec]] = {}
        self._runs: dict[str, WorkflowRun] = {}
        self._active: dict[str, _ActiveRun] = {}
        self._closed = False
        self._ensure_store()

    def initialize(self) -> None:
        self._ensure_store()
        self._closed = False
        if self._database is None:
            return
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "UPDATE workflow_runs SET status=?, task_id=NULL, updated_at=? "
                "WHERE status IN (?, ?) ",
                (
                    WorkflowRunStatus.UNCERTAIN.value,
                    _now(),
                    WorkflowRunStatus.QUEUED.value,
                    WorkflowRunStatus.RUNNING.value,
                ),
            )

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            active = tuple(self._active.items())
        deadline = time.monotonic() + self._step_timeout + 1.0
        for _, run in active:
            with run.lock:
                run.cancel.set()
                if not run.dispatched:
                    run.done.set()
                if run.task_id is not None:
                    try:
                        self._execution.cancel(run.task_id, identity=run.owner)
                    except Exception:
                        pass
        for run_id, run in active:
            if not run.dispatched:
                try:
                    self._update_run(run_id, WorkflowRunStatus.CANCELLED, None)
                except RuntimeError:
                    # A concurrent dispatcher may have completed the run.
                    pass
                with self._lock:
                    self._active.pop(run_id, None)
                continue
            if not run.done.wait(max(0.0, deadline - time.monotonic())):
                try:
                    self._update_run(run_id, WorkflowRunStatus.UNCERTAIN, None)
                except Exception:
                    # The task executor separately records any admitted effect.
                    pass

    def register(
        self,
        session_token: str,
        spec: WorkflowSpec,
        *,
        approval: ActionApproval | None = None,
    ) -> str:
        """Bind a data-only workflow to the authenticated session owner."""
        if not isinstance(spec, WorkflowSpec):
            raise TypeError("spec must be a WorkflowSpec.")
        identity = self._authenticated(session_token)
        for step in spec.steps:
            if step.plugin_id is None:
                current_version = self._execution.operation_version(step.operation_id)
            else:
                current_version = self._validate_plugin_step(
                    session_token,
                    step,
                    require_enabled=False,
                )
            if current_version != step.operation_version:
                raise ValueError("workflow operation or version is not registered.")
        key = (spec.workflow_id, spec.version)
        owner = identity.id
        action = ProposedAction(
            principal_id=identity.id,
            action_type=ActionType.WORKFLOW,
            operation="workflow:create@1",
            resource=f"workflow:{spec.workflow_id}@{spec.version}",
            origin=ActionOrigin.USER,
            arguments={"workflow_fingerprint": spec.fingerprint},
        )

        def persist() -> None:
            with self._lock:
                existing = self._specs.get(key)
                if existing is not None and existing != (owner, spec):
                    raise ValueError("workflow ID and version are already bound.")
                self._persist_spec_if_compatible(identity, spec)
                self._record_event(
                    identity,
                    "workflow.registered",
                    f"workflow:{spec.workflow_id}@{spec.version}",
                    spec.fingerprint,
                )
                self._specs[key] = (owner, spec)

        self._policy_required().authorize_and_admit(
            identity, action, persist, approval=approval
        )
        return spec.fingerprint

    def submit(
        self,
        session_token: str,
        workflow_id: str,
        version: str,
        *,
        approvals: Mapping[str, ActionApproval] | None = None,
        task_approvals: Mapping[str, ActionApproval] | None = None,
        plugin_approvals: Mapping[str, ActionApproval] | None = None,
        workflow_approval: ActionApproval | None = None,
    ) -> WorkflowRun:
        """Execute sequentially; each step gets a fresh Task admission."""
        run = self.prepare(
            session_token,
            workflow_id,
            version,
            approvals=approvals,
            task_approvals=task_approvals,
            plugin_approvals=plugin_approvals,
            workflow_approval=workflow_approval,
        )
        self.dispatch(session_token, run.run_id)
        return self.wait(session_token, run.run_id)

    def prepare(
        self,
        session_token: str,
        workflow_id: str,
        version: str,
        *,
        approvals: Mapping[str, ActionApproval] | None = None,
        task_approvals: Mapping[str, ActionApproval] | None = None,
        plugin_approvals: Mapping[str, ActionApproval] | None = None,
        workflow_approval: ActionApproval | None = None,
    ) -> WorkflowRun:
        """Authorize and persist a run without starting effectful work."""
        identity = self._authenticated(session_token)
        with self._lock:
            if self._closed:
                raise RuntimeError("workflow service is shutting down.")
            owner_spec = self._specs.get((workflow_id, version))
            if owner_spec is None or owner_spec[0] != identity.id:
                raise PermissionError("workflow is unavailable to this principal.")
            spec = owner_spec[1]
            run_id = uuid4().hex
            created = _utcnow()
            run = WorkflowRun(
                run_id,
                workflow_id,
                version,
                identity.id,
                WorkflowRunStatus.QUEUED,
                0,
                created,
                created,
            )
            active = _ActiveRun(
                identity,
                Event(),
                spec,
                session_token,
                approvals,
                task_approvals,
                plugin_approvals,
            )

        action = ProposedAction(
            principal_id=identity.id,
            action_type=ActionType.WORKFLOW,
            operation="workflow:submit@1",
            resource=f"workflow:{workflow_id}@{version}",
            origin=ActionOrigin.USER,
            arguments={"workflow_fingerprint": spec.fingerprint},
        )

        def admit() -> None:
            with self._lock:
                if self._closed:
                    raise RuntimeError("workflow service is shutting down.")
                if self._specs.get((workflow_id, version)) != (identity.id, spec):
                    raise PermissionError("workflow changed before submission.")
                self._record_event_and_save_run(
                    identity,
                    "workflow.submitted",
                    f"workflow:{workflow_id}@{version}",
                    spec.fingerprint,
                    run,
                )
                self._active[run_id] = active
                self._runs[run_id] = run

        try:
            self._policy_required().authorize_and_admit(
                identity, action, admit, approval=workflow_approval
            )
        except Exception:
            with self._lock:
                self._active.pop(run_id, None)
                self._runs.pop(run_id, None)
            raise

        return run

    def dispatch(self, session_token: str, run_id: str) -> bool:
        """Start a previously authorized run exactly once."""
        identity = self._authenticated(session_token)
        with self._lock:
            run = self._runs.get(run_id)
            active = self._active.get(run_id)
            if run is None or active is None or active.owner is not identity:
                return False
            if active.session_token != session_token:
                return False
            if run.status is WorkflowRunStatus.QUEUED:
                age = (_utcnow() - run.created_at).total_seconds()
                if age > self._prepared_run_ttl_seconds:
                    expired = True
                else:
                    expired = False
            elif run.status is WorkflowRunStatus.WAITING_FOR_APPROVAL:
                expired = False
            else:
                return False
            if expired:
                self._update_run(run_id, WorkflowRunStatus.EXPIRED, None)
                active.done.set()
                self._active.pop(run_id, None)
                return False
            with active.lock:
                if active.dispatched:
                    return False
                if active.cancel.is_set():
                    self._update_run(run_id, WorkflowRunStatus.CANCELLED, None)
                    active.done.set()
                    self._active.pop(run_id, None)
                    return False
                worker = Thread(
                    target=self._execute_steps,
                    args=(
                        active.spec,
                        run,
                        active,
                        session_token,
                        active.approvals,
                        active.task_approvals,
                        active.plugin_approvals,
                        active.start_at,
                    ),
                    name=f"Workflow-{run_id[:8]}",
                    daemon=True,
                )
                try:
                    worker.start()
                except BaseException:
                    active.done.set()
                    self._active.pop(run_id, None)
                    self._update_run(run_id, WorkflowRunStatus.FAILED, None)
                    raise
                active.dispatched = True
                return True

    def wait(self, session_token: str, run_id: str) -> WorkflowRun:
        """Wait for an owner-scoped prepared or running workflow."""
        identity = self._authenticated(session_token)
        with self._lock:
            run = self._runs.get(run_id)
            active = self._active.get(run_id)
        if run is None:
            run = self._load_run(run_id)
        if run is None or run.owner_id != identity.id:
            raise PermissionError("workflow run is unavailable to this principal.")
        if active is not None:
            active.done.wait()
        result = self.get_run(session_token, run_id)
        if result is None:
            raise PermissionError("workflow run is unavailable to this principal.")
        return result

    def resume(
        self,
        session_token: str,
        run_id: str,
        *,
        approvals: Mapping[str, ActionApproval] | None = None,
        task_approvals: Mapping[str, ActionApproval] | None = None,
        plugin_approvals: Mapping[str, ActionApproval] | None = None,
    ) -> WorkflowRun:
        """Resume an approval-waiting run and wait for its outcome."""
        if not self.prepare_resume(
            session_token,
            run_id,
            approvals=approvals,
            task_approvals=task_approvals,
            plugin_approvals=plugin_approvals,
        ):
            result = self.get_run(session_token, run_id)
            if result is None:
                raise PermissionError("workflow run is unavailable to this principal.")
            return result
        self.dispatch(session_token, run_id)
        return self.wait(session_token, run_id)

    def prepare_resume(
        self,
        session_token: str,
        run_id: str,
        *,
        approvals: Mapping[str, ActionApproval] | None = None,
        task_approvals: Mapping[str, ActionApproval] | None = None,
        plugin_approvals: Mapping[str, ActionApproval] | None = None,
    ) -> bool:
        """Prepare the next pending step without dispatching it."""
        identity = self._authenticated(session_token)
        run = self.get_run(session_token, run_id)
        if run is None or run.owner_id != identity.id:
            raise PermissionError("workflow run is unavailable to this principal.")
        if run.status is not WorkflowRunStatus.WAITING_FOR_APPROVAL:
            raise ValueError("only an approval-waiting workflow can be resumed.")
        with self._lock:
            if run_id in self._active:
                return False
            entry = self._specs.get((run.workflow_id, run.workflow_version))
            if entry is None or entry[0] != identity.id:
                raise PermissionError(
                    "workflow definition must be rebound by its owner."
                )
            active = _ActiveRun(
                identity,
                Event(),
                entry[1],
                session_token,
                approvals,
                task_approvals,
                plugin_approvals,
                run.completed_steps,
            )
            self._active[run_id] = active
            self._runs[run_id] = run
        return True

    def _execute_steps(
        self,
        spec: WorkflowSpec,
        run: WorkflowRun,
        active: _ActiveRun,
        session_token: str,
        approvals: Mapping[str, ActionApproval] | None,
        task_approvals: Mapping[str, ActionApproval] | None,
        plugin_approvals: Mapping[str, ActionApproval] | None,
        start_at: int,
    ) -> WorkflowRun:
        completed = start_at
        try:
            self._update_run(run.run_id, WorkflowRunStatus.RUNNING, None, completed)
            for step in spec.steps[start_at:]:
                if active.cancel.is_set():
                    return self._update_run(
                        run.run_id, WorkflowRunStatus.CANCELLED, None, completed
                    )
                identity = self._authenticated(session_token)
                if identity is not active.owner:
                    raise PermissionError("workflow owner changed during execution.")
                current_version = (
                    self._execution.operation_version(step.operation_id)
                    if step.plugin_id is None
                    else self._validate_plugin_step(
                        session_token,
                        step,
                        require_enabled=True,
                    )
                )
                if current_version != step.operation_version:
                    raise PermissionError("workflow operation version changed.")
                step_input = _with_workflow_metadata(
                    step.input,
                    {
                        "workflow_id": spec.workflow_id,
                        "workflow_version": spec.version,
                        "workflow_fingerprint": spec.fingerprint,
                        "workflow_step_id": step.step_id,
                        "operation_version": current_version,
                    },
                )
                action = self._step_action(
                    identity, spec, step, current_version, step_input
                )
                approval = None if approvals is None else approvals.get(step.step_id)
                receipt = self._policy_required().authorize_and_issue_receipt(
                    identity, action, approval=approval
                )
                self._policy_required().consume_receipt(receipt, identity, action)
                self._record_event(
                    identity,
                    "workflow.step_submitted",
                    f"workflow:{spec.workflow_id}@{spec.version}:step:{step.step_id}",
                    _input_fingerprint(step_input),
                    run.run_id,
                )
                if step.plugin_id is not None:
                    plugin_service = self._plugins
                    if plugin_service is None or step.plugin_version is None:
                        raise PermissionError(
                            "workflow plugin execution is unavailable."
                        )
                    try:
                        plugin_service.execute_operation(
                            session_token,
                            step.plugin_id,
                            step.operation_id,
                            dict(step_input.kwargs),
                            approval=(
                                None
                                if plugin_approvals is None
                                else plugin_approvals.get(step.step_id)
                            ),
                            cancel_event=active.cancel,
                        )
                    except TaskCancelledError as exc:
                        if active.cancel.is_set():
                            cancelled_status = (
                                WorkflowRunStatus.UNCERTAIN
                                if exc.side_effect_possible
                                else WorkflowRunStatus.CANCELLED
                            )
                            return self._update_run(
                                run.run_id,
                                cancelled_status,
                                None,
                                completed,
                            )
                        raise
                    completed += 1
                    self._update_run(
                        run.run_id,
                        WorkflowRunStatus.RUNNING,
                        None,
                        completed,
                    )
                    continue
                task_id: str | None = None
                with active.lock:
                    if active.cancel.is_set():
                        pass
                    else:
                        task_id = self._execution.submit_input(
                            step.operation_id,
                            step_input,
                            identity=identity,
                            approval=None
                            if task_approvals is None
                            else task_approvals.get(step.step_id),
                        )
                        active.task_id = task_id
                if task_id is None:
                    return self._update_run(
                        run.run_id, WorkflowRunStatus.CANCELLED, None, completed
                    )
                self._update_run(
                    run.run_id, WorkflowRunStatus.RUNNING, task_id, completed
                )
                context = self._wait_task(task_id, session_token, active)
                active.task_id = None
                if context.status is TaskStatus.CANCELLED:
                    return self._update_run(
                        run.run_id, WorkflowRunStatus.CANCELLED, None, completed
                    )
                if (
                    context.status is not TaskStatus.COMPLETED
                    or context.outcome_audit_failed
                ):
                    return self._update_run(
                        run.run_id, WorkflowRunStatus.FAILED, None, completed
                    )
                completed += 1
                self._update_run(run.run_id, WorkflowRunStatus.RUNNING, None, completed)
            return self._update_run(
                run.run_id, WorkflowRunStatus.COMPLETED, None, completed
            )
        except ActionPolicyError as exc:
            status = (
                WorkflowRunStatus.WAITING_FOR_APPROVAL
                if "approval" in str(exc).lower()
                else WorkflowRunStatus.FAILED
            )
            return self._update_run(run.run_id, status, None, completed)
        except (TimeoutError, ExecutionTimeoutError, ProcessError):
            return self._update_run(
                run.run_id, WorkflowRunStatus.UNCERTAIN, None, completed
            )
        except PermissionError:
            status = (
                WorkflowRunStatus.UNCERTAIN
                if active.task_id is not None
                else WorkflowRunStatus.FAILED
            )
            return self._update_run(run.run_id, status, None, completed)
        except Exception:
            return self._update_run(
                run.run_id, WorkflowRunStatus.FAILED, None, completed
            )
        finally:
            active.done.set()
            with self._lock:
                self._active.pop(run.run_id, None)

    def cancel(self, session_token: str, run_id: str) -> bool:
        identity = self._authenticated(session_token)
        with self._lock:
            run = self._active.get(run_id)
            if run is None or run.owner is not identity:
                return False
            with run.lock:
                run.cancel.set()
                task_id = run.task_id
                prepared = not run.dispatched
                if prepared:
                    try:
                        self._update_run(
                            run_id, WorkflowRunStatus.CANCELLED, None
                        )
                    finally:
                        run.done.set()
                        self._active.pop(run_id, None)
        if task_id is not None:
            try:
                self._execution.cancel(task_id, identity=identity)
            except PermissionError:
                pass
        self._record_event(
            identity, "workflow.cancelled", f"run:{run_id}", run_id, run_id
        )
        return True

    def get_run(self, session_token: str, run_id: str) -> WorkflowRun | None:
        identity = self._authenticated(session_token)
        with self._lock:
            run = self._runs.get(run_id)
        if run is None:
            run = self._load_run(run_id)
            if run is not None:
                with self._lock:
                    self._runs.setdefault(run_id, run)
        if run is None or run.owner_id != identity.id:
            return None
        return run

    def lifecycle_status(self, run_id: str) -> WorkflowRunStatus | None:
        """Return only a run's lifecycle state for composed services."""
        run = self._runs.get(run_id) or self._load_run(run_id)
        return None if run is None else run.status

    def workflow_fingerprint(
        self, session_token: str, workflow_id: str, version: str
    ) -> str | None:
        identity = self._authenticated(session_token)
        with self._lock:
            value = self._specs.get((workflow_id, version))
        if value is None or value[0] != identity.id:
            return None
        return value[1].fingerprint

    def validate_session(self, session_token: str) -> SecurityIdentity:
        """Resolve an active authenticated identity for composed services."""
        return self._authenticated(session_token)

    def request_step_approval(
        self,
        session_token: str,
        workflow_id: str,
        version: str,
        step_id: str,
        *,
        ttl_seconds: float = 300,
    ) -> ActionApproval:
        """Request policy approval for the exact immutable workflow step."""
        identity = self._authenticated(session_token)
        with self._lock:
            entry = self._specs.get((workflow_id, version))
        if entry is None or entry[0] != identity.id:
            raise PermissionError("workflow is unavailable to this principal.")
        spec = entry[1]
        step = next((item for item in spec.steps if item.step_id == step_id), None)
        if step is None:
            raise KeyError("workflow step not found.")
        operation_version = (
            self._execution.operation_version(step.operation_id)
            if step.plugin_id is None
            else self._validate_plugin_step(
                session_token,
                step,
                require_enabled=False,
            )
        )
        if operation_version != step.operation_version:
            raise PermissionError("workflow operation version changed.")
        snapshot = _with_workflow_metadata(
            step.input,
            {
                "workflow_id": workflow_id,
                "workflow_version": version,
                "workflow_fingerprint": spec.fingerprint,
                "workflow_step_id": step.step_id,
                "operation_version": operation_version,
            },
        )
        return self._policy_required().request_approval(
            identity,
            self._step_action(identity, spec, step, operation_version, snapshot),
            ttl_seconds=ttl_seconds,
        )

    def _authenticated(self, token: str) -> SecurityIdentity:
        if (
            self._security is None
            or self._policy is None
            or self._resolve is None
            or not isinstance(token, str)
            or not token
        ):
            raise PermissionError("authenticated workflow services are unavailable.")
        identity = self._resolve(token)
        if (
            not isinstance(identity, SecurityIdentity)
            or self._security.security_manager.get_identity(identity.id) is not identity
            or self._policy.security is not self._security.security_manager
        ):
            raise PermissionError("an active authenticated session is required.")
        return identity

    def _policy_required(self) -> ActionPolicy:
        if self._policy is None:
            raise PermissionError("workflow ActionPolicy is unavailable.")
        return self._policy

    def _validate_plugin_step(
        self,
        session_token: str,
        step: WorkflowStep,
        *,
        require_enabled: bool,
    ) -> str:
        plugin_service = self._plugins
        if plugin_service is None or step.plugin_id is None:
            raise PermissionError("workflow plugin execution is unavailable.")
        metadata = plugin_service.get_plugin(session_token, step.plugin_id)
        if metadata is None or metadata.version != step.plugin_version:
            raise PermissionError("workflow plugin version is stale or unavailable.")
        if require_enabled and metadata.state != "enabled":
            raise PermissionError("workflow plugin is not enabled.")
        operation_version = plugin_service.operation_version(
            session_token,
            step.plugin_id,
            step.operation_id,
        )
        if operation_version is None:
            raise PermissionError("workflow plugin operation is unavailable.")
        return operation_version

    @staticmethod
    def _step_action(
        identity: SecurityIdentity,
        spec: WorkflowSpec,
        step: WorkflowStep,
        operation_version: str,
        snapshot: TaskInput,
    ) -> ProposedAction:
        arguments: dict[str, object] = {
            "workflow_id": spec.workflow_id,
            "workflow_version": spec.version,
            "workflow_fingerprint": spec.fingerprint,
            "step_id": step.step_id,
            "operation_id": step.operation_id,
            "operation_version": operation_version,
            "input": json.loads(snapshot.canonical_json),
        }
        if step.plugin_id is not None:
            arguments["plugin_id"] = step.plugin_id
            arguments["plugin_version"] = step.plugin_version
        return ProposedAction(
            principal_id=identity.id,
            action_type=ActionType.WORKFLOW,
            operation="workflow:step@1",
            resource=f"workflow:{spec.workflow_id}@{spec.version}:step:{step.step_id}",
            origin=ActionOrigin.USER,
            arguments=arguments,
        )

    def _wait_task(self, task_id: str, token: str, active: _ActiveRun) -> Any:
        deadline = time.monotonic() + self._step_timeout
        while time.monotonic() < deadline:
            if active.cancel.is_set():
                try:
                    self._execution.cancel(task_id, identity=active.owner)
                except Exception:
                    pass
                context = self._execution.get_context(task_id, identity=active.owner)
                if context is not None and context.is_finished:
                    return context
            self._authenticated(token)
            context = self._execution.get_context(task_id, identity=active.owner)
            if context is None:
                raise PermissionError("workflow task is unavailable.")
            if context.is_finished:
                return context
            time.sleep(self._poll_interval)
        try:
            self._execution.cancel(task_id, identity=active.owner)
        except Exception:
            pass
        raise TimeoutError("workflow task completion is uncertain.")

    def _ensure_store(self) -> None:
        if self._database is None:
            return
        self._database.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.executescript(
                "CREATE TABLE IF NOT EXISTS secure_workflows ("
                "workflow_id TEXT NOT NULL, version TEXT NOT NULL, "
                "owner_id TEXT NOT NULL, "
                "fingerprint TEXT NOT NULL, updated_at TEXT NOT NULL, "
                "PRIMARY KEY(workflow_id, version));"
                "CREATE TABLE IF NOT EXISTS workflow_runs ("
                "run_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, "
                "version TEXT NOT NULL, owner_id TEXT NOT NULL, "
                "status TEXT NOT NULL, completed_steps INTEGER NOT NULL, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, task_id TEXT);"
                "CREATE TABLE IF NOT EXISTS workflow_history ("
                "sequence INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, "
                "owner_id TEXT NOT NULL, "
                "operation TEXT NOT NULL, resource TEXT, fingerprint TEXT NOT NULL, "
                "created_at TEXT NOT NULL);"
            )

    def _connect(self) -> sqlite3.Connection:
        if self._database is None:
            raise RuntimeError("durable workflow storage is not configured.")
        return sqlite3.connect(self._database, timeout=10)

    def _persist_spec_if_compatible(
        self, identity: SecurityIdentity, spec: WorkflowSpec
    ) -> None:
        """Atomically bind an immutable workflow definition in durable storage."""
        if self._database is None:
            raise RuntimeError("durable workflow storage is not configured.")

        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT owner_id, fingerprint FROM secure_workflows "
                "WHERE workflow_id=? AND version=?",
                (spec.workflow_id, spec.version),
            ).fetchone()

            expected = (identity.id, spec.fingerprint)

            if row is None:
                connection.execute(
                    "INSERT INTO secure_workflows "
                    "(workflow_id, version, owner_id, fingerprint, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        spec.workflow_id,
                        spec.version,
                        identity.id,
                        spec.fingerprint,
                        _now(),
                    ),
                )
            elif (str(row[0]), str(row[1])) != expected:
                raise ValueError(
                    "workflow does not match its persisted definition."
                )
            else:
                connection.execute(
                    "UPDATE secure_workflows SET updated_at=? "
                    "WHERE workflow_id=? AND version=?",
                    (_now(), spec.workflow_id, spec.version),
                )

            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _save_run(self, run: WorkflowRun) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "INSERT INTO workflow_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id) DO UPDATE SET status=excluded.status, "
                "completed_steps=excluded.completed_steps, "
                "updated_at=excluded.updated_at, task_id=excluded.task_id",
                (
                    run.run_id,
                    run.workflow_id,
                    run.workflow_version,
                    run.owner_id,
                    run.status.value,
                    run.completed_steps,
                    run.created_at.isoformat(),
                    run.updated_at.isoformat(),
                    run.task_id,
                ),
            )

    def _load_run(self, run_id: str) -> WorkflowRun | None:
        with closing(self._connect()) as connection, connection:
            row = connection.execute(
                "SELECT run_id, workflow_id, version, owner_id, status, "
                "completed_steps, created_at, updated_at, task_id "
                "FROM workflow_runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return WorkflowRun(
            row[0],
            row[1],
            row[2],
            row[3],
            WorkflowRunStatus(row[4]),
            row[5],
            datetime.fromisoformat(row[6]),
            datetime.fromisoformat(row[7]),
            row[8],
        )

    def _update_run(
        self,
        run_id: str,
        status: WorkflowRunStatus,
        task_id: str | None,
        completed: int | None = None,
    ) -> WorkflowRun:
        with self._lock:
            current = self._runs[run_id]
            if current.status is WorkflowRunStatus.UNCERTAIN:
                return current
            allowed = {
                WorkflowRunStatus.QUEUED: {
                    WorkflowRunStatus.RUNNING,
                    WorkflowRunStatus.CANCELLED,
                    WorkflowRunStatus.UNCERTAIN,
                    WorkflowRunStatus.FAILED,
                    WorkflowRunStatus.EXPIRED,
                },
                WorkflowRunStatus.RUNNING: {
                    WorkflowRunStatus.RUNNING,
                    WorkflowRunStatus.WAITING_FOR_APPROVAL,
                    WorkflowRunStatus.COMPLETED,
                    WorkflowRunStatus.FAILED,
                    WorkflowRunStatus.CANCELLED,
                    WorkflowRunStatus.UNCERTAIN,
                },
                WorkflowRunStatus.WAITING_FOR_APPROVAL: {
                    WorkflowRunStatus.RUNNING,
                    WorkflowRunStatus.CANCELLED,
                    WorkflowRunStatus.FAILED,
                    WorkflowRunStatus.UNCERTAIN,
                },
                WorkflowRunStatus.COMPLETED: set(),
                WorkflowRunStatus.FAILED: set(),
                WorkflowRunStatus.CANCELLED: set(),
                WorkflowRunStatus.UNCERTAIN: set(),
                WorkflowRunStatus.EXPIRED: set(),
            }
            if status not in allowed[current.status]:
                message = (
                    f"invalid workflow transition {current.status.value} -> "
                    f"{status.value}"
                )
                raise RuntimeError(message)
            updated = WorkflowRun(
                current.run_id,
                current.workflow_id,
                current.workflow_version,
                current.owner_id,
                status,
                current.completed_steps if completed is None else completed,
                current.created_at,
                _utcnow(),
                task_id,
            )
            entry = self._specs.get((current.workflow_id, current.workflow_version))
            workflow_fingerprint = (
                entry[1].fingerprint
                if entry is not None
                else hashlib.sha256(
                    f"{current.workflow_id}\0{current.workflow_version}".encode()
                ).hexdigest()
            )
            if self._policy is None:
                raise PermissionError("workflow auditing is unavailable.")
            event = ActionAuditEvent(
                timestamp=updated.updated_at,
                principal_id=updated.owner_id,
                action_type=ActionType.WORKFLOW.value,
                operation=f"workflow.run.{status.value}",
                resource=f"run:{run_id}",
                action_fingerprint=workflow_fingerprint,
                phase=status.value,
                allowed=status
                not in {
                    WorkflowRunStatus.FAILED,
                    WorkflowRunStatus.CANCELLED,
                },
                correlation_id=run_id,
            )
            recorder = self._policy.audit_recorder
            shared_sqlite = (
                self._database is not None
                and isinstance(recorder, SQLiteActionAuditRecorder)
                and recorder.database == self._database
            )
            if shared_sqlite:
                sqlite_recorder = cast(SQLiteActionAuditRecorder, recorder)
                with closing(self._connect()) as connection:
                    try:
                        connection.execute("BEGIN IMMEDIATE")
                        if not sqlite_recorder.verify_in_transaction(connection):
                            raise RuntimeError(
                                "workflow audit chain verification failed."
                            )
                        sqlite_recorder.record_in_transaction(connection, event)
                        connection.execute(
                            "INSERT INTO workflow_history "
                            "(run_id, owner_id, operation, resource, "
                            "fingerprint, created_at) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (
                                run_id,
                                updated.owner_id,
                                f"workflow.run.{status.value}",
                                f"run:{run_id}",
                                workflow_fingerprint,
                                updated.updated_at.isoformat(),
                            ),
                        )
                        connection.execute(
                            "INSERT INTO workflow_runs "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                            "ON CONFLICT(run_id) DO UPDATE SET status=excluded.status, "
                            "completed_steps=excluded.completed_steps, "
                            "updated_at=excluded.updated_at, task_id=excluded.task_id",
                            (
                                updated.run_id,
                                updated.workflow_id,
                                updated.workflow_version,
                                updated.owner_id,
                                updated.status.value,
                                updated.completed_steps,
                                updated.created_at.isoformat(),
                                updated.updated_at.isoformat(),
                                updated.task_id,
                            ),
                        )
                        connection.commit()
                    except BaseException:
                        connection.rollback()
                        raise
            else:
                recorder.record(event)
                with closing(self._connect()) as connection, connection:
                    connection.execute(
                        "INSERT INTO workflow_history "
                        "(run_id, owner_id, operation, resource, "
                        "fingerprint, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            run_id,
                            updated.owner_id,
                            f"workflow.run.{status.value}",
                            f"run:{run_id}",
                            workflow_fingerprint,
                            updated.updated_at.isoformat(),
                        ),
                    )
                self._save_run(updated)
            self._runs[run_id] = updated
        return updated

    def _record_event_and_save_run(
        self,
        identity: SecurityIdentity,
        operation: str,
        resource: str,
        fingerprint: str,
        run: WorkflowRun,
    ) -> None:
        """Persist submission audit, history, and run state as one SQLite unit."""
        if self._policy is None:
            raise PermissionError("workflow auditing is unavailable.")
        event = ActionAuditEvent(
            timestamp=_utcnow(),
            principal_id=identity.id,
            action_type=ActionType.WORKFLOW.value,
            operation=operation,
            resource=resource,
            action_fingerprint=fingerprint,
            phase="workflow_lifecycle",
            allowed=True,
            correlation_id=run.run_id,
        )
        recorder = self._policy.audit_recorder
        shared_sqlite = (
            self._database is not None
            and isinstance(recorder, SQLiteActionAuditRecorder)
            and recorder.database == self._database
        )
        if not shared_sqlite:
            self._record_event(
                identity, operation, resource, fingerprint, run.run_id
            )
            self._save_run(run)
            return
        sqlite_recorder = cast(SQLiteActionAuditRecorder, recorder)
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                if not sqlite_recorder.verify_in_transaction(connection):
                    raise RuntimeError(
                        "workflow audit chain verification failed."
                    )
                sqlite_recorder.record_in_transaction(connection, event)
                connection.execute(
                    "INSERT INTO workflow_history "
                    "(run_id, owner_id, operation, resource, fingerprint, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        run.run_id,
                        identity.id,
                        operation,
                        resource,
                        fingerprint,
                        _now(),
                    ),
                )
                connection.execute(
                    "INSERT INTO workflow_runs "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run.run_id,
                        run.workflow_id,
                        run.workflow_version,
                        run.owner_id,
                        run.status.value,
                        run.completed_steps,
                        run.created_at.isoformat(),
                        run.updated_at.isoformat(),
                        run.task_id,
                    ),
                )
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def _record_event(
        self,
        identity: SecurityIdentity,
        operation: str,
        resource: str,
        fingerprint: str,
        run_id: str | None = None,
    ) -> None:
        if self._policy is None:
            raise PermissionError("workflow auditing is unavailable.")
        event = ActionAuditEvent(
            timestamp=_utcnow(),
            principal_id=identity.id,
            action_type="workflow",
            operation=operation,
            resource=resource,
            action_fingerprint=fingerprint,
            phase="workflow_lifecycle",
            allowed=True,
            correlation_id=run_id or uuid4().hex,
        )
        recorder = self._policy.audit_recorder
        shared_sqlite = (
            self._database is not None
            and isinstance(recorder, SQLiteActionAuditRecorder)
            and recorder.database == self._database
        )
        if shared_sqlite:
            sqlite_recorder = cast(SQLiteActionAuditRecorder, recorder)
            with closing(self._connect()) as connection:
                try:
                    connection.execute("BEGIN IMMEDIATE")
                    sqlite_recorder.record_in_transaction(connection, event)
                    connection.execute(
                        "INSERT INTO workflow_history "
                        "(run_id, owner_id, operation, resource, "
                        "fingerprint, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (run_id, identity.id, operation, resource, fingerprint, _now()),
                    )
                    connection.commit()
                except BaseException:
                    connection.rollback()
                    raise
        else:
            recorder.record(event)
            if self._database is not None:
                with closing(self._connect()) as connection, connection:
                    connection.execute(
                        "INSERT INTO workflow_history "
                        "(run_id, owner_id, operation, resource, "
                        "fingerprint, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (run_id, identity.id, operation, resource, fingerprint, _now()),
                    )


def _with_workflow_metadata(
    input_snapshot: TaskInput, metadata: Mapping[str, Any]
) -> TaskInput:
    payload = {
        "args": _thaw(input_snapshot.args),
        "kwargs": _thaw(input_snapshot.kwargs),
        "metadata": {
            **_thaw(input_snapshot.metadata),
            "sentinel_workflow": dict(metadata),
        },
    }
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return TaskInput(encoded)


def _input_fingerprint(input_snapshot: TaskInput) -> str:
    return hashlib.sha256(input_snapshot.canonical_json).hexdigest()


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _now() -> str:
    return _utcnow().isoformat()
