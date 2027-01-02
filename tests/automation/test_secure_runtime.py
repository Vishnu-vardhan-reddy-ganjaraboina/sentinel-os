from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event, Thread

import pytest

from sentinel.application import Application
from sentinel.automation.secure_runtime import (
    SecureWorkflowRuntimeService,
    WorkflowRunStatus,
    WorkflowSpec,
    WorkflowStep,
)
from sentinel.execution.task import TaskInput
from sentinel.execution.task_invocation import TaskOperation
from sentinel.infrastructure.secure_scheduler import SecureSchedulerRuntimeService
from sentinel.security.action_policy import (
    ActionPolicy,
    ActionRisk,
    ActionRule,
    ActionType,
)
from sentinel.security.approval import SQLiteApprovalService
from sentinel.security.audit import SQLiteActionAuditRecorder
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.service import SecurityService


class SecureRuntimeFixture:
    def __init__(
        self, application: Application, database: Path, calls: list[str]
    ) -> None:
        self.application = application
        self.database = database
        self.calls = calls
        security = application.security_service
        assert security is not None
        self.security = security
        owner = security.authenticate_identity(
            SecurityCredentials("workflow-owner", "owner-secret")
        )
        approver = security.get_identity("workflow-approver")
        other = security.get_identity("workflow-other")
        assert owner is not None
        assert approver is not None
        assert other is not None
        self.owner: SecurityIdentity = owner
        self.approver: SecurityIdentity = approver
        self.other: SecurityIdentity = other
        self.session = security.create_session_for_identity(owner)
        self.other_session = security.create_session_for_identity(other)
        approvals = application.approval_verifier
        audit = application.audit_recorder
        assert isinstance(approvals, SQLiteApprovalService)
        assert isinstance(audit, SQLiteActionAuditRecorder)
        self.approvals: SQLiteApprovalService = approvals
        self.audit: SQLiteActionAuditRecorder = audit


@pytest.fixture
def secure_runtime(tmp_path: Path) -> Generator[SecureRuntimeFixture]:
    database = tmp_path / "workflow.sqlite3"
    audit = SQLiteActionAuditRecorder(database)
    security = SecurityService(audit_recorder=audit)
    owner = SecurityIdentity("workflow-owner", "Workflow Owner", {Role.USER})
    approver = SecurityIdentity("workflow-approver", "Workflow Approver", {Role.ADMIN})
    other = SecurityIdentity("workflow-other", "Other User", {Role.GUEST})
    security.register_identity(
        owner, SecurityCredentials("workflow-owner", "owner-secret")
    )
    security.register_identity(
        approver, SecurityCredentials("workflow-approver", "approver-secret")
    )
    security.register_identity(
        other, SecurityCredentials("workflow-other", "other-secret")
    )
    security.grant(Role.USER, (Permission.EXECUTE,))
    security.grant(Role.ADMIN, (Permission.APPROVE,))
    approval_service = SQLiteApprovalService(database, security.security_manager, audit)
    calls: list[str] = []

    def effect(value: str) -> None:
        calls.append(value)

    rules = (
        ActionRule(
            ActionType.TASK,
            "task:secure-effect@1",
            risk=ActionRisk.LOW,
            resource_prefix="task:secure-effect:",
        ),
        ActionRule(
            ActionType.WORKFLOW,
            "workflow:create@1",
            risk=ActionRisk.LOW,
            resource_prefix="workflow:",
        ),
        ActionRule(
            ActionType.WORKFLOW,
            "workflow:submit@1",
            risk=ActionRisk.LOW,
            resource_prefix="workflow:",
        ),
        ActionRule(
            ActionType.WORKFLOW,
            "workflow:step@1",
            risk=ActionRisk.LOW,
            resource_prefix="workflow:",
        ),
        ActionRule(
            ActionType.SCHEDULE,
            "schedule:create@1",
            risk=ActionRisk.LOW,
            resource_prefix="schedule:",
        ),
        ActionRule(
            ActionType.SCHEDULE,
            "schedule:trigger@1",
            risk=ActionRisk.LOW,
            resource_prefix="schedule:",
        ),
        ActionRule(
            ActionType.SCHEDULE,
            "schedule:rebind@1",
            risk=ActionRisk.LOW,
            resource_prefix="schedule:",
        ),
        ActionRule(
            ActionType.SCHEDULE,
            "schedule:cancel@1",
            risk=ActionRisk.LOW,
            resource_prefix="schedule:",
        ),
    )
    policy = ActionPolicy(
        security.security_manager,
        rules,
        audit_recorder=audit,
        approval_verifier=approval_service,
    )
    application = Application(
        security_service=security,
        action_policy=policy,
        approval_verifier=approval_service,
        task_operations=(TaskOperation("secure-effect", effect),),
    )
    fixture = SecureRuntimeFixture(application, database, calls)
    yield fixture
    if not application.running:
        application.start()
    application.shutdown()


def _spec(*, steps: tuple[WorkflowStep, ...] | None = None) -> WorkflowSpec:
    input_snapshot = TaskInput(b'{"args":["effect"],"kwargs":{},"metadata":{}}')
    return WorkflowSpec(
        "secure-workflow",
        "1",
        steps or (WorkflowStep("first", "secure-effect", input_snapshot),),
    )


