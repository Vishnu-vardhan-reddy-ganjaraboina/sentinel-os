"""Owner-bound persistent scheduler for declarative workflows.

Scheduled work contains a workflow reference, never a Python callback. Each
occurrence is claimed once and submits through SecureWorkflowRuntimeService,
which creates fresh Task admission for every effectful step.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import stat
import sys
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Lock, RLock, Thread, current_thread
from uuid import uuid4

from sentinel.automation.secure_runtime import (
    SecureWorkflowRuntimeService,
)
from sentinel.kernel.service import Service
from sentinel.security.action_policy import (
    ActionApproval,
    ActionAuditEvent,
    ActionOrigin,
    ActionPolicy,
    ActionPolicyError,
    ActionType,
    ProposedAction,
)
from sentinel.security.identity import SecurityIdentity
from sentinel.security.service import SecurityService

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ScheduleRecord:
    schedule_id: str
    workflow_id: str
    workflow_version: str
    workflow_fingerprint: str
    owner_id: str
    interval_seconds: float
    next_run_at: datetime
    expires_at: datetime | None
    status: str


@dataclass(frozen=True, slots=True)
class ScheduleOccurrence:
    occurrence_id: str
    schedule_id: str
    due_at: datetime
    status: str
    run_id: str | None = None


class SecureSchedulerRuntimeService(Service):
    """Kernel-managed scheduler whose only payload is a secured workflow ID."""

    def __init__(
        self,
        workflows: SecureWorkflowRuntimeService,
        security_service: SecurityService | None,
        action_policy: ActionPolicy | None,
        database: str | Path | None,
        *,
        poll_interval: float = 0.25,
    ) -> None:
        super().__init__("scheduler", dependencies=("workflows",))
        self._workflows = workflows
        self._security = security_service
        self._policy = action_policy
        self._database = (
            None
            if database is None
            else self._validated_database_path(database)
        )
        if poll_interval <= 0:
            raise ValueError("poll_interval must be positive.")
        self._poll_interval = poll_interval
        self._lock = RLock()
        self._reconcile_lock = Lock()
        self._stop = Event()
        self._thread: Thread | None = None
        self._tokens: dict[str, str] = {}
        self._cancelled_run_ids: set[str] = set()
        self._ensure_store()

    def initialize(self) -> None:
        self._ensure_store()
        if self._database is None:
            return
        with closing(self._connect()) as connection, connection:
            # Never retry an occurrence whose side effect may have started.
            connection.execute(
                "UPDATE scheduled_occurrences SET status='uncertain' "
                "WHERE status='running'"
            )
            connection.execute(
                "UPDATE scheduled_occurrences SET status='denied' "
                "WHERE status='claimed'"
            )
            # Persisted schedules have no bearer token after restart. Require
            # the owner to bind a fresh session before they can run again.
            connection.execute(
                "UPDATE secure_schedules SET status='needs_rebind' "
                "WHERE status='active'",
            )
        self._stop.clear()
        thread = Thread(target=self._run, name="SecureWorkflowScheduler", daemon=True)
        self._thread = thread
        thread.start()

    def shutdown(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not current_thread():
            thread.join()
        self._thread = None
        self._tokens.clear()

    def create(
        self,
        session_token: str,
        workflow_id: str,
        workflow_version: str,
        interval_seconds: float,
        *,
        expires_at: datetime | None = None,
        approval: ActionApproval | None = None,
    ) -> ScheduleRecord:
        identity = self._authenticated(session_token)
        if (
            isinstance(interval_seconds, bool)
            or not isinstance(interval_seconds, (int, float))
            or interval_seconds < 1
        ):
            raise ValueError("interval_seconds must be at least one second.")
        if expires_at is not None and (
            expires_at.tzinfo is None or expires_at <= _utcnow()
        ):
            raise ValueError("expires_at must be a future timezone-aware datetime.")
        fingerprint = self._workflows.workflow_fingerprint(
            session_token, workflow_id, workflow_version
        )
        if fingerprint is None:
            raise PermissionError("workflow is unavailable to this principal.")
        schedule_id = uuid4().hex
        now = _utcnow()
        record = ScheduleRecord(
            schedule_id,
            workflow_id,
            workflow_version,
            fingerprint,
            identity.id,
            float(interval_seconds),
            now + timedelta(seconds=float(interval_seconds)),
            expires_at,
            "active",
        )
        action = self._schedule_action(
            identity, "schedule:create@1", record, fingerprint
        )

        def persist() -> ScheduleRecord:
            self._record(identity, action, "schedule_created")
            with closing(self._connect()) as connection, connection:
                connection.execute(
                    "INSERT INTO secure_schedules VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.schedule_id,
                        record.workflow_id,
                        record.workflow_version,
                        record.workflow_fingerprint,
                        record.owner_id,
                        record.interval_seconds,
                        record.next_run_at.isoformat(),
                        None
                        if record.expires_at is None
                        else record.expires_at.isoformat(),
                        record.status,
                    ),
                )
            self._tokens[schedule_id] = session_token
            return record

        self._policy_required().authorize_and_admit(
            identity, action, persist, approval=approval
        )
        return record

    def rebind(
        self,
        session_token: str,
        schedule_id: str,
        *,
        approval: ActionApproval | None = None,
    ) -> ScheduleRecord:
        identity = self._authenticated(session_token)
        record = self.get(session_token, schedule_id)
        if record is None or record.owner_id != identity.id:
            raise PermissionError("schedule is unavailable to this principal.")
        pending_cancellation = False
        if record.status == "cancelled":
            with closing(self._connect()) as connection, connection:
                pending_cancellation = (
                    connection.execute(
                        "SELECT 1 FROM scheduled_occurrences "
                        "WHERE schedule_id=? AND status='cancel_requested' LIMIT 1",
                        (schedule_id,),
                    ).fetchone()
                    is not None
                )
        if record.status != "needs_rebind" and not (
            record.status == "cancelled" and pending_cancellation
        ):
            raise ValueError(
                "only a schedule requiring rebind or pending cancellation "
                "can be rebound."
            )
        fingerprint = self._workflows.workflow_fingerprint(
            session_token, record.workflow_id, record.workflow_version
        )
        if fingerprint != record.workflow_fingerprint:
            raise PermissionError("workflow definition changed since scheduling.")
        action = self._schedule_action(
            identity, "schedule:rebind@1", record, record.workflow_fingerprint
        )

        def bind() -> ScheduleRecord:
            self._record(identity, action, "schedule_rebound")
            # A cancelled schedule may be rebound solely to finish durable
            # cancellation requests; it must never become active again.
            updated_record = (
                record
                if record.status == "cancelled"
                else self._replace_record(record, status="active")
            )
            self._tokens[schedule_id] = session_token
            return updated_record

        return self._policy_required().authorize_and_admit(
            identity, action, bind, approval=approval
        )

    def pause(self, session_token: str, schedule_id: str) -> ScheduleRecord:
        return self._change_status(
            session_token, schedule_id, "paused", "schedule:pause@1"
        )

    def resume(self, session_token: str, schedule_id: str) -> ScheduleRecord:
        return self._change_status(
            session_token, schedule_id, "active", "schedule:resume@1"
        )

    def cancel(self, session_token: str, schedule_id: str) -> bool:
        try:
            self._change_status(
                session_token, schedule_id, "cancelled", "schedule:cancel@1"
            )
        except (KeyError, PermissionError):
            return False
        self._tokens.pop(schedule_id, None)
        with closing(self._connect()) as connection, connection:
            rows = connection.execute(
                "SELECT run_id FROM scheduled_occurrences "
                "WHERE schedule_id=? AND status='cancel_requested' "
                "AND run_id IS NOT NULL",
                (schedule_id,),
            ).fetchall()
        for (run_id,) in rows:
            try:
                self._workflows.cancel(session_token, str(run_id))
            except Exception:
                pass
        return True

    def get(self, session_token: str, schedule_id: str) -> ScheduleRecord | None:
        identity = self._authenticated(session_token)
        with closing(self._connect()) as connection, connection:
            row = connection.execute(
                "SELECT schedule_id, workflow_id, workflow_version, "
                "workflow_fingerprint, owner_id, interval_seconds, next_run_at, "
                "expires_at, status FROM secure_schedules WHERE schedule_id=?",
                (schedule_id,),
            ).fetchone()
        if row is None or row[4] != identity.id:
            return None
        return _schedule_from_row(row)

    def list_occurrences(
        self, session_token: str, schedule_id: str
    ) -> tuple[ScheduleOccurrence, ...]:
        identity = self._authenticated(session_token)
        record = self.get(session_token, schedule_id)
        if record is None or record.owner_id != identity.id:
            return ()
        self._reconcile_running()
        with closing(self._connect()) as connection, connection:
            rows = connection.execute(
                "SELECT occurrence_id, schedule_id, due_at, status, run_id "
                "FROM scheduled_occurrences WHERE schedule_id=? ORDER BY due_at",
                (schedule_id,),
            ).fetchall()
        return tuple(
            ScheduleOccurrence(
                row[0], row[1], datetime.fromisoformat(row[2]), row[3], row[4]
            )
            for row in rows
        )

    def occurrence_action(
        self, session_token: str, occurrence_id: str
    ) -> ProposedAction:
        """Return the exact schedule-trigger proposal for a human approval flow."""
        identity = self._authenticated(session_token)
        with closing(self._connect()) as connection, connection:
            row = connection.execute(
                "SELECT s.schedule_id, s.workflow_id, s.workflow_version, "
                "s.workflow_fingerprint, s.owner_id, s.interval_seconds, "
                "s.next_run_at, s.expires_at, s.status "
                "FROM scheduled_occurrences o JOIN secure_schedules s "
                "ON s.schedule_id=o.schedule_id WHERE o.occurrence_id=?",
                (occurrence_id,),
            ).fetchone()
        if row is None or row[4] != identity.id:
            raise PermissionError("occurrence is unavailable to this principal.")
        record = _schedule_from_row(row)
        return self._schedule_action(
            identity, "schedule:trigger@1", record, occurrence_id
        )

    def resume_occurrence(
        self,
        session_token: str,
        occurrence_id: str,
        approval: ActionApproval | None = None,
        *,
        step_approvals: Mapping[str, ActionApproval] | None = None,
        task_approvals: Mapping[str, ActionApproval] | None = None,
    ) -> ScheduleOccurrence:
        """Resume a pre-execution denial using fresh approval and admission."""
        identity = self._authenticated(session_token)
        action = self.occurrence_action(session_token, occurrence_id)
        with closing(self._connect()) as connection, connection:
            row = connection.execute(
                "SELECT s.schedule_id, s.workflow_id, s.workflow_version, "
                "s.workflow_fingerprint, s.owner_id, s.interval_seconds, "
                "s.next_run_at, s.expires_at, s.status, o.due_at, o.run_id "
                "FROM scheduled_occurrences o JOIN secure_schedules s "
                "ON s.schedule_id=o.schedule_id WHERE o.occurrence_id=? "
                "AND o.status='waiting_for_approval'",
                (occurrence_id,),
            ).fetchone()
            if row is None:
                raise ValueError("occurrence is not waiting for approval.")
            cursor = connection.execute(
                "UPDATE scheduled_occurrences SET status='claimed' "
                "WHERE occurrence_id=? AND status='waiting_for_approval'",
                (occurrence_id,),
            )
            if cursor.rowcount != 1:
                raise ValueError("occurrence has already been claimed.")
        record = _schedule_from_row(row[:9])
        run_id: str | None = None
        try:
            if row[10] is not None:
                run_id = str(row[10])
                if not self._admit_occurrence(occurrence_id, record.schedule_id):
                    self._finish_occurrence(occurrence_id, "cancelled", None)
                    return ScheduleOccurrence(
                        occurrence_id,
                        record.schedule_id,
                        datetime.fromisoformat(str(row[9])),
                        "cancelled",
                    )
                if not self._workflows.prepare_resume(
                    session_token,
                    run_id,
                    approvals=step_approvals,
                    task_approvals=task_approvals,
                ):
                    raise ValueError("workflow run is already being resumed.")
                if not self._bind_occurrence_run(
                    occurrence_id, record.schedule_id, run_id
                ):
                    self._workflows.cancel(session_token, run_id)
                    self._finish_occurrence(occurrence_id, "cancelled", run_id)
                    return ScheduleOccurrence(
                        occurrence_id,
                        record.schedule_id,
                        datetime.fromisoformat(str(row[9])),
                        "cancelled",
                        run_id,
                    )
                status = self._dispatch_occurrence(session_token, run_id)
            else:
                receipt = self._policy_required().authorize_and_issue_receipt(
                    identity, action, approval=approval
                )
                self._policy_required().consume_receipt(receipt, identity, action)
                if not self._admit_occurrence(occurrence_id, record.schedule_id):
                    self._finish_occurrence(occurrence_id, "cancelled", None)
                    return ScheduleOccurrence(
                        occurrence_id,
                        record.schedule_id,
                        datetime.fromisoformat(str(row[9])),
                        "cancelled",
                    )
                self._record(identity, action, "schedule_triggered", occurrence_id)
                run = self._workflows.prepare(
                    session_token,
                    record.workflow_id,
                    record.workflow_version,
                    approvals=step_approvals,
                    task_approvals=task_approvals,
                )
                run_id = run.run_id
                if not self._bind_occurrence_run(
                    occurrence_id, record.schedule_id, run_id
                ):
                    self._workflows.cancel(session_token, run_id)
                    self._finish_occurrence(occurrence_id, "cancelled", run_id)
                    return ScheduleOccurrence(
                        occurrence_id,
                        record.schedule_id,
                        datetime.fromisoformat(str(row[9])),
                        "cancelled",
                        run_id,
                    )
                status = self._dispatch_occurrence(session_token, run_id)
        except Exception as exc:
            if run_id is not None:
                try:
                    self._workflows.cancel(session_token, run_id)
                except Exception:
                    pass
            status = (
                "waiting_for_approval" if "approval" in str(exc).lower() else "denied"
            )
        self._finish_occurrence(occurrence_id, status, run_id)
        return ScheduleOccurrence(
            occurrence_id,
            record.schedule_id,
            datetime.fromisoformat(str(row[9])),
            status,
            run_id,
        )

    def run_due_once(
        self,
        *,
        approvals: Mapping[str, ActionApproval] | None = None,
        step_approvals: Mapping[str, Mapping[str, ActionApproval]] | None = None,
        task_approvals: Mapping[str, Mapping[str, ActionApproval]] | None = None,
    ) -> int:
        """Process due work once; unique occurrence rows prevent concurrent replay."""
        self._reconcile_running()
        now = _utcnow()
        with closing(self._connect()) as connection, connection:
            rows = connection.execute(
                "SELECT schedule_id, workflow_id, workflow_version, "
                "workflow_fingerprint, owner_id, interval_seconds, next_run_at, "
                "expires_at, status FROM secure_schedules "
                "WHERE status='active' AND next_run_at<=? ORDER BY next_run_at",
                (now.isoformat(),),
            ).fetchall()
        processed = 0
        for row in rows:
            record = _schedule_from_row(row)
            token = self._tokens.get(record.schedule_id)
            if token is None:
                self._set_status_internal(record.schedule_id, "needs_rebind")
                continue
            occurrence_id = hashlib.sha256(
                f"{record.schedule_id}\0{record.next_run_at.isoformat()}".encode()
            ).hexdigest()
            if record.expires_at is not None and now >= record.expires_at:
                if self._claim_occurrence(occurrence_id, record, "expired"):
                    self._record_schedule_status(
                        record, occurrence_id, "schedule_occurrence_expired"
                    )
                self._set_status_internal(record.schedule_id, "expired")
                continue
            if not self._claim_occurrence(occurrence_id, record, "claimed"):
                continue
            processed += 1
            run_id: str | None = None
            try:
                identity = self._authenticated(token)
                if identity.id != record.owner_id:
                    raise PermissionError("schedule owner changed.")
                action = self._schedule_action(
                    identity, "schedule:trigger@1", record, occurrence_id
                )
                policy = self._policy_required()
                receipt = policy.authorize_and_issue_receipt(
                    identity,
                    action,
                    approval=None
                    if approvals is None
                    else approvals.get(occurrence_id),
                )
                policy.consume_receipt(receipt, identity, action)
                if not self._admit_occurrence(occurrence_id, record.schedule_id):
                    self._finish_occurrence(occurrence_id, "cancelled", None)
                    continue
                self._record(identity, action, "schedule_triggered", occurrence_id)
                run = self._workflows.prepare(
                    token,
                    record.workflow_id,
                    record.workflow_version,
                    approvals=None
                    if step_approvals is None
                    else step_approvals.get(occurrence_id),
                    task_approvals=None
                    if task_approvals is None
                    else task_approvals.get(occurrence_id),
                )
                run_id = run.run_id
                if not self._bind_occurrence_run(
                    occurrence_id, record.schedule_id, run.run_id
                ):
                    self._workflows.cancel(token, run.run_id)
                    self._finish_occurrence(occurrence_id, "cancelled", run.run_id)
                    continue
                self._finish_occurrence(
                    occurrence_id,
                    self._dispatch_occurrence(token, run.run_id),
                    run.run_id,
                )
            except ActionPolicyError as exc:
                if run_id is not None:
                    try:
                        self._workflows.cancel(token, run_id)
                    except Exception:
                        pass
                status = (
                    "waiting_for_approval"
                    if "approval" in str(exc).lower()
                    else "denied"
                )
                self._finish_occurrence(occurrence_id, status, run_id)
            except Exception as exc:
                if run_id is not None:
                    try:
                        self._workflows.cancel(token, run_id)
                    except Exception:
                        pass
                status = (
                    "waiting_for_approval"
                    if "approval" in str(exc).lower()
                    else "denied"
                )
                self._finish_occurrence(occurrence_id, status, run_id)
                try:
                    identity = self._authenticated(token)
                    action = self._schedule_action(
                        identity, "schedule:trigger@1", record, occurrence_id
                    )
                    self._record(
                        identity, action, "schedule_trigger_denied", occurrence_id
                    )
                except Exception:
                    pass
            finally:
                self._advance(record)
        return processed

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_due_once()
            except Exception:
                # Keep the durable occurrence status as the source of truth;
                # never retry an occurrence claimed as running after a crash.
                # Do not hide operational failures: platform-specific scheduler
                # errors must be visible in service logs for diagnosis.
                _LOGGER.exception("secure scheduler polling cycle failed")
            self._stop.wait(self._poll_interval)

    def _authenticated(self, token: str) -> SecurityIdentity:
        identity = self._workflows.validate_session(token)
        if (
            self._security is None
            or self._policy_required().security is not self._security.security_manager
        ):
            raise PermissionError("scheduler security is unavailable.")
        return identity

    def _policy_required(self) -> ActionPolicy:
        if self._policy is None:
            raise PermissionError("scheduler ActionPolicy is unavailable.")
        return self._policy

    def _schedule_action(
        self,
        identity: SecurityIdentity,
        operation: str,
        record: ScheduleRecord,
        payload: str,
    ) -> ProposedAction:
        return ProposedAction(
            principal_id=identity.id,
            action_type=ActionType.SCHEDULE,
            operation=operation,
            resource=f"schedule:{record.schedule_id}",
            origin=ActionOrigin.USER,
            arguments={
                "workflow_id": record.workflow_id,
                "workflow_version": record.workflow_version,
                "workflow_fingerprint": record.workflow_fingerprint,
                "interval_seconds": record.interval_seconds,
                "expires_at": None
                if record.expires_at is None
                else record.expires_at.isoformat(),
                "occurrence": payload if operation == "schedule:trigger@1" else None,
            },
        )

    def _record(
        self,
        identity: SecurityIdentity,
        action: ProposedAction,
        phase: str,
        correlation_id: str | None = None,
    ) -> None:
        self._policy_required().audit_recorder.record(
            ActionAuditEvent(
                timestamp=_utcnow(),
                principal_id=identity.id,
                action_type="schedule",
                operation=action.operation,
                resource=action.resource,
                action_fingerprint=action.fingerprint,
                phase=phase,
                allowed=True,
                correlation_id=correlation_id or action.correlation_id,
            )
        )

    def _record_schedule_status(
        self, record: ScheduleRecord, occurrence_id: str, phase: str
    ) -> None:
        if self._security is None or self._policy is None:
            raise PermissionError("scheduler audit is unavailable.")
        identity = self._security.security_manager.get_identity(record.owner_id)
        if identity is None:
            return
        action = self._schedule_action(
            identity, "schedule:trigger@1", record, occurrence_id
        )
        self._record(identity, action, phase, occurrence_id)

    def _change_status(
        self, token: str, schedule_id: str, status: str, operation: str
    ) -> ScheduleRecord:
        identity = self._authenticated(token)
        record = self.get(token, schedule_id)
        if record is None:
            raise KeyError("schedule not found")
        action = self._schedule_action(identity, operation, record, status)

        def update() -> ScheduleRecord:
            self._record(identity, action, operation)
            updated = self._replace_record(record, status=status)
            if status == "cancelled":
                self._tokens.pop(schedule_id, None)
            else:
                self._tokens[schedule_id] = token
            return updated

        return self._policy_required().authorize_and_admit(identity, action, update)

    def _replace_record(self, record: ScheduleRecord, *, status: str) -> ScheduleRecord:
        updated = ScheduleRecord(
            record.schedule_id,
            record.workflow_id,
            record.workflow_version,
            record.workflow_fingerprint,
            record.owner_id,
            record.interval_seconds,
            record.next_run_at,
            record.expires_at,
            status,
        )
        with closing(self._connect()) as connection, connection:
            cursor = connection.execute(
                "UPDATE secure_schedules SET status=? "
                "WHERE schedule_id=? AND status=? AND next_run_at=?",
                (
                    status,
                    record.schedule_id,
                    record.status,
                    record.next_run_at.isoformat(),
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("schedule changed before status update.")
            if status == "cancelled":
                connection.execute(
                    "UPDATE scheduled_occurrences SET status='cancelled' "
                    "WHERE schedule_id=? "
                    "AND status IN ('claimed', 'waiting_for_approval')",
                    (record.schedule_id,),
                )
                connection.execute(
                    "UPDATE scheduled_occurrences SET status='cancel_requested' "
                    "WHERE schedule_id=? AND status='running'",
                    (record.schedule_id,),
                )
        return updated

    def _claim_occurrence(
        self, occurrence_id: str, record: ScheduleRecord, status: str
    ) -> bool:
        with closing(self._connect()) as connection, connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO scheduled_occurrences "
                "(occurrence_id, schedule_id, due_at, status, run_id) "
                "VALUES (?, ?, ?, ?, NULL)",
                (
                    occurrence_id,
                    record.schedule_id,
                    record.next_run_at.isoformat(),
                    status,
                ),
            )
            return cursor.rowcount == 1

    def _finish_occurrence(
        self,
        occurrence_id: str,
        status: str,
        run_id: str | None,
        *,
        allow_cancel_requested: bool = False,
    ) -> None:
        with closing(self._connect()) as connection, connection:
            if status == "running":
                # A late dispatch return must not erase cancellation requested
                # after the occurrence was bound to its run.
                connection.execute(
                    "UPDATE scheduled_occurrences SET status=?, run_id=? "
                    "WHERE occurrence_id=? AND status IN ('claimed', 'running')",
                    (status, run_id, occurrence_id),
                )
            elif status == "uncertain" and not allow_cancel_requested:
                # Do not overwrite a concurrent cancellation request when a
                # rejected dispatch cannot establish the workflow outcome.
                connection.execute(
                    "UPDATE scheduled_occurrences SET status=?, run_id=? "
                    "WHERE occurrence_id=? AND status IN ('claimed', 'running')",
                    (status, run_id, occurrence_id),
                )
            else:
                connection.execute(
                    "UPDATE scheduled_occurrences SET status=?, run_id=? "
                    "WHERE occurrence_id=? AND status IN "
                    "('claimed', 'running', 'cancel_requested')",
                    (status, run_id, occurrence_id),
                )

    def _admit_occurrence(self, occurrence_id: str, schedule_id: str) -> bool:
        """Check eligibility before preparing a run; dispatch is separately bound."""
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            schedule = connection.execute(
                "SELECT status FROM secure_schedules WHERE schedule_id=?",
                (schedule_id,),
            ).fetchone()
            occurrence = connection.execute(
                "SELECT status FROM scheduled_occurrences WHERE occurrence_id=?",
                (occurrence_id,),
            ).fetchone()
            if (
                schedule is None
                or schedule[0] != "active"
                or occurrence is None
                or occurrence[0] != "claimed"
            ):
                connection.rollback()
                return False
            connection.commit()
            return True

    def _bind_occurrence_run(
        self, occurrence_id: str, schedule_id: str, run_id: str
    ) -> bool:
        """Atomically bind the workflow run before any worker can dispatch."""
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            schedule = connection.execute(
                "SELECT status FROM secure_schedules WHERE schedule_id=?",
                (schedule_id,),
            ).fetchone()
            occurrence = connection.execute(
                "SELECT status FROM scheduled_occurrences WHERE occurrence_id=?",
                (occurrence_id,),
            ).fetchone()
            allowed = (
                schedule is not None
                and schedule[0] == "active"
                and occurrence is not None
                and occurrence[0] == "claimed"
            )
            connection.execute(
                "UPDATE scheduled_occurrences SET status=?, run_id=? "
                "WHERE occurrence_id=?",
                (
                    "running" if allowed else "cancelled",
                    run_id,
                    occurrence_id,
                ),
            )
            connection.commit()
            return allowed

    def _dispatch_occurrence(self, session_token: str, run_id: str) -> str:
        """Resolve dispatch errors from the workflow's durable lifecycle."""
        try:
            if self._workflows.dispatch(session_token, run_id):
                return "running"
        except Exception:
            # Dispatch may fail after the worker has already been admitted.
            # Never convert that ambiguous outcome into a pre-execution denial.
            pass
        try:
            status = self._workflows.lifecycle_status(run_id)
        except Exception:
            return "uncertain"
        if status is None:
            return "uncertain"
        value = status.value
        if value in {
            "completed",
            "failed",
            "cancelled",
            "uncertain",
            "expired",
            "waiting_for_approval",
        }:
            return value
        # A rejected or errored dispatch with a non-terminal state (for
        # example, queued) cannot prove that execution did or did not start.
        return "uncertain"

    def _reconcile_running(self) -> None:
        # Only one reconciler may issue cancellation side effects at a time.
        # Read pending rows after acquiring the lock so a second caller cannot
        # act on a stale snapshot already completed by the first caller.
        with self._reconcile_lock:
            with closing(self._connect()) as connection, connection:
                rows = connection.execute(
                    "SELECT occurrence_id, schedule_id, run_id, status "
                    "FROM scheduled_occurrences "
                    "WHERE status IN ('running', 'cancel_requested') "
                    "AND run_id IS NOT NULL"
                ).fetchall()
            terminal = {
                "completed",
                "failed",
                "cancelled",
                "uncertain",
                "expired",
                "waiting_for_approval",
            }
            for occurrence_id, schedule_id, run_id, status in rows:
                token = self._tokens.get(str(schedule_id))
                if status == "cancel_requested" and token is not None:
                    run_key = str(run_id)
                    if run_key not in self._cancelled_run_ids:
                        try:
                            if self._workflows.cancel(token, run_key):
                                self._cancelled_run_ids.add(run_key)
                        except Exception:
                            pass
                run_status = self._workflows.lifecycle_status(str(run_id))
                if run_status is not None and run_status.value in terminal:
                    self._finish_occurrence(
                        str(occurrence_id),
                        run_status.value,
                        str(run_id),
                        allow_cancel_requested=True,
                    )
                    self._release_cancelled_schedule_token_if_idle(str(schedule_id))
    

    def _release_cancelled_schedule_token_if_idle(self, schedule_id: str) -> None:
        """Drop the rebound token when a cancelled schedule has no pending runs."""
        with closing(self._connect()) as connection, connection:
            row = connection.execute(
                "SELECT status FROM secure_schedules WHERE schedule_id=?",
                (schedule_id,),
            ).fetchone()
            if row is None or row[0] != "cancelled":
                return
            pending = connection.execute(
                "SELECT 1 FROM scheduled_occurrences "
                "WHERE schedule_id=? AND status='cancel_requested' LIMIT 1",
                (schedule_id,),
            ).fetchone()
        if pending is None:
            self._tokens.pop(schedule_id, None)

    def _advance(self, record: ScheduleRecord) -> None:
        """Advance only the exact active schedule snapshot that was processed.

        The status check, skipped-occurrence claims, and next-run update share
        one IMMEDIATE transaction. Cancellation therefore cannot commit
        between a stale status check and insertion of missed occurrences.
        """
        next_run = record.next_run_at + timedelta(seconds=record.interval_seconds)
        now = _utcnow()
        skipped: list[tuple[ScheduleRecord, str]] = []
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT next_run_at, status FROM secure_schedules "
                "WHERE schedule_id=?",
                (record.schedule_id,),
            ).fetchone()
            if (
                current is None
                or current[1] != "active"
                or current[0] != record.next_run_at.isoformat()
            ):
                connection.rollback()
                return

            # Record each missed interval instead of silently jumping over it.
            while next_run <= now and (
                record.expires_at is None or next_run < record.expires_at
            ):
                missed_id = hashlib.sha256(
                    f"{record.schedule_id}\0{next_run.isoformat()}".encode()
                ).hexdigest()
                skipped_record = replace(record, next_run_at=next_run)
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO scheduled_occurrences "
                    "(occurrence_id, schedule_id, due_at, status, run_id) "
                    "VALUES (?, ?, ?, 'skipped', NULL)",
                    (
                        missed_id,
                        record.schedule_id,
                        next_run.isoformat(),
                    ),
                )
                if cursor.rowcount == 1:
                    skipped.append((skipped_record, missed_id))
                next_run += timedelta(seconds=record.interval_seconds)

            if record.expires_at is not None and now >= record.expires_at:
                cursor = connection.execute(
                    "UPDATE secure_schedules SET next_run_at=?, status='expired' "
                    "WHERE schedule_id=? AND status='active' AND next_run_at=?",
                    (
                        next_run.isoformat(),
                        record.schedule_id,
                        record.next_run_at.isoformat(),
                    ),
                )
            else:
                cursor = connection.execute(
                    "UPDATE secure_schedules SET next_run_at=? "
                    "WHERE schedule_id=? AND status='active' AND next_run_at=?",
                    (
                        next_run.isoformat(),
                        record.schedule_id,
                        record.next_run_at.isoformat(),
                    ),
                )
            if cursor.rowcount != 1:
                connection.rollback()
                return
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

        # Audit only after the atomic schedule/occurrence transaction commits.
        for skipped_record, missed_id in skipped:
            self._record_schedule_status(
                skipped_record,
                missed_id,
                "schedule_occurrence_skipped",
            )

    def _set_status_internal(self, schedule_id: str, status: str) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "UPDATE secure_schedules SET status=? "
                "WHERE schedule_id=? AND status='active'",
                (status, schedule_id),
            )

    @staticmethod
    def _validated_database_path(database: str | Path) -> Path:
        """Return a lexical absolute path without following filesystem links."""
        if not isinstance(database, (str, Path)):
            raise TypeError("database must be a path")
        path = Path(database).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        path = Path(os.path.abspath(path))
        # macOS exposes /var as a compatibility symlink to /private/var.
        # tempfile APIs may return /var/folders/... while pathlib resolves
        # the same directory under /private/var. Normalize only this exact
        # OS-managed alias; arbitrary symlinked parents remain rejected.
        if sys.platform == "darwin" and len(path.parts) >= 3:
            alias = path.parts[1]
            expected_target = {"var": "private/var", "tmp": "private/tmp"}.get(
                alias
            )
            if expected_target is not None:
                alias_path = Path("/") / alias
                try:
                    alias_info = alias_path.lstat()
                    alias_target = os.readlink(alias_path)
                except OSError as exc:
                    raise ValueError(
                        "macOS system path alias could not be verified"
                    ) from exc
                if (
                    not stat.S_ISLNK(alias_info.st_mode)
                    or alias_target != expected_target
                ):
                    raise ValueError("macOS system path alias is not trusted")
                path = Path("/") / expected_target / Path(*path.parts[2:])
        if not path.name or path == path.parent:
            raise ValueError("database must identify a file")

        current = Path(path.parts[0])
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
        for part in path.parts[1:]:
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ValueError(
                    "database path contains a component that cannot be inspected"
                ) from exc
            if stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & reparse_flag
            ):
                raise ValueError(
                    "database path must not contain symlinks or reparse points"
                )
            if current == path and not stat.S_ISREG(info.st_mode):
                raise ValueError("database path must identify a regular file")
            if current != path and not stat.S_ISDIR(info.st_mode):
                raise ValueError("database path parent components must be directories")
        return path

    def _ensure_store(self) -> None:
        if self._database is None:
            return
        # Validate before and after creating parents: mkdir must never traverse
        # an already-present symlink or reparse point in the configured path.
        self._database = self._validated_database_path(self._database)
        self._database.parent.mkdir(parents=True, exist_ok=True)
        self._database = self._validated_database_path(self._database)
        with closing(self._connect()) as connection, connection:
            connection.executescript(
                "CREATE TABLE IF NOT EXISTS secure_schedules ("
                "schedule_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, "
                "workflow_version TEXT NOT NULL, "
                "workflow_fingerprint TEXT NOT NULL, owner_id TEXT NOT NULL, "
                "interval_seconds REAL NOT NULL, next_run_at TEXT NOT NULL, "
                "expires_at TEXT, status TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS scheduled_occurrences ("
                "occurrence_id TEXT PRIMARY KEY, schedule_id TEXT NOT NULL, "
                "due_at TEXT NOT NULL, status TEXT NOT NULL, run_id TEXT);"
            )

    def _connect(self) -> sqlite3.Connection:
        if self._database is None:
            raise RuntimeError("durable scheduler storage is not configured.")
        try:
            self._database = self._validated_database_path(self._database)
            nofollow = getattr(os, "O_NOFOLLOW", 0)
            binary = getattr(os, "O_BINARY", 0)
            try:
                descriptor = os.open(
                    self._database,
                    os.O_CREAT | os.O_EXCL | os.O_RDWR | nofollow | binary,
                    0o600,
                )
            except FileExistsError:
                descriptor = os.open(
                    self._database,
                    os.O_RDONLY | nofollow | binary,
                )
            try:
                descriptor_stat = os.fstat(descriptor)
                if not stat.S_ISREG(descriptor_stat.st_mode):
                    raise ValueError("scheduler database is not a regular file")
                identity_before = (descriptor_stat.st_dev, descriptor_stat.st_ino)
                path_stat = self._database.lstat()
                if stat.S_ISLNK(path_stat.st_mode) or (
                    getattr(path_stat, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
                ):
                    raise ValueError("scheduler database path is a link")
                if (path_stat.st_dev, path_stat.st_ino) != identity_before:
                    raise ValueError("scheduler database identity changed")
            finally:
                os.close(descriptor)
            connection = sqlite3.connect(self._database, timeout=10)
        except (OSError, ValueError) as exc:
            raise RuntimeError(
                "Scheduler database path could not be opened safely."
            ) from exc

        try:
            self._database = self._validated_database_path(self._database)
            after = self._database.lstat()
            identity_after = (after.st_dev, after.st_ino)
            if identity_after != identity_before:
                raise RuntimeError(
                    "Scheduler database path changed while opening the file."
                )
        except (OSError, ValueError, RuntimeError):
            connection.close()
            raise
        return connection


def _schedule_from_row(row: tuple[object, ...]) -> ScheduleRecord:
    interval = row[5]
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        raise RuntimeError("persisted schedule interval is invalid.")
    return ScheduleRecord(
        str(row[0]),
        str(row[1]),
        str(row[2]),
        str(row[3]),
        str(row[4]),
        float(interval),
        datetime.fromisoformat(str(row[6])),
        None if row[7] is None else datetime.fromisoformat(str(row[7])),
        str(row[8]),
    )


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _now() -> str:
    return _utcnow().isoformat()