def test_workflow_definition_binding_is_atomic_across_runtime_instances(
    secure_runtime: SecureRuntimeFixture,
) -> None:
    application = secure_runtime.application
    policy = application.action_policy
    resolver = application.identity_resolver
    assert policy is not None
    assert resolver is not None

    execution = application.runtime.execution
    first_service = application.workflows
    second_service = SecureWorkflowRuntimeService(
        execution,
        secure_runtime.security,
        policy,
        resolver.resolve,
        secure_runtime.database,
    )

    first_spec = _spec()
    second_spec = _spec(
        steps=(
            WorkflowStep(
                "alternate",
                "secure-effect",
                TaskInput(
                    b'{"args":["effect"],"kwargs":{},"metadata":{}}'
                ),
            ),
        )
    )
    assert first_spec.fingerprint != second_spec.fingerprint

    barrier = Barrier(2)

    def bind(
        item: tuple[SecureWorkflowRuntimeService, WorkflowSpec],
    ) -> bool:
        service, spec = item
        barrier.wait(timeout=5)
        try:
            service._persist_spec_if_compatible(secure_runtime.owner, spec)
        except ValueError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                bind,
                (
                    (first_service, first_spec),
                    (second_service, second_spec),
                ),
            )
        )

    assert sum(results) == 1

    with closing(sqlite3.connect(secure_runtime.database)) as connection, connection:
        row = connection.execute(
            "SELECT owner_id, fingerprint FROM secure_workflows "
            "WHERE workflow_id=? AND version=?",
            (first_spec.workflow_id, first_spec.version),
        ).fetchone()

    assert row is not None
    assert row[0] == secure_runtime.owner.id
    assert row[1] in {
        first_spec.fingerprint,
        second_spec.fingerprint,
    }

    winner_index = results.index(True)
    loser_index = 1 - winner_index
    services = (first_service, second_service)
    specs = (first_spec, second_spec)

    services[winner_index].register(
        secure_runtime.session.token,
        specs[winner_index],
    )

    with pytest.raises(ValueError):
        services[loser_index].register(
            secure_runtime.session.token,
            specs[loser_index],
        )

    key = (first_spec.workflow_id, first_spec.version)
    assert key not in services[loser_index]._specs


def test_workflow_state_and_audit_roll_back_together_on_audit_failure(
    secure_runtime: SecureRuntimeFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = secure_runtime.application.workflows
    spec = _spec()
    service.register(secure_runtime.session.token, spec)
    prepared = service.prepare(
        secure_runtime.session.token, spec.workflow_id, spec.version
    )
    before_events = len(secure_runtime.audit.events)

    def fail_audit(*args: object, **kwargs: object) -> None:
        raise OSError("injected audit transaction failure")

    monkeypatch.setattr(
        secure_runtime.audit, "record_in_transaction", fail_audit
    )

    with pytest.raises(OSError, match="injected audit transaction failure"):
        service._update_run(
            prepared.run_id, WorkflowRunStatus.RUNNING, None
        )

    assert service.lifecycle_status(prepared.run_id) is WorkflowRunStatus.QUEUED
    assert service._runs[prepared.run_id] == prepared
    assert len(secure_runtime.audit.events) == before_events
    with closing(sqlite3.connect(secure_runtime.database)) as connection:
        row = connection.execute(
            "SELECT status FROM workflow_runs WHERE run_id=?",
            (prepared.run_id,),
        ).fetchone()
        history_count = connection.execute(
            "SELECT COUNT(*) FROM workflow_history WHERE run_id=? "
            "AND operation='workflow.run.running'",
            (prepared.run_id,),
        ).fetchone()[0]
    assert row == (WorkflowRunStatus.QUEUED.value,)
    assert history_count == 0
    # Restore the recorder before fixture shutdown, which also persists run state.
    monkeypatch.undo()


def test_secure_workflow_rejects_callback_payloads_and_scopes_state(
    secure_runtime: SecureRuntimeFixture,
) -> None:
    with pytest.raises(TypeError):
        WorkflowStep("malicious", callback=lambda: None)  # type: ignore[call-arg]

    service = secure_runtime.application.workflows
    spec = _spec()
    service.register(secure_runtime.session.token, spec)
    run = service.submit(secure_runtime.session.token, spec.workflow_id, spec.version)

    assert run.status is WorkflowRunStatus.COMPLETED
    assert service.get_run(secure_runtime.session.token, run.run_id) == run
    assert service.get_run(secure_runtime.other_session.token, run.run_id) is None
    assert secure_runtime.calls == ["effect"]


def test_cancellation_before_dispatch_prevents_any_callback(
    secure_runtime: SecureRuntimeFixture,
) -> None:
    service = secure_runtime.application.workflows
    spec = _spec()
    service.register(secure_runtime.session.token, spec)
    prepared = service.prepare(
        secure_runtime.session.token,
        spec.workflow_id,
        spec.version,
    )

    assert service.cancel(secure_runtime.session.token, prepared.run_id)
    assert not service.dispatch(secure_runtime.session.token, prepared.run_id)
    cancelled = service.wait(secure_runtime.session.token, prepared.run_id)
    assert cancelled.status is WorkflowRunStatus.CANCELLED
    assert secure_runtime.calls == []


def test_shutdown_cancels_prepared_work_without_waiting_for_worker(
    secure_runtime: SecureRuntimeFixture,
) -> None:
    service = secure_runtime.application.workflows
    spec = _spec()
    service.register(secure_runtime.session.token, spec)
    prepared = service.prepare(
        secure_runtime.session.token,
        spec.workflow_id,
        spec.version,
    )

    started = time.monotonic()
    service.shutdown()

    assert time.monotonic() - started < 1
    cancelled = service.get_run(secure_runtime.session.token, prepared.run_id)
    assert cancelled is not None
    assert cancelled.status is WorkflowRunStatus.CANCELLED
    assert secure_runtime.calls == []


def test_concurrent_dispatch_starts_only_one_workflow_worker(
    secure_runtime: SecureRuntimeFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = secure_runtime.application.workflows
    spec = _spec()
    service.register(secure_runtime.session.token, spec)
    prepared = service.prepare(
        secure_runtime.session.token,
        spec.workflow_id,
        spec.version,
    )
    release_worker = Event()

    class GatedThread:
        def __init__(
            self,
            *,
            target: Callable[..., object],
            args: tuple[object, ...],
            name: str,
            daemon: bool,
        ) -> None:
            self._thread = Thread(
                target=self._run,
                args=(release_worker, target, args),
                name=name,
                daemon=daemon,
            )

        @staticmethod
        def _run(
            gate: Event, target: Callable[..., object], args: tuple[object, ...]
        ) -> None:
            gate.wait()
            target(*args)

        def start(self) -> None:
            self._thread.start()

    monkeypatch.setattr(
        "sentinel.automation.secure_runtime.Thread", GatedThread
    )
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = tuple(
                pool.map(
                    lambda _: service.dispatch(
                        secure_runtime.session.token, prepared.run_id
                    ),
                    range(2),
                )
            )
        assert sum(results) == 1
    finally:
        release_worker.set()

    completed = service.wait(secure_runtime.session.token, prepared.run_id)
    assert completed.status is WorkflowRunStatus.COMPLETED
    assert secure_runtime.calls == ["effect"]


def test_high_risk_workflow_waits_for_exact_approval_then_resumes_once(
    secure_runtime: SecureRuntimeFixture,
) -> None:
    policy = secure_runtime.application.action_policy
    assert policy is not None
    original = policy.rules
    high_step_rules = tuple(
        ActionRule(
            rule.action_type,
            rule.operation,
            risk=(
                ActionRisk.HIGH if rule.operation == "workflow:step@1" else rule.risk
            ),
            resource=rule.resource,
            resource_prefix=rule.resource_prefix,
            argument_schema=rule.argument_schema,
            permission=rule.permission,
        )
        for rule in original
    )
    replacement = ActionPolicy(
        secure_runtime.security.security_manager,
        high_step_rules,
        audit_recorder=secure_runtime.audit,
        approval_verifier=secure_runtime.approvals,
    )
    # Use the production-composed service's shared dependencies with an
    # explicit policy that requires approval for the one workflow step.
    execution = secure_runtime.application.runtime.execution
    resolver = secure_runtime.application.identity_resolver
    assert resolver is not None
    service = SecureWorkflowRuntimeService(
        execution,
        secure_runtime.security,
        replacement,
        resolver.resolve,
        secure_runtime.database,
    )
    spec = _spec()
    service.register(secure_runtime.session.token, spec)
    waiting = service.submit(
        secure_runtime.session.token, spec.workflow_id, spec.version
    )

    assert waiting.status is WorkflowRunStatus.WAITING_FOR_APPROVAL
    assert secure_runtime.calls == []
    approval = service.request_step_approval(
        secure_runtime.session.token, spec.workflow_id, spec.version, "first"
    )
    request = secure_runtime.approvals.pending_requests(secure_runtime.approver)[0]
    secure_runtime.approvals.decide(
        request.approval_id,
        secure_runtime.approver,
        approved=True,
    )
    completed = service.resume(
        secure_runtime.session.token,
        waiting.run_id,
        approvals={"first": approval},
    )

    assert completed.status is WorkflowRunStatus.COMPLETED
    assert secure_runtime.calls == ["effect"]
    with pytest.raises(ValueError, match="only an approval-waiting"):
        service.resume(
            secure_runtime.session.token,
            waiting.run_id,
            approvals={"first": approval},
        )


def test_policy_revocation_between_steps_stops_workflow_continuation(
    secure_runtime: SecureRuntimeFixture,
) -> None:
    input_snapshot = TaskInput(b'{"args":["effect"],"kwargs":{},"metadata":{}}')
    spec = _spec(
        steps=(
            WorkflowStep("first", "secure-effect", input_snapshot),
            WorkflowStep("second", "secure-effect", input_snapshot),
        )
    )
    service = secure_runtime.application.workflows
    service.register(secure_runtime.session.token, spec)

    def revoke_after_first(value: str) -> None:
        secure_runtime.calls.append(value)
        if len(secure_runtime.calls) == 1:
            secure_runtime.security.revoke(Role.USER, (Permission.EXECUTE,))

    # Operation registrations are immutable, so this test uses a service
    # built with the revocation callback and the same policy boundary.
    base_policy = secure_runtime.application.action_policy
    assert base_policy is not None
    replacement_app = Application(
        security_service=secure_runtime.security,
        action_policy=base_policy,
        approval_verifier=secure_runtime.approvals,
        task_operations=(TaskOperation("secure-effect", revoke_after_first),),
    )
    replacement = replacement_app.workflows
    replacement.register(secure_runtime.session.token, spec)
    run = replacement.submit(
        secure_runtime.session.token, spec.workflow_id, spec.version
    )

    assert run.status is WorkflowRunStatus.FAILED
    assert secure_runtime.calls == ["effect"]
    replacement_app.start()
    replacement_app.shutdown()


def test_scheduler_claims_one_occurrence_under_concurrent_workers(
    secure_runtime: SecureRuntimeFixture,
) -> None:
    service = secure_runtime.application.workflows
    spec = _spec()
    service.register(secure_runtime.session.token, spec)
    scheduler = secure_runtime.application.scheduler
    # Keep the next recurrence comfortably in the future while making
    # the current occurrence due. A one-second interval can elapse during
    # slow Windows CI execution and correctly create an additional skipped
    # occurrence, making this approval test timing-dependent.
    schedule = scheduler.create(
        secure_runtime.session.token,
        spec.workflow_id,
        spec.version,
        60,
    )
    with closing(sqlite3.connect(secure_runtime.database)) as connection, connection:
        connection.execute(
            "UPDATE secure_schedules SET next_run_at=? WHERE schedule_id=?",
            (
                (datetime.now(UTC) - timedelta(milliseconds=500)).isoformat(),
                schedule.schedule_id,
            ),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = tuple(pool.map(lambda _: scheduler.run_due_once(), range(2)))

    occurrences = scheduler.list_occurrences(
        secure_runtime.session.token,
        schedule.schedule_id,
    )
    deadline = time.monotonic() + 3
    while any(item.status == "running" for item in occurrences):
        if time.monotonic() >= deadline:
            raise AssertionError("concurrent occurrence did not finish")
        time.sleep(0.01)
        occurrences = scheduler.list_occurrences(
            secure_runtime.session.token,
            schedule.schedule_id,
        )
    assert sum(results) == 1
    claimed = [item for item in occurrences if item.status != "skipped"]
    assert len(claimed) == 1
    assert claimed[0].status == WorkflowRunStatus.COMPLETED.value
    assert all(item.run_id is None for item in occurrences if item.status == "skipped")
    assert secure_runtime.calls == ["effect"]


def test_schedule_cancel_between_run_binding_and_dispatch_stays_cancelled(
    secure_runtime: SecureRuntimeFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = secure_runtime.application.workflows
    spec = _spec()
    service.register(secure_runtime.session.token, spec)
    scheduler = secure_runtime.application.scheduler
    schedule = scheduler.create(
        secure_runtime.session.token,
        spec.workflow_id,
        spec.version,
        1,
    )
    with closing(sqlite3.connect(secure_runtime.database)) as connection, connection:
        connection.execute(
            "UPDATE secure_schedules SET next_run_at=? WHERE schedule_id=?",
            (
                (datetime.now(UTC) - timedelta(milliseconds=500)).isoformat(),
                schedule.schedule_id,
            ),
        )

    dispatch_entered = Event()
    release_dispatch = Event()
    original_dispatch = service.dispatch

    def gated_dispatch(session_token: str, run_id: str) -> bool:
        dispatch_entered.set()
        assert release_dispatch.wait(3)
        return original_dispatch(session_token, run_id)

    monkeypatch.setattr(service, "dispatch", gated_dispatch)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(scheduler.run_due_once)
            assert dispatch_entered.wait(3)
            assert scheduler.cancel(
                secure_runtime.session.token, schedule.schedule_id
            )
            release_dispatch.set()
            assert future.result(timeout=3) == 1
    finally:
        release_dispatch.set()

    occurrences = scheduler.list_occurrences(
        secure_runtime.session.token,
        schedule.schedule_id,
    )
    assert len(occurrences) == 1
    assert occurrences[0].status == WorkflowRunStatus.CANCELLED.value
    assert secure_runtime.calls == []


def test_stale_schedule_transition_cannot_overwrite_new_status(
    secure_runtime: SecureRuntimeFixture,
) -> None:
    service = secure_runtime.application.workflows
    spec = _spec()
    service.register(secure_runtime.session.token, spec)
    scheduler = secure_runtime.application.scheduler
    schedule = scheduler.create(
        secure_runtime.session.token,
        spec.workflow_id,
        spec.version,
        3600,
    )

    cancelled = scheduler._replace_record(schedule, status="cancelled")

    assert cancelled.status == "cancelled"
    with pytest.raises(ValueError, match="schedule changed before status update"):
        scheduler._replace_record(schedule, status="paused")

    current = scheduler.get(secure_runtime.session.token, schedule.schedule_id)
    assert current is not None
    assert current.status == "cancelled"


def test_restart_requires_rebinding_schedule_to_fresh_session(
    secure_runtime: SecureRuntimeFixture,
) -> None:
    app = secure_runtime.application
    spec = _spec()
    app.workflows.register(secure_runtime.session.token, spec)
    schedule = app.scheduler.create(
        secure_runtime.session.token,
        spec.workflow_id,
        spec.version,
        3600,
    )

    app.start()
    app.shutdown()
    app.start()
    try:
        recovered = app.scheduler.get(
            secure_runtime.session.token,
            schedule.schedule_id,
        )
        assert recovered is not None
        assert recovered.status == "needs_rebind"
        rebound = app.scheduler.rebind(
            secure_runtime.session.token,
            schedule.schedule_id,
        )
        assert rebound.status == "active"
    finally:
        app.shutdown()


def test_restart_preserves_cancel_requested_occurrence(
    secure_runtime: SecureRuntimeFixture,
) -> None:
    app = secure_runtime.application
    spec = _spec()
    app.workflows.register(secure_runtime.session.token, spec)
    schedule = app.scheduler.create(
        secure_runtime.session.token,
        spec.workflow_id,
        spec.version,
        3600,
    )
    occurrence_id = "restart-cancel-requested"
    with closing(sqlite3.connect(secure_runtime.database)) as connection, connection:
        connection.execute(
            "INSERT INTO scheduled_occurrences "
            "(occurrence_id, schedule_id, due_at, status, run_id) "
            "VALUES (?, ?, ?, 'cancel_requested', ?)",
            (
                occurrence_id,
                schedule.schedule_id,
                datetime.now(UTC).isoformat(),
                "unresolved-workflow-run",
            ),
        )

    app.start()
    app.shutdown()
    app.start()
    try:
        with closing(sqlite3.connect(secure_runtime.database)) as connection:
            row = connection.execute(
                "SELECT status, run_id FROM scheduled_occurrences "
                "WHERE occurrence_id=?",
                (occurrence_id,),
            ).fetchone()
        assert row == ("cancel_requested", "unresolved-workflow-run")
    finally:
        app.shutdown()


def test_scheduler_waits_for_current_occurrence_approval(
    secure_runtime: SecureRuntimeFixture,
) -> None:
    base_policy = secure_runtime.application.action_policy
    resolver = secure_runtime.application.identity_resolver
    assert base_policy is not None
    assert resolver is not None
    rules = tuple(
        ActionRule(
            rule.action_type,
            rule.operation,
            risk=(
                ActionRisk.HIGH
                if rule.operation == "schedule:trigger@1"
                else rule.risk
            ),
            resource=rule.resource,
            resource_prefix=rule.resource_prefix,
            argument_schema=rule.argument_schema,
            permission=rule.permission,
        )
        for rule in base_policy.rules
    )
    policy = ActionPolicy(
        secure_runtime.security.security_manager,
        rules,
        audit_recorder=secure_runtime.audit,
        approval_verifier=secure_runtime.approvals,
    )
    scheduler = SecureSchedulerRuntimeService(
        secure_runtime.application.workflows,
        secure_runtime.security,
        policy,
        secure_runtime.database,
    )
    spec = _spec()
    secure_runtime.application.workflows.register(
        secure_runtime.session.token, spec
    )
    schedule = scheduler.create(
        secure_runtime.session.token,
        spec.workflow_id,
        spec.version,
        60,
    )
    with closing(sqlite3.connect(secure_runtime.database)) as connection, connection:
        connection.execute(
            "UPDATE secure_schedules SET next_run_at=? WHERE schedule_id=?",
            (
                (datetime.now(UTC) - timedelta(milliseconds=500)).isoformat(),
                schedule.schedule_id,
            ),
        )

    assert scheduler.run_due_once() == 1
    waiting = scheduler.list_occurrences(
        secure_runtime.session.token,
        schedule.schedule_id,
    )
    assert len(waiting) == 1
    assert waiting[0].status == "waiting_for_approval"
    assert secure_runtime.calls == []
    action = scheduler.occurrence_action(
        secure_runtime.session.token,
        waiting[0].occurrence_id,
    )
    approval = policy.request_approval(secure_runtime.owner, action)
    request = secure_runtime.approvals.pending_requests(secure_runtime.approver)[0]
    secure_runtime.approvals.decide(
        request.approval_id,
        secure_runtime.approver,
        approved=True,
    )
    resumed = scheduler.resume_occurrence(
        secure_runtime.session.token,
        waiting[0].occurrence_id,
        approval,
    )
    assert resumed.status == "running"
    deadline = time.monotonic() + 3
    completed = scheduler.list_occurrences(
        secure_runtime.session.token,
        schedule.schedule_id,
    )
    while completed[0].status == "running":
        if time.monotonic() >= deadline:
            raise AssertionError("approved scheduled occurrence did not complete")
        time.sleep(0.01)
        completed = scheduler.list_occurrences(
            secure_runtime.session.token,
            schedule.schedule_id,
        )
    assert completed[0].status == WorkflowRunStatus.COMPLETED.value
    assert secure_runtime.calls == ["effect"]

def test_workflow_registration_recovers_after_audit_failure(
    secure_runtime: SecureRuntimeFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = secure_runtime.application.workflows
    spec = _spec()
    key = (spec.workflow_id, spec.version)

    original_record = secure_runtime.audit.record_in_transaction

    def fail_lifecycle_audit(
        connection: sqlite3.Connection, event: object
    ) -> None:
        if getattr(event, "operation", None) == "workflow.registered":
            raise RuntimeError("simulated lifecycle audit failure")
        original_record(connection, event)

    monkeypatch.setattr(
        secure_runtime.audit, "record_in_transaction", fail_lifecycle_audit
    )

    with pytest.raises(RuntimeError, match="simulated lifecycle audit failure"):
        service.register(secure_runtime.session.token, spec)

    assert key not in service._specs

    with closing(sqlite3.connect(secure_runtime.database)) as connection, connection:
        persisted = connection.execute(
            "SELECT owner_id, fingerprint FROM secure_workflows "
            "WHERE workflow_id=? AND version=?",
            key,
        ).fetchone()
        history_count = connection.execute(
            "SELECT COUNT(*) FROM workflow_history "
            "WHERE owner_id=? AND operation=? AND resource=?",
            (
                secure_runtime.owner.id,
                "workflow.registered",
                f"workflow:{spec.workflow_id}@{spec.version}",
            ),
        ).fetchone()[0]

    assert persisted == (secure_runtime.owner.id, spec.fingerprint)
    assert history_count == 0

    monkeypatch.setattr(
        secure_runtime.audit, "record_in_transaction", original_record
    )

    assert service.register(secure_runtime.session.token, spec) == spec.fingerprint
    assert service._specs[key] == (secure_runtime.owner.id, spec)

    with closing(sqlite3.connect(secure_runtime.database)) as connection, connection:
        history_count = connection.execute(
            "SELECT COUNT(*) FROM workflow_history "
            "WHERE owner_id=? AND operation=? AND resource=?",
            (
                secure_runtime.owner.id,
                "workflow.registered",
                f"workflow:{spec.workflow_id}@{spec.version}",
            ),
        ).fetchone()[0]

    assert history_count == 1



def test_secure_scheduler_rejects_database_symlink_path(tmp_path: Path) -> None:
    target = tmp_path / "target.sqlite3"
    target.touch()
    link = tmp_path / "scheduler.sqlite3"
    try:
        link.symlink_to(target)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")

    with pytest.raises(
        ValueError,
        match="database path must not contain symlinks or reparse points",
    ):
        SecureSchedulerRuntimeService._validated_database_path(link)


def test_secure_scheduler_rejects_symlinked_database_parent(tmp_path: Path) -> None:
    real_directory = tmp_path / "real"
    real_directory.mkdir()
    linked_directory = tmp_path / "linked"
    try:
        linked_directory.symlink_to(real_directory, target_is_directory=True)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"directory symlink creation is unavailable: {exc}")

    with pytest.raises(
        ValueError,
        match="database path must not contain symlinks or reparse points",
    ):
        SecureSchedulerRuntimeService._validated_database_path(
            linked_directory / "scheduler.sqlite3"
        )



def test_secure_scheduler_detects_database_replacement_during_connect(
    secure_runtime: SecureRuntimeFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sentinel.infrastructure.secure_scheduler as scheduler_module

    database = tmp_path / "scheduler.sqlite3"
    scheduler = SecureSchedulerRuntimeService(
        secure_runtime.application.workflows,
        secure_runtime.security,
        secure_runtime.application.action_policy,
        database,
    )
    replacement = tmp_path / "replacement.sqlite3"
    replacement.touch()
    original_connect = sqlite3.connect

    def replace_before_connect(
        target: str | Path, *args: object, **kwargs: object
    ) -> sqlite3.Connection:
        database.unlink()
        try:
            database.symlink_to(replacement)
        except (NotImplementedError, OSError) as exc:
            pytest.skip(f"symlink creation is unavailable: {exc}")
        return original_connect(target, *args, **kwargs)

    monkeypatch.setattr(
        scheduler_module.sqlite3,
        "connect",
        replace_before_connect,
    )
    with pytest.raises(
        ValueError,
        match="database path must not contain symlinks or reparse points",
    ):
        scheduler._connect()


def test_scheduler_claim_is_atomic_across_runtime_instances(
    secure_runtime: SecureRuntimeFixture,
) -> None:
    application = secure_runtime.application
    service = application.workflows
    spec = _spec()
    service.register(secure_runtime.session.token, spec)
    first = application.scheduler
    schedule = first.create(
        secure_runtime.session.token,
        spec.workflow_id,
        spec.version,
        1,
    )
    second = SecureSchedulerRuntimeService(
        service,
        secure_runtime.security,
        application.action_policy,
        secure_runtime.database,
    )
    second._tokens[schedule.schedule_id] = secure_runtime.session.token
    due_at = (datetime.now(UTC) - timedelta(milliseconds=500)).isoformat()
    with closing(sqlite3.connect(secure_runtime.database)) as connection, connection:
        connection.execute(
            "UPDATE secure_schedules SET next_run_at=? WHERE schedule_id=?",
            (due_at, schedule.schedule_id),
        )

    barrier = Barrier(2)

    def process(scheduler: SecureSchedulerRuntimeService) -> int:
        barrier.wait(timeout=5)
        return scheduler.run_due_once()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = tuple(pool.map(process, (first, second)))

    occurrences = first.list_occurrences(
        secure_runtime.session.token,
        schedule.schedule_id,
    )
    deadline = time.monotonic() + 3
    while any(item.status == "running" for item in occurrences):
        if time.monotonic() >= deadline:
            raise AssertionError("cross-instance occurrence did not finish")
        time.sleep(0.01)
        occurrences = first.list_occurrences(
            secure_runtime.session.token,
            schedule.schedule_id,
        )

    assert sum(results) == 1
    executed = tuple(item for item in occurrences if item.status != "skipped")
    assert len(executed) == 1
    assert executed[0].status == WorkflowRunStatus.COMPLETED.value
    assert secure_runtime.calls == ["effect"]


def test_scheduler_approval_occurrence_resumes_only_once_concurrently(
    secure_runtime: SecureRuntimeFixture,
) -> None:
    base_policy = secure_runtime.application.action_policy
    resolver = secure_runtime.application.identity_resolver
    assert base_policy is not None
    assert resolver is not None
    rules = tuple(
        ActionRule(
            rule.action_type,
            rule.operation,
            risk=(
                ActionRisk.HIGH
                if rule.operation == "schedule:trigger@1"
                else rule.risk
            ),
            resource=rule.resource,
            resource_prefix=rule.resource_prefix,
            argument_schema=rule.argument_schema,
            permission=rule.permission,
        )
        for rule in base_policy.rules
    )
    policy = ActionPolicy(
        secure_runtime.security.security_manager,
        rules,
        audit_recorder=secure_runtime.audit,
        approval_verifier=secure_runtime.approvals,
    )
    scheduler = SecureSchedulerRuntimeService(
        secure_runtime.application.workflows,
        secure_runtime.security,
        policy,
        secure_runtime.database,
    )
    spec = _spec()
    secure_runtime.application.workflows.register(
        secure_runtime.session.token, spec
    )
    schedule = scheduler.create(
        secure_runtime.session.token,
        spec.workflow_id,
        spec.version,
        60,
    )
    with closing(sqlite3.connect(secure_runtime.database)) as connection, connection:
        connection.execute(
            "UPDATE secure_schedules SET next_run_at=? WHERE schedule_id=?",
            (
                (datetime.now(UTC) - timedelta(milliseconds=500)).isoformat(),
                schedule.schedule_id,
            ),
        )

    assert scheduler.run_due_once() == 1
    waiting = scheduler.list_occurrences(
        secure_runtime.session.token, schedule.schedule_id
    )
    assert len(waiting) == 1
    assert waiting[0].status == "waiting_for_approval"
    action = scheduler.occurrence_action(
        secure_runtime.session.token, waiting[0].occurrence_id
    )
    approval = policy.request_approval(secure_runtime.owner, action)
    request = secure_runtime.approvals.pending_requests(secure_runtime.approver)[0]
    secure_runtime.approvals.decide(
        request.approval_id,
        secure_runtime.approver,
        approved=True,
    )

    barrier = Barrier(2)

    def resume_once() -> bool:
        barrier.wait(timeout=5)
        try:
            result = scheduler.resume_occurrence(
                secure_runtime.session.token,
                waiting[0].occurrence_id,
                approval,
            )
        except ValueError:
            return False
        return result.status == "running"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = tuple(pool.map(lambda _: resume_once(), range(2)))

    assert sum(results) == 1
    deadline = time.monotonic() + 3
    occurrences = scheduler.list_occurrences(
        secure_runtime.session.token, schedule.schedule_id
    )
    while occurrences[0].status == "running":
        if time.monotonic() >= deadline:
            raise AssertionError("approved occurrence did not finish")
        time.sleep(0.01)
        occurrences = scheduler.list_occurrences(
            secure_runtime.session.token, schedule.schedule_id
        )
    assert occurrences[0].status == WorkflowRunStatus.COMPLETED.value
    assert secure_runtime.calls == ["effect"]


def test_scheduler_rejected_dispatch_is_marked_uncertain(
    secure_runtime: SecureRuntimeFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = secure_runtime.application.workflows
    spec = _spec()
    service.register(secure_runtime.session.token, spec)
    scheduler = secure_runtime.application.scheduler
    schedule = scheduler.create(
        secure_runtime.session.token,
        spec.workflow_id,
        spec.version,
        1,
    )
    with closing(sqlite3.connect(secure_runtime.database)) as connection, connection:
        connection.execute(
            "UPDATE secure_schedules SET next_run_at=?, interval_seconds=3600 "
            "WHERE schedule_id=?",
            (
                (datetime.now(UTC) - timedelta(milliseconds=500)).isoformat(),
                schedule.schedule_id,
            ),
        )

    monkeypatch.setattr(service, "dispatch", lambda _token, _run_id: False)

    assert scheduler.run_due_once() == 1
    occurrences = scheduler.list_occurrences(
        secure_runtime.session.token,
        schedule.schedule_id,
    )
    # The live scheduler thread may advance the one-second schedule while
    # this test is running on slower CI workers. Missed later ticks are
    # recorded as skipped and do not represent a second dispatch attempt.
    uncertain = [item for item in occurrences if item.status == "uncertain"]
    assert len(uncertain) == 1
    assert all(item.status in {"uncertain", "skipped"} for item in occurrences)
    assert uncertain[0].run_id is not None
    assert secure_runtime.calls == []


def test_scheduler_dispatch_exception_is_marked_uncertain(
    secure_runtime: SecureRuntimeFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = secure_runtime.application.workflows
    spec = _spec()
    service.register(secure_runtime.session.token, spec)
    scheduler = secure_runtime.application.scheduler
    schedule = scheduler.create(
        secure_runtime.session.token,
        spec.workflow_id,
        spec.version,
        1,
    )
    with closing(sqlite3.connect(secure_runtime.database)) as connection, connection:
        connection.execute(
            "UPDATE secure_schedules SET next_run_at=?, interval_seconds=3600 "
            "WHERE schedule_id=?",
            (
                (datetime.now(UTC) - timedelta(milliseconds=500)).isoformat(),
                schedule.schedule_id,
            ),
        )

    def dispatch_after_ambiguous_failure(_token: str, _run_id: str) -> bool:
        raise RuntimeError("dispatch response lost after worker admission")

    monkeypatch.setattr(service, "dispatch", dispatch_after_ambiguous_failure)
    monkeypatch.setattr(
        service,
        "lifecycle_status",
        lambda _run_id: WorkflowRunStatus.QUEUED,
    )

    assert scheduler.run_due_once() == 1
    occurrences = scheduler.list_occurrences(
        secure_runtime.session.token,
        schedule.schedule_id,
    )
    assert len(occurrences) == 1
    assert occurrences[0].status == "uncertain"
    assert occurrences[0].run_id is not None
    assert secure_runtime.calls == []


def test_scheduler_lifecycle_lookup_failure_after_dispatch_is_uncertain(
    secure_runtime: SecureRuntimeFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = secure_runtime.application.workflows
    spec = _spec()
    service.register(secure_runtime.session.token, spec)
    scheduler = secure_runtime.application.scheduler
    schedule = scheduler.create(
        secure_runtime.session.token,
        spec.workflow_id,
        spec.version,
        3600,
    )
    with closing(sqlite3.connect(secure_runtime.database)) as connection, connection:
        connection.execute(
            "UPDATE secure_schedules SET next_run_at=? WHERE schedule_id=?",
            (
                (datetime.now(UTC) - timedelta(milliseconds=500)).isoformat(),
                schedule.schedule_id,
            ),
        )

    monkeypatch.setattr(service, "dispatch", lambda _token, _run_id: False)

    def fail_lifecycle_lookup(_run_id: str) -> WorkflowRunStatus:
        raise RuntimeError("lifecycle store temporarily unavailable")

    monkeypatch.setattr(service, "lifecycle_status", fail_lifecycle_lookup)

    assert scheduler.run_due_once() == 1
    occurrences = scheduler.list_occurrences(
        secure_runtime.session.token,
        schedule.schedule_id,
    )
    assert len(occurrences) == 1
    assert occurrences[0].status == "uncertain"
    assert occurrences[0].run_id is not None
    assert secure_runtime.calls == []


def test_scheduler_approval_resume_rejected_dispatch_is_uncertain(
    secure_runtime: SecureRuntimeFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_policy = secure_runtime.application.action_policy
    assert base_policy is not None
    rules = tuple(
        ActionRule(
            rule.action_type,
            rule.operation,
            risk=(
                ActionRisk.HIGH
                if rule.operation == "schedule:trigger@1"
                else rule.risk
            ),
            resource=rule.resource,
            resource_prefix=rule.resource_prefix,
            argument_schema=rule.argument_schema,
            permission=rule.permission,
        )
        for rule in base_policy.rules
    )
    policy = ActionPolicy(
        secure_runtime.security.security_manager,
        rules,
        audit_recorder=secure_runtime.audit,
        approval_verifier=secure_runtime.approvals,
    )
    scheduler = SecureSchedulerRuntimeService(
        secure_runtime.application.workflows,
        secure_runtime.security,
        policy,
        secure_runtime.database,
    )
    service = secure_runtime.application.workflows
    spec = _spec()
    service.register(secure_runtime.session.token, spec)
    schedule = scheduler.create(
        secure_runtime.session.token,
        spec.workflow_id,
        spec.version,
        3600,
    )
    with closing(sqlite3.connect(secure_runtime.database)) as connection, connection:
        connection.execute(
            "UPDATE secure_schedules SET next_run_at=? WHERE schedule_id=?",
            (
                (datetime.now(UTC) - timedelta(milliseconds=500)).isoformat(),
                schedule.schedule_id,
            ),
        )

    assert scheduler.run_due_once() == 1
    waiting = scheduler.list_occurrences(
        secure_runtime.session.token,
        schedule.schedule_id,
    )
    assert len(waiting) == 1
    assert waiting[0].status == "waiting_for_approval"
    action = scheduler.occurrence_action(
        secure_runtime.session.token,
        waiting[0].occurrence_id,
    )
    approval = policy.request_approval(secure_runtime.owner, action)
    request = secure_runtime.approvals.pending_requests(secure_runtime.approver)[0]
    secure_runtime.approvals.decide(
        request.approval_id,
        secure_runtime.approver,
        approved=True,
    )

    monkeypatch.setattr(service, "dispatch", lambda _token, _run_id: False)
    resumed = scheduler.resume_occurrence(
        secure_runtime.session.token,
        waiting[0].occurrence_id,
        approval,
    )

    assert resumed.status == "uncertain"
    assert resumed.run_id is not None
    assert secure_runtime.calls == []


def test_uncertain_dispatch_does_not_overwrite_cancel_requested(
    secure_runtime: SecureRuntimeFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = secure_runtime.application.workflows
    spec = _spec()
    service.register(secure_runtime.session.token, spec)
    scheduler = secure_runtime.application.scheduler
    schedule = scheduler.create(
        secure_runtime.session.token,
        spec.workflow_id,
        spec.version,
        1,
    )
    with closing(sqlite3.connect(secure_runtime.database)) as connection, connection:
        connection.execute(
            "UPDATE secure_schedules SET next_run_at=? WHERE schedule_id=?",
            (
                (datetime.now(UTC) - timedelta(milliseconds=500)).isoformat(),
                schedule.schedule_id,
            ),
        )

    dispatch_entered = Event()
    release_dispatch = Event()

    def rejected_dispatch(_token: str, _run_id: str) -> bool:
        dispatch_entered.set()
        assert release_dispatch.wait(3)
        return False

    monkeypatch.setattr(service, "dispatch", rejected_dispatch)
    monkeypatch.setattr(
        service,
        "lifecycle_status",
        lambda _run_id: WorkflowRunStatus.QUEUED,
    )
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(scheduler.run_due_once)
            assert dispatch_entered.wait(3)
            assert scheduler.cancel(
                secure_runtime.session.token,
                schedule.schedule_id,
            )
            release_dispatch.set()
            assert future.result(timeout=3) == 1
    finally:
        release_dispatch.set()

    occurrences = scheduler.list_occurrences(
        secure_runtime.session.token,
        schedule.schedule_id,
    )
    assert len(occurrences) == 1
    assert occurrences[0].status == "cancel_requested"
    assert occurrences[0].run_id is not None
    assert secure_runtime.calls == []


def test_cancelled_schedule_can_rebind_only_to_finish_pending_cancellation(
    secure_runtime: SecureRuntimeFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = secure_runtime.application.workflows
    spec = _spec()
    service.register(secure_runtime.session.token, spec)
    scheduler = secure_runtime.application.scheduler
    schedule = scheduler.create(
        secure_runtime.session.token,
        spec.workflow_id,
        spec.version,
        60,
    )
    with closing(sqlite3.connect(secure_runtime.database)) as connection, connection:
        connection.execute(
            "INSERT INTO scheduled_occurrences "
            "(occurrence_id, schedule_id, due_at, status, run_id) "
            "VALUES (?, ?, ?, 'running', ?)",
            (
                "pending-cancel-after-restart",
                schedule.schedule_id,
                datetime.now(UTC).isoformat(),
                "unresolved-run-after-cancel",
            ),
        )

    calls: list[str] = []

    def fail_first_cancel(_token: str, run_id: str) -> None:
        calls.append(run_id)
        raise RuntimeError("temporary workflow cancellation failure")

    monkeypatch.setattr(service, "cancel", fail_first_cancel)
    assert scheduler.cancel(secure_runtime.session.token, schedule.schedule_id)
    assert calls == ["unresolved-run-after-cancel"]
    cancelled_schedule = scheduler.get(
        secure_runtime.session.token, schedule.schedule_id
    )
    assert cancelled_schedule is not None
    assert cancelled_schedule.status == "cancelled"
    assert scheduler.list_occurrences(
        secure_runtime.session.token, schedule.schedule_id
    )[0].status == "cancel_requested"

    # Simulate process restart: bearer tokens are not retained.
    scheduler.shutdown()
    scheduler.initialize()
    try:
        rebound = scheduler.rebind(
            secure_runtime.session.token, schedule.schedule_id
        )
        assert rebound.status == "cancelled"

        def finish_cancel(_token: str, run_id: str) -> None:
            calls.append(run_id)

        monkeypatch.setattr(service, "cancel", finish_cancel)
        monkeypatch.setattr(
            service,
            "lifecycle_status",
            lambda _run_id: WorkflowRunStatus.CANCELLED,
        )
        scheduler._reconcile_running()  # noqa: SLF001

        assert calls == [
            "unresolved-run-after-cancel",
            "unresolved-run-after-cancel",
        ]
        assert scheduler.list_occurrences(
            secure_runtime.session.token, schedule.schedule_id
        )[0].status == "cancelled"
        cancelled_schedule = scheduler.get(
            secure_runtime.session.token, schedule.schedule_id
        )
        assert cancelled_schedule is not None
        assert cancelled_schedule.status == "cancelled"
        assert schedule.schedule_id not in scheduler._tokens  # noqa: SLF001
    finally:
        scheduler.shutdown()


